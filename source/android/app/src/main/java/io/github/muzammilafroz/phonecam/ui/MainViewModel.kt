package io.github.muzammilafroz.phonecam.ui

import android.app.ActivityManager
import android.app.Application
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.LiveData
import androidx.lifecycle.MutableLiveData
import androidx.lifecycle.SavedStateHandle
import io.github.muzammilafroz.phonecam.BuildConfig
import io.github.muzammilafroz.phonecam.StreamService
import io.github.muzammilafroz.phonecam.core.net.AddressCheck
import io.github.muzammilafroz.phonecam.core.net.ProductionAddressPolicy
import io.github.muzammilafroz.phonecam.core.pairing.DeviceName
import io.github.muzammilafroz.phonecam.core.pairing.PairLink
import io.github.muzammilafroz.phonecam.core.pairing.PairResult
import io.github.muzammilafroz.phonecam.core.pairing.PairingClient
import io.github.muzammilafroz.phonecam.core.pairing.PairingPlan
import io.github.muzammilafroz.phonecam.net.LocalNetworks
import io.github.muzammilafroz.phonecam.service.StartProblem
import io.github.muzammilafroz.phonecam.storage.PhoneCamStore
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

/**
 * The main screen's state that must outlive the activity (rotation, resizing, and for the plain
 * values also process death), and the pairing flow of brief 5.3.
 *
 * - Plain UI state (which screen, which dialog, the message card, the last Start problem) lives
 *   in the [SavedStateHandle]: it survives process death. None of it is secret.
 * - The pairing link and the pending confirmation live ONLY in memory: the link carries the
 *   single-use pairing code, which must never be written to the saved state, logged or kept
 *   longer than needed. If the process dies before the user confirms, the user scans again.
 *
 * Threading: everything public runs on the main thread. Link checking, pairing (network) and
 * storage writes run on one background thread and report back on the main thread.
 *
 * Network use happens only while the activity is visible ([onVisible] / [onHidden]): Android 15+
 * refuses network requests from apps without a visible activity or a foreground service.
 */
class MainViewModel(app: Application, private val saved: SavedStateHandle) : AndroidViewModel(app) {

    enum class Screen { MAIN, HELP }

    /** The activity's dialogs besides the pairing confirmation (which follows [pending]). */
    enum class Dialog { NONE, FORGET_CONFIRM, CAMERA_EXPLAIN, NOTIFICATIONS_EXPLAIN, BATTERY_EXPLAIN }

    /** Background work the screen waits for. */
    enum class Busy { NONE, CHECKING_LINK, PAIRING, FORGETTING }

    /** A valid pairing link waiting for the user's "Pair" (in memory only: it holds the code). */
    class PendingPairing(val link: PairLink, val plan: PairingPlan, val currentLaptopName: String?)

    private val store = PhoneCamStore(app)
    private val networks = LocalNetworks(app)
    private val policy = ProductionAddressPolicy()
    private val main = Handler(Looper.getMainLooper())
    private val worker: ExecutorService = Executors.newSingleThreadExecutor { r -> Thread(r, "PhoneCam-pairing") }
    private val deviceName: String = DeviceName.forLaptop(
        Settings.Global.getString(app.contentResolver, Settings.Global.DEVICE_NAME),
        Build.MANUFACTURER.orEmpty(),
        Build.MODEL.orEmpty(),
    )
    private val userAgent: String = DeviceName.userAgent(BuildConfig.VERSION_NAME, Build.VERSION.RELEASE.orEmpty(), Build.MODEL.orEmpty())

    private val changeCounter = MutableLiveData(0)

    /** Changes whenever anything here changed: the activity re-renders. */
    val changes: LiveData<Int> get() = changeCounter

    private var networksRunning = false
    private var networksStartedAt = 0L
    private var queuedLink: String? = null // never logged, never saved
    private var linkSeq = 0 // a newer link makes an older link's check result stale
    private var cleared = false
    private val checkQueuedLink = Runnable { checkLink() }

    /** The pairing waiting for confirmation, or null. */
    var pending: PendingPairing? = null
        private set

    var busy: Busy = Busy.NONE
        private set

    var screen: Screen
        get() = enumOr(saved.get<String>(KEY_SCREEN), Screen.MAIN)
        set(value) = update { saved[KEY_SCREEN] = value.name }

