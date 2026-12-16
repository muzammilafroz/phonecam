package io.github.muzammilafroz.phonecam.storage

import android.content.Context
import android.content.SharedPreferences
import androidx.core.content.edit
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint

/**
 * Everything PhoneCam remembers (brief 5.2 "Storage"): the paired laptop, the encrypted device
 * token, the settings and a few flags. One private SharedPreferences file; backups and device
 * transfers exclude it (`allowBackup="false"` and `data_extraction_rules.xml`).
 *
 * The token is stored only encrypted ([TokenCipher]) and is never logged. Addresses and the
 * fingerprint are not secret, but never put them in logs or diagnostics either.
 *
 * Thread-safe (SharedPreferences is); the activity and the service each create their own
 * instance of this class, which share the same underlying file.
 */
class PhoneCamStore(context: Context, private val cipher: TokenCipher = KeystoreTokenCipher()) {
    private val prefs: SharedPreferences = context.applicationContext.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    /**
     * The paired laptop (v1 keeps exactly one).
     *
     * @property interfaceName the phone's interface the laptop was last found on (hotspot or
     *   Wi-Fi), where discovery starts looking.
     * @property pairedOnWifi the pairing came from same-Wi-Fi mode (the link's interface was a
     *   Wi-Fi client network): discovery may also scan the Wi-Fi.
     */
    data class Pairing(
        val host: Ipv4,
        val port: Int,
        val pin: Fingerprint,
        val laptopName: String?,
        val deviceId: String?,
        val interfaceName: String?,
        val pairedOnWifi: Boolean,
    )

    /** The result of [readToken]. */
    sealed interface TokenRead {
        /** No token stored (not paired). */
        data object Missing : TokenRead

        /** A token is stored but can never be decrypted: forget the pairing, show "Pair again". */
        data object Unreadable : TokenRead

        /**
         * The keystore failed, maybe only for now: keep the pairing and let the user try again
         * (never forget a pairing for this).
         */
        data object TryLater : TokenRead

        /** The token. Never log it ([toString] hides it). */
        class Available(val token: String) : TokenRead {
            override fun toString(): String = "Available(<hidden>)"
        }
    }

    /** The paired laptop, or null when not paired (or the stored values are unusable). */
    fun pairing(): Pairing? {
        val host = prefs.getString(KEY_HOST, null)?.let { Ipv4.parse(it) } ?: return null
        val port = prefs.getInt(KEY_PORT, 0).takeIf { it in 1..65535 } ?: return null
        val pin = prefs.getString(KEY_PIN, null)?.let { Fingerprint.parse(it) } ?: return null
        return Pairing(
            host = host,
            port = port,
            pin = pin,
            laptopName = prefs.getString(KEY_LAPTOP_NAME, null),
            deviceId = prefs.getString(KEY_DEVICE_ID, null),
            interfaceName = prefs.getString(KEY_INTERFACE, null),
            pairedOnWifi = prefs.getBoolean(KEY_PAIRED_ON_WIFI, false),
        )
    }

    /** True if a (possibly unreadable) token is stored. */
    fun hasToken(): Boolean = prefs.contains(KEY_TOKEN)

    /** Paired with a usable laptop record and a stored token. */
    fun isPaired(): Boolean = hasToken() && pairing() != null

    /**
     * Decrypts the token (fast; works while the phone is locked). The service reads it once
     * per session, at Start, and keeps it in memory for its reconnects.
     */
    fun readToken(): TokenRead {
        val blob = prefs.getString(KEY_TOKEN, null) ?: return TokenRead.Missing
        return when (val result = cipher.decrypt(blob)) {
            is Decrypted.Token -> TokenRead.Available(result.value)
            Decrypted.Unreadable -> TokenRead.Unreadable
            Decrypted.TryLater -> TokenRead.TryLater
        }
    }

    /**
     * Stores a new pairing (replacing any old one) with its [token]. Also turns "Start sending
     * when I open the app" back to its default (off until the first successful stream to this
     * laptop, brief 5.3). Returns false (and changes nothing) if the token couldn't be
     * encrypted.
     */
    fun savePairing(pairing: Pairing, token: String): Boolean {
        val blob = cipher.encrypt(token) ?: return false
        // Synchronously: the pairing must survive the app being killed right afterwards.
        prefs.edit(commit = true) {
            putString(KEY_HOST, pairing.host.toString())
            putInt(KEY_PORT, pairing.port)
            putString(KEY_PIN, pairing.pin.toBase64Url())
            putNullableString(KEY_LAPTOP_NAME, pairing.laptopName)
            putNullableString(KEY_DEVICE_ID, pairing.deviceId)
            putNullableString(KEY_INTERFACE, pairing.interfaceName)
            putBoolean(KEY_PAIRED_ON_WIFI, pairing.pairedOnWifi)
            putString(KEY_TOKEN, blob)
            putBoolean(KEY_FIRST_STREAM_DONE, false)
            remove(SettingsCodec.KEY_START_ON_OPEN)
        }
        return true
    }

    /**
     * The same laptop at a new address (a pairing link for the already-paired laptop, brief
     * 5.3 "Already paired"): save host, port and interface; the token stays.
     */
    fun updateAddress(host: Ipv4, port: Int, interfaceName: String?) {
        require(port in 1..65535) { "port must be 1..65535" }
        prefs.edit {
            putString(KEY_HOST, host.toString())
            putInt(KEY_PORT, port)
            putNullableString(KEY_INTERFACE, interfaceName)
        }
    }

    /** Discovery found the laptop at [host] (on [interfaceName], when known). */
    fun updateHost(host: Ipv4, interfaceName: String?) {
        prefs.edit {
            putString(KEY_HOST, host.toString())
            if (interfaceName != null) putString(KEY_INTERFACE, interfaceName)
        }
    }