    var dialog: Dialog
        get() = enumOr(saved.get<String>(KEY_DIALOG), Dialog.NONE)
        set(value) = update { saved[KEY_DIALOG] = value.name }

    /** The message card, or null. */
    var message: UiMessage?
        get() {
            val kind = saved.get<String>(KEY_MESSAGE_KIND)?.let { name -> UiMessage.Kind.entries.firstOrNull { it.name == name } } ?: return null
            return UiMessage(kind, saved.get<String>(KEY_MESSAGE_TEXT), saved.get<Int>(KEY_MESSAGE_NUMBER) ?: 0)
        }
        set(value) = update {
            saved[KEY_MESSAGE_KIND] = value?.kind?.name
            saved[KEY_MESSAGE_TEXT] = value?.text
            saved[KEY_MESSAGE_NUMBER] = value?.number ?: 0
        }

    /** Why the activity's own last Start attempt failed (cleared at the next attempt). */
    var localProblem: StartProblem?
        get() = saved.get<String>(KEY_PROBLEM)?.let { name -> StartProblem.entries.firstOrNull { it.name == name } }
        set(value) = update { saved[KEY_PROBLEM] = value?.name }

    /** Android won't show the camera prompt again ("Don't ask again", or denied twice). */
    var cameraPermanentlyDenied: Boolean
        get() = saved.get<Boolean>(KEY_CAMERA_DENIED) == true
        set(value) = update { saved[KEY_CAMERA_DENIED] = value }

    /**
     * The last camera request was denied without any sign of Android's prompt (see
     * [CameraPermissionRules]): the next one decides.
     */
    var cameraDenialUnclear: Boolean
        get() = saved.get<Boolean>(KEY_CAMERA_UNCLEAR) == true
        set(value) = update { saved[KEY_CAMERA_UNCLEAR] = value }

    /**
     * `shouldShowRequestPermissionRationale(CAMERA)` right before the pending camera request
     * (saved: the answer may arrive in a recreated activity).
     */
    var cameraRationaleBeforeRequest: Boolean
        get() = saved.get<Boolean>(KEY_CAMERA_RATIONALE) == true
        set(value) {
            saved[KEY_CAMERA_RATIONALE] = value
        }

    init {
        // Was the last session cut short? Checked whenever this view model is created: after a
        // rotation it isn't (it survives), and after the phone killed the process the restored
        // saved state must not skip the check (that's exactly when it matters). The check is
        // idempotent: it clears the stored flag once it has reported.
        checkHowLastSessionEnded()
    }

    // ------------------------------------------------------------------ visibility

    /** The activity is visible: watch the networks (the address policy needs them). */
    fun onVisible() {
        if (!networksRunning) {
            networksRunning = true
            networksStartedAt = SystemClock.uptimeMillis()
            networks.start { }
        }
        scheduleQueuedLink()
    }

    /** The activity is no longer visible. A pairing already sent finishes in the background. */
    fun onHidden() {
        main.removeCallbacks(checkQueuedLink)
        if (networksRunning) {
            networksRunning = false
            networks.stop()
        }
    }

    // ------------------------------------------------------------------ pairing (brief 5.3)

    /**
     * A pairing link arrived ([raw] is `intent.data`; never log it). It is checked once the
     * network information is ready; a valid one becomes [pending] for the user to confirm.
     * Nothing else changes until they do: no stream is touched, no permission is asked.
     */
    fun onPairingLink(raw: String) {
        if (busy == Busy.PAIRING || busy == Busy.FORGETTING) return // finish that first; scan again afterwards
        pending = null
        queuedLink = raw
        linkSeq++
        busy = Busy.CHECKING_LINK
        notifyChanged()
        scheduleQueuedLink()
    }

    private fun scheduleQueuedLink() {
        if (queuedLink == null || !networksRunning) return
        main.removeCallbacks(checkQueuedLink)
        // The network callback reports the phone's networks (which interface is mobile data, a
        // VPN or Wi-Fi) shortly after it is registered; the address policy needs that.
        val wait = (networksStartedAt + NETWORK_SETTLE_MS - SystemClock.uptimeMillis()).coerceAtLeast(0L)
        main.postDelayed(checkQueuedLink, wait)
    }

    private fun checkLink() {
        val raw = queuedLink ?: return
        queuedLink = null
        val seq = linkSeq
        background({ PairLink.parse(raw, policy, networks.interfaces()) }, { PairLink.Result.Rejected(PairLink.Error.MALFORMED) }) { result ->
            if (seq != linkSeq) return@background // a newer link arrived meanwhile: its check decides
            busy = Busy.NONE
            when (result) {
                is PairLink.Result.Rejected -> message = UiMessage.forLinkError(result.error)
                is PairLink.Result.Valid -> {
                    val current = store.pairing()
                    val plan = PairingPlan.of(result.link, current?.pin, store.hasToken())
                    pending = PendingPairing(result.link, plan, current?.laptopName)
                }
            }
            notifyChanged()
        }
    }

    /** The user tapped Cancel: nothing changes. */
    fun cancelPairing() {
        if (pending == null) return
        pending = null
        notifyChanged()
    }

    /**
     * The user tapped Pair. Same laptop (fingerprint and token already stored): save the new
     * address only, never redeem the code (brief 5.3). Otherwise stop a running stream first
     * (releasing the camera), then redeem the code over TLS pinned to the link's fingerprint,
     * and only on success replace token, address and pin. The camera is never started here.
     *
     * @param stopStream stops the running session (called only if one runs).
     */
    fun confirmPairing(stopStream: () -> Unit) {
        val p = pending ?: return
        pending = null
        if (p.plan == PairingPlan.ALREADY_PAIRED) {
            store.updateAddress(p.link.host, p.link.port, p.link.interfaceName)
            message = UiMessage(UiMessage.Kind.ALREADY_PAIRED, p.currentLaptopName)
            return
        }
        busy = Busy.PAIRING
        message = null
        localProblem = null
        whenNoSession(stopStream) { redeem(p.link) }
    }

    private fun redeem(link: PairLink) {
        background({
            val interfaces = networks.interfaces()
            // Checked again: the networks may have changed since the link was read (never
            // contact a host the policy refuses now, e.g. inside a mobile-data subnet).
            if (policy.check(link.host, interfaces) !is AddressCheck.Allowed) {
                return@background Outcome(UiMessage(UiMessage.Kind.LINK_NOT_ON_HOTSPOT), paired = false)
            }
            val socketFactory = networks.socketFactoryForHost(link.host, policy, interfaces)
            val result = PairingClient().pair(link.host, link.port, link.code, deviceName, link.fingerprint, socketFactory, userAgent)
            if (result !is PairResult.Success) return@background Outcome(UiMessage.forPairResult(result), paired = false)
            val pairing = PhoneCamStore.Pairing(
                host = link.host,
                port = link.port,
                pin = link.fingerprint,
                laptopName = result.laptop.takeIf { it.isNotBlank() },
                deviceId = result.deviceId.takeIf { it.isNotBlank() },
                interfaceName = link.interfaceName,
                pairedOnWifi = link.iface?.isWifi == true,
            )
            // Also resets "Start sending when I open the app" until the first stream (5.3).
            if (!store.savePairing(pairing, result.token)) return@background Outcome(UiMessage(UiMessage.Kind.SAVE_FAILED), paired = false)
            store.lastStopReason = null
            Outcome(UiMessage.forPairResult(result), paired = true)
        }, { Outcome(UiMessage(UiMessage.Kind.UNEXPECTED), paired = false) }) { outcome ->
            busy = Busy.NONE
            if (outcome.paired) StreamService.clearFinishedState()
            message = outcome.message
        }
    }

    private class Outcome(val message: UiMessage, val paired: Boolean)

    // ------------------------------------------------------------------ forget

    /**
     * "Forget this laptop" (confirmed): stop a running stream, delete the token, pin and
     * address. The user should also remove this phone in the laptop's panel (the message says so).
     */
    fun forgetLaptop(stopStream: () -> Unit) {
        if (busy != Busy.NONE) return
        busy = Busy.FORGETTING
        dialog = Dialog.NONE
        localProblem = null
        whenNoSession(stopStream) {
            background({
                store.forgetPairing()
                store.lastStopReason = null
            }, { }) {
                busy = Busy.NONE
                StreamService.clearFinishedState()
                message = UiMessage(UiMessage.Kind.FORGOTTEN)
            }
        }
    }