    /** The laptop's name from its latest `welcome`. */
    fun updateLaptopName(name: String) {
        if (name.isNotEmpty() && prefs.getString(KEY_LAPTOP_NAME, null) != name) {
            prefs.edit { putString(KEY_LAPTOP_NAME, name) }
        }
    }

    /**
     * Deletes the pairing: token, laptop, address and pin (and the keystore key). Settings and
     * flags stay. The user should also remove this phone in the laptop's "Paired phones" list.
     */
    fun forgetPairing() {
        prefs.edit(commit = true) {
            for (key in PAIRING_KEYS) remove(key)
        }
        cipher.deleteKey()
    }

    /** The user's settings (unknown stored values fall back to the defaults). */
    var settings: StreamSettings
        get() = SettingsCodec.decode { key -> prefs.getString(key, null) }
        set(value) {
            prefs.edit {
                for ((key, v) in SettingsCodec.encode(value)) putNullableString(key, v)
            }
        }

    /** "Start sending when I open the app", with its default (brief 5.3, 5.6). */
    fun startOnOpen(): Boolean = settings.startOnOpen(firstStreamDone)

    /** A stream to the paired laptop has worked at least once (since pairing). */
    var firstStreamDone: Boolean
        get() = prefs.getBoolean(KEY_FIRST_STREAM_DONE, false)
        set(value) = prefs.edit { putBoolean(KEY_FIRST_STREAM_DONE, value) }

    /**
     * The format of the laptop's last `welcome` (the camera opens with it before the next
     * welcome arrives), or [VideoFormat.DEFAULT].
     */
    var lastFormat: VideoFormat
        get() {
            val parts = prefs.getString(KEY_LAST_FORMAT, null)?.split(',')?.mapNotNull { it.toIntOrNull() }
            if (parts == null || parts.size != 4) return VideoFormat.DEFAULT
            val (w, h, fps, inFlight) = parts
            val ok = w in VideoFormat.MIN_SIDE..VideoFormat.MAX_SIDE && h in VideoFormat.MIN_SIDE..VideoFormat.MAX_SIDE &&
                fps in VideoFormat.MIN_FPS..VideoFormat.MAX_FPS && inFlight in VideoFormat.MIN_IN_FLIGHT..VideoFormat.MAX_IN_FLIGHT
            return if (ok) VideoFormat(w, h, fps, inFlight) else VideoFormat.DEFAULT
        }
        set(value) = prefs.edit {
            putString(KEY_LAST_FORMAT, "${value.width},${value.height},${value.fps},${value.maxInFlight}")
        }

    /**
     * True while a streaming session runs (set when it starts, cleared when it ends cleanly).
     * Found set on launch while the service isn't running = the phone (or the user, from the
     * Active apps list) killed PhoneCam (brief 5.2). Written synchronously.
     */
    var sessionActive: Boolean
        get() = prefs.getBoolean(KEY_SESSION_ACTIVE, false)
        set(value) {
            prefs.edit(commit = true) { putBoolean(KEY_SESSION_ACTIVE, value) }
        }

    /** Why the last session ended (null: never, or it was killed). */
    var lastStopReason: StopReason?
        get() = prefs.getString(KEY_LAST_STOP_REASON, null)?.let { name -> StopReason.entries.firstOrNull { it.name == name } }
        set(value) = prefs.edit { putNullableString(KEY_LAST_STOP_REASON, value?.name) }

    /** The "Allow background activity" dialog was offered once (brief 3.6, 5.6). */
    var batteryPromptShown: Boolean
        get() = prefs.getBoolean(KEY_BATTERY_PROMPT_SHOWN, false)
        set(value) = prefs.edit { putBoolean(KEY_BATTERY_PROMPT_SHOWN, value) }

    /**
     * The optional notification permission was explained and asked for once (Android 13+,
     * brief 5.6). After that, Start never asks again; the Keep running card offers the
     * notification settings instead.
     */
    var notificationPromptShown: Boolean
        get() = prefs.getBoolean(KEY_NOTIFICATION_PROMPT_SHOWN, false)
        set(value) = prefs.edit { putBoolean(KEY_NOTIFICATION_PROMPT_SHOWN, value) }

    private fun SharedPreferences.Editor.putNullableString(key: String, value: String?): SharedPreferences.Editor =
        if (value == null) remove(key) else putString(key, value)

    companion object {
        const val FILE = "phonecam"
        private const val KEY_HOST = "laptop_host"
        private const val KEY_PORT = "laptop_port"
        private const val KEY_PIN = "laptop_pin"
        private const val KEY_LAPTOP_NAME = "laptop_name"
        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_INTERFACE = "laptop_interface"
        private const val KEY_PAIRED_ON_WIFI = "paired_on_wifi"
        private const val KEY_TOKEN = "device_token_encrypted"
        private const val KEY_FIRST_STREAM_DONE = "first_stream_done"
        private const val KEY_LAST_FORMAT = "last_video_format"
        private const val KEY_SESSION_ACTIVE = "session_active"
        private const val KEY_LAST_STOP_REASON = "last_stop_reason"
        private const val KEY_BATTERY_PROMPT_SHOWN = "battery_prompt_shown"
        private const val KEY_NOTIFICATION_PROMPT_SHOWN = "notification_prompt_shown"

        /** Everything [forgetPairing] deletes. */
        private val PAIRING_KEYS = listOf(
            KEY_TOKEN, KEY_HOST, KEY_PORT, KEY_PIN, KEY_LAPTOP_NAME, KEY_DEVICE_ID, KEY_INTERFACE,
            KEY_PAIRED_ON_WIFI, KEY_FIRST_STREAM_DONE, KEY_LAST_FORMAT,
        )
    }
}