    // ------------------------------------------------------------------ exit info

    /** The numeric reason of this app's previous process exit (API 30+), for diagnostics. */
    fun lastExitReason(): Int? = latestExit()?.reason

    private fun checkHowLastSessionEnded() {
        if (!store.sessionActive) return
        if (StreamService.isSessionRunning) return
        val notice = ExitRules.classify(
            sdkInt = Build.VERSION.SDK_INT,
            sessionFlagSet = true,
            sessionRunning = false,
            latestExit = latestExit(),
            lastUpdateTimeMs = lastUpdateTime(),
        )
        store.sessionActive = false // reported once
        ExitRules.message(notice)?.let { message = it }
    }

    private fun latestExit(): ExitRules.ExitRecord? {
        if (Build.VERSION.SDK_INT < 30) return null
        return try {
            val am = getApplication<Application>().getSystemService(ActivityManager::class.java) ?: return null
            val info = am.getHistoricalProcessExitReasons(getApplication<Application>().packageName, 0, 1).firstOrNull() ?: return null
            ExitRules.ExitRecord(info.reason, info.timestamp)
        } catch (_: RuntimeException) {
            null
        }
    }

    private fun lastUpdateTime(): Long {
        val app = getApplication<Application>()
        return try {
            val info = if (Build.VERSION.SDK_INT >= 33) {
                app.packageManager.getPackageInfo(app.packageName, PackageManager.PackageInfoFlags.of(0))
            } else {
                @Suppress("DEPRECATION")
                app.packageManager.getPackageInfo(app.packageName, 0)
            }
            info.lastUpdateTime
        } catch (_: PackageManager.NameNotFoundException) {
            0L
        }
    }

    // ------------------------------------------------------------------ helpers

    /**
     * Runs [action] once no session runs: at once if none does, else after [stopStream] (a
     * bound stop is synchronous; the notification's service intent takes a moment).
     */
    private fun whenNoSession(stopStream: () -> Unit, action: () -> Unit) {
        if (!StreamService.isSessionRunning) {
            action()
            return
        }
        stopStream()
        val deadline = SystemClock.uptimeMillis() + STOP_WAIT_MS
        val check = object : Runnable {
            override fun run() {
                if (cleared) return
                if (!StreamService.isSessionRunning || SystemClock.uptimeMillis() >= deadline) action() else main.postDelayed(this, 100L)
            }
        }
        check.run()
    }

    /** Runs [work] on the background thread, then [done] on the main thread ([fallback] if [work] threw). */
    private fun <T> background(work: () -> T, fallback: () -> T, done: (T) -> Unit) {
        try {
            worker.execute {
                val result = try {
                    work()
                } catch (_: RuntimeException) {
                    fallback()
                }
                main.post { if (!cleared) done(result) }
            }
        } catch (_: RejectedExecutionException) {
            // Only after onCleared: nobody is left to tell.
        }
    }

    private inline fun update(change: () -> Unit) {
        change()
        notifyChanged()
    }

    private fun notifyChanged() {
        changeCounter.value = (changeCounter.value ?: 0) + 1
    }

    override fun onCleared() {
        cleared = true
        main.removeCallbacksAndMessages(null)
        onHidden()
        worker.shutdownNow() // interrupts a pairing request; its result is dropped
    }

    private companion object {
        const val NETWORK_SETTLE_MS = 400L
        const val STOP_WAIT_MS = 3_000L
        const val KEY_SCREEN = "screen"
        const val KEY_DIALOG = "dialog"
        const val KEY_MESSAGE_KIND = "message_kind"
        const val KEY_MESSAGE_TEXT = "message_text"
        const val KEY_MESSAGE_NUMBER = "message_number"
        const val KEY_PROBLEM = "start_problem"
        const val KEY_CAMERA_DENIED = "camera_denied"
        const val KEY_CAMERA_UNCLEAR = "camera_denial_unclear"
        const val KEY_CAMERA_RATIONALE = "camera_rationale_before"

        inline fun <reified E : Enum<E>> enumOr(name: String?, default: E): E =
            enumValues<E>().firstOrNull { it.name == name } ?: default
    }
}
