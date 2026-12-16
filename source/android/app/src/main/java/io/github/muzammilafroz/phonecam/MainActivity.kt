package io.github.muzammilafroz.phonecam

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.DialogInterface
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.ImageView
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.isVisible
import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.pairing.PairingPlan
import io.github.muzammilafroz.phonecam.service.PreviewListener
import io.github.muzammilafroz.phonecam.service.StartProblem
import io.github.muzammilafroz.phonecam.service.StatusText
import io.github.muzammilafroz.phonecam.service.StreamControl
import io.github.muzammilafroz.phonecam.service.StreamNotifications
import io.github.muzammilafroz.phonecam.service.StreamUiState
import io.github.muzammilafroz.phonecam.storage.PhoneCamStore
import io.github.muzammilafroz.phonecam.storage.StreamSettings
import io.github.muzammilafroz.phonecam.ui.AutoStartRules
import io.github.muzammilafroz.phonecam.ui.AutoStartRules.Opened
import io.github.muzammilafroz.phonecam.ui.CameraPermissionRules
import io.github.muzammilafroz.phonecam.ui.MainScreen
import io.github.muzammilafroz.phonecam.ui.MainViewModel
import io.github.muzammilafroz.phonecam.ui.OemTips
import io.github.muzammilafroz.phonecam.ui.SettingsChoices
import io.github.muzammilafroz.phonecam.ui.UiMessage
import io.github.muzammilafroz.phonecam.ui.UiText
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.max
import kotlin.math.roundToInt

/**
 * PhoneCam's only screen (brief 5.3, 5.6), the only exported component.
 *
 * - Pairing links (`phonecam://pair?…`) arrive in [onCreate] / [onNewIntent]. The link is read
 *   once and removed from the intent at once (never logged); a recreated activity (rotation,
 *   process death: `savedInstanceState != null`) or a relaunch from Recents
 *   (FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY, which re-delivers the original intent) never reads it
 *   again. [MainViewModel] checks it, asks for confirmation and pairs.
 * - Start sending: explanation, then Android's CAMERA prompt (checked at EVERY Start: "Only this
 *   time" ends with the session), then once the optional notification prompt (Android 13+),
 *   then `StreamService.start` while this activity is visible (brief 3.2).
 * - The service's live state ([StreamService.state]) drives the status card; commands go through
 *   the bound [StreamControl] (flags 0: binding never creates the service).
 * - "Start sending when I open the app" starts in [onResume] when the app was really opened
 *   (not after a rotation, a pairing link, an alert tap, the screen turning on, or coming back
 *   from a settings page PhoneCam opened). Coming back from Home or Recents counts, also when
 *   the phone killed PhoneCam in the background meanwhile (the activity is then restored from
 *   its saved state in a new process).
 *
 * Every view is rebuilt from state in [render]; the view model keeps what must survive
 * rotation and resizing (no orientation lock: large screens ignore it anyway).
 */
class MainActivity : ComponentActivity() {
    private val vm: MainViewModel by viewModels()
    private lateinit var store: PhoneCamStore
    private lateinit var notifications: StreamNotifications
    private lateinit var views: Views
    private val mainHandler = Handler(Looper.getMainLooper())

    private var control: StreamControl? = null
    private var bound = false
    private var started = false
    private var resumed = false

    /** The next onResume may auto-start ("Start sending when I open the app"). */
    private var autoStartArmed = false

    /**
     * A pairing link or an alert opened the app: no auto-start at the next onResume, whichever
     * order onNewIntent and onRestart come in.
     */
    private var noAutoStartThisTime = false

    /** The user left with Home/Recents (not a screen-off, not a screen PhoneCam opened itself). */
    private var userLeft = false

    /** PhoneCam opened a settings page or a system dialog: coming back isn't "opening the app". */
    private var openedOtherScreen = false

    private var shownDialog: AlertDialog? = null
    private var shownDialogKey: Any? = null

    private var rendering = false
    private var renderAgain = false
    private var zoomTracking = false

    private val previewDecoder: ExecutorService = Executors.newSingleThreadExecutor { r -> Thread(r, "PhoneCam-preview") }
    private val decoding = AtomicBoolean(false)
    private var hasPreviewFrame = false
    private var previewWanted = false

    // What Android says about PhoneCam (binder calls): read in onResume and after a permission
    // answer, not at every render (the screen re-renders about once a second while streaming).
    private var cameraAllowed = false
    private var canPostNotifications = false
    private var ignoringBattery = false

    /** The view references, looked up once. */
    private class Views(a: ComponentActivity) {
        val mainScreen: View = a.findViewById(R.id.main_screen)
        val helpScreen: View = a.findViewById(R.id.help_screen)
        val messageCard: View = a.findViewById(R.id.message_card)
        val messageText: TextView = a.findViewById(R.id.message_text)
        val messageAction: Button = a.findViewById(R.id.message_action)
        val messageDismiss: Button = a.findViewById(R.id.message_dismiss)
        val busyCard: View = a.findViewById(R.id.busy_card)
        val busyText: TextView = a.findViewById(R.id.busy_text)
        val pairingSteps: View = a.findViewById(R.id.pairing_steps_card)
        val statusText: TextView = a.findViewById(R.id.status_text)
        val statusAction: Button = a.findViewById(R.id.status_action)
        val previewFrame: View = a.findViewById(R.id.preview_frame)
        val preview: ImageView = a.findViewById(R.id.preview)
        val startButton: Button = a.findViewById(R.id.start_button)
        val pauseButton: Button = a.findViewById(R.id.pause_button)
        val zoomLabel: TextView = a.findViewById(R.id.zoom_label)
        val zoomBar: SeekBar = a.findViewById(R.id.zoom_bar)
        val settingsCard: View = a.findViewById(R.id.settings_card)
        val spinners: Map<SettingsChoices.Field, Spinner> = mapOf(
            SettingsChoices.Field.CAMERA to a.findViewById(R.id.camera_spinner),
            SettingsChoices.Field.ROTATION to a.findViewById(R.id.rotation_spinner),
            SettingsChoices.Field.FRAMING to a.findViewById(R.id.framing_spinner),
            SettingsChoices.Field.QUALITY to a.findViewById(R.id.quality_spinner),
            SettingsChoices.Field.FRAME_RATE to a.findViewById(R.id.fps_spinner),
        )
        val flipSwitch: Switch = a.findViewById(R.id.flip_switch)
        val startOnOpenSwitch: Switch = a.findViewById(R.id.start_on_open_switch)
        val startOnOpenHint: View = a.findViewById(R.id.start_on_open_hint)
        val keepRunningCard: View = a.findViewById(R.id.keep_running_card)
        val notificationsText: TextView = a.findViewById(R.id.notifications_text)
        val notificationSettings: Button = a.findViewById(R.id.notification_settings_button)
        val backgroundText: TextView = a.findViewById(R.id.background_text)
        val backgroundButtons: View = a.findViewById(R.id.background_buttons)
        val batteryButton: Button = a.findViewById(R.id.battery_button)
        val tipsButton: Button = a.findViewById(R.id.tips_button)
        val laptopCard: View = a.findViewById(R.id.laptop_card)
        val laptopName: TextView = a.findViewById(R.id.laptop_name)
        val laptopAddress: TextView = a.findViewById(R.id.laptop_address)
        val laptopFingerprint: TextView = a.findViewById(R.id.laptop_fingerprint)
        val forgetButton: Button = a.findViewById(R.id.forget_button)
        val diagnosticsButton: Button = a.findViewById(R.id.diagnostics_button)
        val versionText: TextView = a.findViewById(R.id.version_text)
        val helpBack: View = a.findViewById(R.id.help_back)
        val helpNotificationsText: TextView = a.findViewById(R.id.help_notifications_text)
        val helpNotificationSettings: Button = a.findViewById(R.id.help_notification_settings)
        val helpBatteryText: TextView = a.findViewById(R.id.help_battery_text)
        val helpBatteryButton: Button = a.findViewById(R.id.help_battery_button)
        val helpTipsTitle: TextView = a.findViewById(R.id.help_tips_title)
        val helpTipsText: TextView = a.findViewById(R.id.help_tips_text)
        val helpAppSettings: Button = a.findViewById(R.id.help_app_settings)
    }

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
            control = (service as? StreamService.LocalBinder)?.control
            render()
        }

        override fun onServiceDisconnected(name: ComponentName?) {
            control = null
            render()
        }

        // When a session ends the service is destroyed, and Android reports this binding as dead:
        // it would never connect to the next session's service. Bind again (still with flags 0).
        override fun onBindingDied(name: ComponentName?) {
            control = null
            if (bound) unbindService(this)
            bound = started && bindService(Intent(this@MainActivity, StreamService::class.java), this, 0)
            render()
        }
    }

    /** Back on the help screen returns to the main screen (predictive back aware). */
    private val backFromHelp = object : OnBackPressedCallback(false) {
        override fun handleOnBackPressed() {
            vm.screen = MainViewModel.Screen.MAIN
        }
    }

    private val cameraPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        refreshSystemState()
        if (granted) {
            vm.cameraPermanentlyDenied = false
            vm.cameraDenialUnclear = false
            askNotificationsThenStart()
        } else {
            // For good only if Android really won't ask again (a dismissed first prompt also
            // says "denied"): then point to the app's settings.
            val verdict = CameraPermissionRules.afterDenial(
                rationaleBefore = vm.cameraRationaleBeforeRequest,
                rationaleAfter = shouldShowRequestPermissionRationale(Manifest.permission.CAMERA),
                unclearBefore = vm.cameraDenialUnclear,
                forGoodBefore = vm.cameraPermanentlyDenied,
            )
            vm.cameraPermanentlyDenied = verdict == CameraPermissionRules.Verdict.FOR_GOOD
            vm.cameraDenialUnclear = verdict == CameraPermissionRules.Verdict.UNCLEAR
            vm.localProblem = StartProblem.NO_CAMERA_PERMISSION
        }
    }

    // Optional (brief 5.6): PhoneCam starts whatever the answer is.
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        refreshSystemState()
        startNow()
    }

    // ------------------------------------------------------------------ lifecycle

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        store = PhoneCamStore(this)
        notifications = StreamNotifications(this)
        setContentView(R.layout.activity_main)
        views = Views(this)
        setUpInsets()
        setUpControls()
        refreshSystemState()
        onBackPressedDispatcher.addCallback(this, backFromHelp)

        // A recreated activity (rotation, process death) or a relaunch from Recents gets the
        // ORIGINAL intent again: its pairing link was already handled (or must not be reused).
        val fromHistory = (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0
        val opened = consumeIntent(intent, handleLink = savedInstanceState == null && !fromHistory)
        // A fresh launch opens the app. A recreated activity carries over how it was left, so
        // the onRestart rule below also holds when the phone killed PhoneCam in the background
        // (or a setting changed meanwhile) and the activity comes back from its saved state:
        // back from Home or Recents counts, a rotation or a settings page PhoneCam opened not.
        // That holds whatever the replayed intent carries: a task first opened by a pairing link
        // or an alert gets that link or alert back at every recreation (see AutoStartRules).
        if (savedInstanceState != null) {
            userLeft = savedInstanceState.getBoolean(STATE_USER_LEFT)
            openedOtherScreen = savedInstanceState.getBoolean(STATE_OPENED_OTHER_SCREEN)
        }
        autoStartArmed = AutoStartRules.armedAtCreate(
            opened = opened,
            restored = savedInstanceState != null,
            fromHistory = fromHistory,
            userLeft = userLeft,
            openedOtherScreen = openedOtherScreen,
        )
        if (savedInstanceState != null) {
            userLeft = false
            openedOtherScreen = false
        }

        StreamService.state.observe(this) { render() }
        vm.changes.observe(this) { render() }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        val opened = consumeIntent(intent, handleLink = true)
        setIntent(intent)
        // Never auto-start because of a pairing link or an alert tap (brief 5.3).
        if (opened != Opened.PLAIN) noAutoStartThisTime = true
    }

    override fun onRestart() {
        super.onRestart()
        // Back from Home or Recents counts as opening the app again; turning the screen back on
        // or returning from a settings page PhoneCam opened does not.
        if (userLeft && !openedOtherScreen) autoStartArmed = true
        userLeft = false
        openedOtherScreen = false
    }

    override fun onUserLeaveHint() {
        super.onUserLeaveHint()
        userLeft = true
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        // How the user left (see onCreate): no state of the settings widgets is saved, they are
        // always rebuilt from the store (android:saveEnabled="false" in the layout).
        outState.putBoolean(STATE_USER_LEFT, userLeft)
        outState.putBoolean(STATE_OPENED_OTHER_SCREEN, openedOtherScreen)
    }

    override fun onStart() {
        super.onStart()
        started = true
        // Flags 0: binding never creates the service; we're connected while it runs.
        bound = bindService(Intent(this, StreamService::class.java), connection, 0)
        vm.onVisible()
    }

    override fun onResume() {
        super.onResume()
        resumed = true
        // Permissions may have changed in Settings meanwhile (brief 5.6: re-check in onResume).
        refreshSystemState()
        if (cameraAllowed) {
            vm.cameraPermanentlyDenied = false
            vm.cameraDenialUnclear = false
            if (vm.localProblem == StartProblem.NO_CAMERA_PERMISSION) vm.localProblem = null
        }
        render()
        maybeAutoStart()
    }

    override fun onPause() {
        resumed = false
        super.onPause()
    }

    override fun onStop() {
        started = false
        control?.setPreviewListener(null)
        if (bound) unbindService(connection)
        bound = false
        control = null
        vm.onHidden()
        super.onStop()
    }

    override fun onDestroy() {
        // Dismiss without touching the state: the recreated activity shows the dialog again.
        shownDialog?.setOnCancelListener(null)
        shownDialog?.dismiss()
        shownDialog = null
        previewDecoder.shutdownNow()
        super.onDestroy()
    }

    private fun refreshSystemState() {
        cameraAllowed = cameraGranted()
        canPostNotifications = notifications.canPost()
        ignoringBattery = isIgnoringBatteryOptimizations()
    }

    /**
     * Reads (and removes) what [intent] carries: a pairing link (handed to the view model if
     * [handleLink]) or the hint of an end-of-session alert. The link holds a single-use code:
     * it is never logged, and the data and extras are cleared from the intent at once.
     */
    private fun consumeIntent(intent: Intent, handleLink: Boolean): Opened {
        val data = intent.data
        if (data != null) {
            val raw = data.toString()
            intent.data = null
            intent.replaceExtras(null as Bundle?) // Chrome may add the fallback URL (also with the code)
            if (handleLink) vm.onPairingLink(raw)
            return Opened.LINK
        }
        if (intent.hasExtra(StreamService.EXTRA_STOP_REASON)) {
            // Only a hint (anyone can send it to this exported activity): the screen shows the
            // stored reason, so this only keeps "start when I open the app" from starting.
            intent.removeExtra(StreamService.EXTRA_STOP_REASON)
            return Opened.ALERT
        }
        return Opened.PLAIN
    }

    private fun maybeAutoStart() {
        val armed = autoStartArmed && !noAutoStartThisTime
        autoStartArmed = false
        noAutoStartThisTime = false
        if (!armed) return
        if (StreamService.isSessionRunning || !store.isPaired() || !store.startOnOpen()) return
        if (vm.busy != MainViewModel.Busy.NONE || vm.pending != null) return
        requestStart()
    }

    // ------------------------------------------------------------------ set-up

    private fun setUpInsets() {
        val density = resources.displayMetrics.density
        val pad = resources.getDimensionPixelSize(R.dimen.screen_padding)
        val maxContent = resources.getDimensionPixelSize(R.dimen.content_max_width)
        // Centre a readable column on wide windows (tablets, landscape, resized windows).
        val windowWidth = (resources.configuration.screenWidthDp * density).roundToInt()
        val side = max(pad, (windowWidth - maxContent) / 2)
        for (screen in listOf(views.mainScreen, views.helpScreen)) {
            ViewCompat.setOnApplyWindowInsetsListener(screen) { view, insets ->
                val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
                view.setPadding(side + bars.left, pad + bars.top, side + bars.right, pad + bars.bottom)
                insets
            }
        }
    }

    private fun setUpControls() {
        views.versionText.text = getString(R.string.main_version, BuildConfig.VERSION_NAME)
        views.startButton.setOnClickListener { onPrimaryClicked() }
        views.pauseButton.setOnClickListener { onPauseClicked() }
        views.statusAction.setOnClickListener { onStatusActionClicked() }
        views.messageDismiss.setOnClickListener { vm.message = null }
        views.messageAction.setOnClickListener {
            vm.message = null
            vm.screen = MainViewModel.Screen.HELP
        }
        views.notificationSettings.setOnClickListener { openNotificationSettings() }
        views.helpNotificationSettings.setOnClickListener { openNotificationSettings() }
        views.batteryButton.setOnClickListener { vm.dialog = MainViewModel.Dialog.BATTERY_EXPLAIN }
        views.helpBatteryButton.setOnClickListener { vm.dialog = MainViewModel.Dialog.BATTERY_EXPLAIN }
        views.tipsButton.setOnClickListener { vm.screen = MainViewModel.Screen.HELP }
        views.helpAppSettings.setOnClickListener { openAppSettings() }
        views.helpBack.setOnClickListener { onBackPressedDispatcher.onBackPressed() }
        views.forgetButton.setOnClickListener { vm.dialog = MainViewModel.Dialog.FORGET_CONFIRM }
        views.diagnosticsButton.setOnClickListener { copyDiagnostics() }

        val maker = OemTips.makerOf(Build.MANUFACTURER, Build.BRAND)
        views.helpTipsTitle.setText(OemTips.titleRes(maker))
        views.helpTipsText.setText(OemTips.tipRes(maker))

        for ((field, spinner) in views.spinners) {
            val labels = SettingsChoices.labels(field).map { getString(it) }
            spinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_item, labels).apply {
                setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
            }
            spinner.setSelection(SettingsChoices.position(store.settings, field), false)
            spinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                    // Also called after setSelection from render(): only a real change applies.
                    val current = store.settings
                    val changed = SettingsChoices.withChoice(current, field, position)
                    if (changed != current) applySettings(changed)
                }

                override fun onNothingSelected(parent: AdapterView<*>?) = Unit
            }
        }
        // The camera choice needs both a back and a front camera (else the service uses the one
        // there is).
        views.spinners.getValue(SettingsChoices.Field.CAMERA).isEnabled = hasBackAndFrontCamera()

        views.flipSwitch.setOnCheckedChangeListener { _, checked ->
            val s = store.settings
            if (s.flip != checked) applySettings(s.copy(flip = checked))
        }
        views.startOnOpenSwitch.setOnCheckedChangeListener { _, checked ->
            if (store.startOnOpen() != checked) applySettings(store.settings.copy(startOnOpenChoice = checked))
        }

        views.zoomBar.max = SettingsChoices.ZOOM_STEPS
        views.zoomBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar, progress: Int, fromUser: Boolean) {
                if (!fromUser) return
                val zoom = SettingsChoices.progressToZoom(progress)
                val c = liveControl()
                when {
                    c != null -> c.setZoom(zoom) // applied at once (and saved)
                    !zoomTracking -> saveZoom(zoom) // keyboard / accessibility step
                }
            }

            override fun onStartTrackingTouch(seekBar: SeekBar) {
                zoomTracking = true
            }

            override fun onStopTrackingTouch(seekBar: SeekBar) {
                zoomTracking = false
                val zoom = SettingsChoices.progressToZoom(seekBar.progress)
                liveControl()?.setZoom(zoom) ?: saveZoom(zoom)
            }
        })
    }

    // ------------------------------------------------------------------ actions

    /** The bound control while a session runs (commands to a stopped service do nothing). */
    private fun liveControl(): StreamControl? = control?.takeIf { StreamService.isSessionRunning }

    private fun onPrimaryClicked() {
        if (StreamService.state.value?.running == true || StreamService.isSessionRunning) stopStream() else requestStart()
    }

    private fun onPauseClicked() {
        val paused = StreamService.state.value?.userPaused == true
        val c = liveControl()
        when {
            c == null -> serviceAction(if (paused) StreamService.ACTION_RESUME else StreamService.ACTION_PAUSE)
            paused -> c.resume()
            else -> c.pause()
        }
    }

    private fun onStatusActionClicked() {
        when (currentModel().secondary) {
            MainScreen.Secondary.RECONNECT -> liveControl()?.reconnect() ?: requestStart()
            MainScreen.Secondary.START_AGAIN -> requestStart()
            MainScreen.Secondary.CAMERA_SETTINGS -> openAppSettings()
            MainScreen.Secondary.NONE -> Unit
        }
    }

    /**
     * Start sending (also Reconnect after a session ended, and "Start" while running to clear a
     * camera block). Permission order (brief 5.6): a one-sentence explanation before each of
     * Android's prompts; CAMERA every time it isn't granted, notifications once.
     */
    private fun requestStart() {
        vm.localProblem = null
        if (!store.isPaired()) {
            vm.localProblem = StartProblem.NOT_PAIRED
            return
        }
        if (vm.busy != MainViewModel.Busy.NONE || vm.pending != null) return
        when {
            cameraGranted() -> askNotificationsThenStart()
            // Ask Android anyway (no explanation first): if it really won't ask any more it
            // answers "denied" at once and the app-settings message shows again; if it does
            // ask after all, the user simply sees its prompt.
            vm.cameraPermanentlyDenied -> requestCameraPermission()
            else -> vm.dialog = MainViewModel.Dialog.CAMERA_EXPLAIN
        }
    }

    /** Android's CAMERA prompt; remembers what it said about a rationale just before. */
    private fun requestCameraPermission() {
        vm.cameraRationaleBeforeRequest = shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)
        cameraPermission.launch(Manifest.permission.CAMERA)
    }

    private fun askNotificationsThenStart() {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED &&
            !store.notificationPromptShown
        ) {
            vm.dialog = MainViewModel.Dialog.NOTIFICATIONS_EXPLAIN
        } else {
            startNow()
        }
    }

    private fun startNow() {
        // The camera permission may have gone meanwhile ("Only this time" ended).
        if (!cameraGranted()) {
            vm.localProblem = StartProblem.NO_CAMERA_PERMISSION
            return
        }
        vm.localProblem = StreamService.start(this)
        render()
    }

    private fun stopStream() {
        liveControl()?.stop() ?: serviceAction(StreamService.ACTION_STOP)
    }

    /** A command to the running service when not bound (yet): the notification's actions. */
    private fun serviceAction(action: String) {
        if (!StreamService.isSessionRunning) return
        try {
            startService(Intent(this, StreamService::class.java).setAction(action))
        } catch (_: IllegalStateException) {
            // Not in the foreground any more: nothing to do (the user isn't looking).
        } catch (_: SecurityException) {
        }
    }

    private fun applySettings(settings: StreamSettings) {
        val c = liveControl()
        if (c != null) c.applySettings(settings) else store.settings = settings
        render()
    }

    private fun saveZoom(zoom: Float) {
        store.settings = store.settings.copy(zoom = zoom)
    }

    /** Asks the camera service which way the cameras face (needs no permission). */
    private fun hasBackAndFrontCamera(): Boolean = try {
        val cm = getSystemService(CameraManager::class.java)
        val facings = cm?.cameraIdList?.mapNotNull { id -> cm.getCameraCharacteristics(id).get(CameraCharacteristics.LENS_FACING) }?.toSet()
        facings == null || (CameraCharacteristics.LENS_FACING_BACK in facings && CameraCharacteristics.LENS_FACING_FRONT in facings)
    } catch (_: Exception) {
        true // CameraAccessException and friends: let the service decide at bind time
    }

    private fun cameraGranted(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    private fun isIgnoringBatteryOptimizations(): Boolean =
        getSystemService(PowerManager::class.java)?.isIgnoringBatteryOptimizations(packageName) == true

    private fun openAppSettings() {
        openOtherScreen(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", packageName, null)))
    }

    private fun openNotificationSettings() {
        val intent = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
        if (!openOtherScreen(intent)) openAppSettings()
    }

    /**
     * Android's "Allow background activity" dialog (brief 3.6), offered only after the first
     * successful stream. Falls back to the battery optimisation list, then the app's settings
     * page, on phones without that dialog (context.md).
     *
     * BatteryLife: lint warns that Google Play restricts this dialog to some app types. PhoneCam
     * isn't distributed on Play, and a camera kept streaming in the background during calls is
     * exactly the case the exemption exists for (brief 3.6 requires offering it).
     */
    @SuppressLint("BatteryLife")
    private fun openBatteryDialog() {
        val request = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.fromParts("package", packageName, null))
        if (openOtherScreen(request)) return
        if (openOtherScreen(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))) return
        openAppSettings()
    }

    private fun openOtherScreen(intent: Intent): Boolean = try {
        startActivity(intent)
        openedOtherScreen = true
        true
    } catch (_: ActivityNotFoundException) {
        false
    } catch (_: SecurityException) {
        false
    }

    private fun copyDiagnostics() {
        val text = UiText.diagnostics(
            appVersion = BuildConfig.VERSION_NAME,
            androidRelease = Build.VERSION.RELEASE.orEmpty(),
            sdkInt = Build.VERSION.SDK_INT,
            model = Build.MODEL.orEmpty(),
            state = StreamService.state.value ?: StreamUiState.IDLE,
            lastStopReason = store.lastStopReason,
            lastExitReason = vm.lastExitReason(),
        )
        val clipboard = getSystemService(ClipboardManager::class.java) ?: return
        clipboard.setPrimaryClip(ClipData.newPlainText(getString(R.string.diagnostics_clip_label), text))
        // Android 13+ confirms copies itself.
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, R.string.diagnostics_copied, Toast.LENGTH_SHORT).show()
    }

    // ------------------------------------------------------------------ preview (brief 5.5)

    /**
     * The latest JPEG sent to the laptop (at most about 5 per second, only while this screen
     * is visible): decoded and downsampled on a background thread; frames arriving while one
     * is still being decoded are skipped.
     */
    private val previewListener = PreviewListener { jpeg ->
        if (!started || !decoding.compareAndSet(false, true)) return@PreviewListener
        val maxWidth = views.previewFrame.width.takeIf { it > 0 } ?: views.statusText.width.takeIf { it > 0 } ?: DEFAULT_PREVIEW_WIDTH
        val maxHeight = resources.getDimensionPixelSize(R.dimen.preview_max_height)
        try {
            previewDecoder.execute {
                val bitmap = decodePreview(jpeg, maxWidth, maxHeight)
                mainHandler.post {
                    decoding.set(false)
                    if (started && previewWanted && bitmap != null) {
                        views.preview.setImageBitmap(bitmap)
                        hasPreviewFrame = true
                        views.previewFrame.isVisible = true
                    }
                }
            }
        } catch (_: RejectedExecutionException) {
            decoding.set(false)
        }
    }

    private fun decodePreview(jpeg: ByteArray, maxWidth: Int, maxHeight: Int): Bitmap? = try {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(jpeg, 0, jpeg.size, bounds)
        val options = BitmapFactory.Options().apply {
            inSampleSize = UiText.previewSampleSize(bounds.outWidth, bounds.outHeight, maxWidth, maxHeight)
            inPreferredConfig = Bitmap.Config.RGB_565 // half the memory; plenty for a preview
        }
        BitmapFactory.decodeByteArray(jpeg, 0, jpeg.size, options)
    } catch (_: RuntimeException) {
        null
    } catch (_: OutOfMemoryError) {
        null
    }

    // ------------------------------------------------------------------ rendering

    private fun currentModel(): MainScreen.Model {
        val pairing = store.pairing()
        return MainScreen.model(
            MainScreen.Input(
                paired = pairing != null && store.hasToken(),
                laptopName = pairing?.laptopName,
                state = StreamService.state.value ?: StreamUiState.IDLE,
                lastStopReason = store.lastStopReason,
                localProblem = vm.localProblem,
                cameraGranted = cameraAllowed,
                cameraPermanentlyDenied = vm.cameraPermanentlyDenied,
                pairingBusy = vm.busy != MainViewModel.Busy.NONE || vm.pending != null,
            ),
        )
    }

    /** Rebuilds the screen from the current state (re-entrant calls are folded into one more pass). */
    private fun render() {
        if (!::views.isInitialized) return
        if (rendering) {
            renderAgain = true
            return
        }
        rendering = true
        try {
            do {
                renderAgain = false
                renderOnce()
            } while (renderAgain)
        } finally {
            rendering = false
        }
    }

    private fun renderOnce() {
        val state = StreamService.state.value ?: StreamUiState.IDLE
        val pairing = store.pairing()
        val paired = pairing != null && store.hasToken()
        val model = currentModel()
        val screen = vm.screen

        views.mainScreen.isVisible = screen == MainViewModel.Screen.MAIN
        views.helpScreen.isVisible = screen == MainViewModel.Screen.HELP
        backFromHelp.isEnabled = screen == MainViewModel.Screen.HELP

        renderMessage()
        renderBusy()
        views.pairingSteps.isVisible = model.showPairingSteps
        renderStatus(model, state)
        renderSettings(paired)
        renderKeepRunning(paired)
        views.laptopCard.isVisible = paired
        if (pairing != null) {
            views.laptopName.text = pairing.laptopName?.takeIf { it.isNotBlank() } ?: getString(R.string.laptop_unnamed)
            views.laptopAddress.text = getString(R.string.laptop_address, pairing.host.toString(), pairing.port)
            views.laptopFingerprint.text = getString(R.string.laptop_fingerprint, UiText.shortFingerprint(pairing.pin))
        }
        views.forgetButton.isEnabled = vm.busy == MainViewModel.Busy.NONE
        renderHelp()
        maybeOfferBattery(state)
        renderDialog()
    }

    private fun renderMessage() {
        val message = vm.message
        views.messageCard.isVisible = message != null
        if (message == null) return
        views.messageText.text = messageText(message)
        views.messageAction.isVisible = message.kind.action == UiMessage.Action.KEEP_RUNNING_HELP
    }

    private fun messageText(message: UiMessage): CharSequence {
        val laptop = message.text ?: getString(R.string.the_laptop)
        return when (message.kind) {
            UiMessage.Kind.PAIRED -> listOf(
                getString(R.string.msg_paired, laptop),
                getString(R.string.msg_paired_note),
                getString(R.string.msg_paired_next),
            ).joinToString("\n\n")
            UiMessage.Kind.ALREADY_PAIRED -> getString(R.string.msg_already_paired, laptop)
            UiMessage.Kind.RATE_LIMITED -> {
                val (count, minutes) = UiMessage.waitTime(message.number)
                val wait = resources.getQuantityString(if (minutes) R.plurals.wait_minutes else R.plurals.wait_seconds, count, count)
                getString(R.string.msg_rate_limited, wait)
            }
            else -> getText(message.kind.res) // keeps the <b> of "Pair a phone"
        }
    }

    private fun renderBusy() {
        val text = when (vm.busy) {
            MainViewModel.Busy.NONE -> null
            MainViewModel.Busy.CHECKING_LINK -> R.string.main_pairing_checking
            MainViewModel.Busy.PAIRING -> R.string.main_pairing_in_progress
            MainViewModel.Busy.FORGETTING -> R.string.main_forgetting
        }
        views.busyCard.isVisible = text != null
        if (text != null) views.busyText.setText(text)
    }

    private fun renderStatus(model: MainScreen.Model, state: StreamUiState) {
        views.statusText.text = lineText(model.status)

        views.statusAction.isVisible = model.secondary != MainScreen.Secondary.NONE
        when (model.secondary) {
            MainScreen.Secondary.RECONNECT -> views.statusAction.setText(R.string.main_reconnect)
            MainScreen.Secondary.START_AGAIN -> views.statusAction.setText(R.string.main_start)
            MainScreen.Secondary.CAMERA_SETTINGS -> views.statusAction.setText(R.string.main_open_app_settings)
            MainScreen.Secondary.NONE -> Unit
        }

        views.startButton.isVisible = model.showPrimary
        views.startButton.isEnabled = model.primaryEnabled
        views.startButton.setText(
            when (model.primary) {
                MainScreen.Primary.START -> R.string.main_start
                MainScreen.Primary.RECONNECT -> R.string.main_reconnect
                MainScreen.Primary.STOP -> R.string.action_stop
            },
        )
        views.pauseButton.isVisible = model.showPause
        views.pauseButton.setText(if (model.pauseIsResume) R.string.action_resume else R.string.action_pause)

        // The preview only while frames are being sent and this screen is visible.
        previewWanted = model.showPreview
        if (!model.showPreview) {
            if (hasPreviewFrame) {
                views.preview.setImageDrawable(null)
                hasPreviewFrame = false
            }
        }
        views.previewFrame.isVisible = model.showPreview && hasPreviewFrame
        val c = liveControl()
        if (model.showPreview && started && c != null) c.setPreviewListener(previewListener) else control?.setPreviewListener(null)

        // Zoom (owner decision): remembered between sessions, applied live.
        val zoom = state.zoom
        val fixed = zoom != null && !zoom.isZoomable
        views.zoomLabel.isVisible = model.showPrimary
        views.zoomBar.isVisible = model.showPrimary
        views.zoomLabel.setText(if (fixed) R.string.main_zoom_fixed else R.string.main_zoom)
        views.zoomBar.isEnabled = !fixed
        if (!zoomTracking) views.zoomBar.progress = SettingsChoices.zoomToProgress(store.settings.zoom)
    }

    private fun lineText(line: MainScreen.Line): CharSequence = when (line) {
        is MainScreen.Line.Session ->
            StatusText.screenLine(resources, line.status, line.laptopName, line.fps, line.quality, line.cameraToggleSupported)
        is MainScreen.Line.Message -> if (line.args.isEmpty()) getText(line.res) else getString(line.res, *line.args.toTypedArray())
    }

    private fun renderSettings(paired: Boolean) {
        views.settingsCard.isVisible = paired
        if (!paired) return
        val settings = store.settings
        for ((field, spinner) in views.spinners) {
            val position = SettingsChoices.position(settings, field)
            if (spinner.selectedItemPosition != position) spinner.setSelection(position, false)
        }
        if (views.flipSwitch.isChecked != settings.flip) views.flipSwitch.isChecked = settings.flip
        // Off until the first successful stream to this laptop (brief 5.3, 5.6).
        val firstStreamDone = store.firstStreamDone
        val startOnOpen = store.startOnOpen()
        views.startOnOpenSwitch.isEnabled = firstStreamDone
        if (views.startOnOpenSwitch.isChecked != startOnOpen) views.startOnOpenSwitch.isChecked = startOnOpen
        views.startOnOpenHint.isVisible = !firstStreamDone
    }

    private fun renderKeepRunning(paired: Boolean) {
        views.keepRunningCard.isVisible = paired
        if (!paired) return
        val canPost = canPostNotifications
        views.notificationsText.setText(if (canPost) R.string.notifications_on else R.string.notifications_off)
        views.notificationSettings.isVisible = !canPost
        // The battery dialog and the phone tips only after the first successful stream (5.6).
        val firstStreamDone = store.firstStreamDone
        val ignoring = ignoringBattery
        views.backgroundText.isVisible = firstStreamDone
        views.backgroundButtons.isVisible = firstStreamDone
        views.backgroundText.setText(if (ignoring) R.string.background_allowed else R.string.background_limited)
        views.batteryButton.isVisible = !ignoring
    }

    private fun renderHelp() {
        if (vm.screen != MainViewModel.Screen.HELP) return
        val canPost = canPostNotifications
        views.helpNotificationsText.setText(if (canPost) R.string.notifications_on else R.string.notifications_off)
        views.helpNotificationSettings.isVisible = !canPost
        val ignoring = ignoringBattery
        views.helpBatteryText.setText(if (ignoring) R.string.background_allowed else R.string.background_limited)
        views.helpBatteryButton.isVisible = !ignoring
    }

    /** Offers the battery dialog once, right after the first successful stream (brief 5.6). */
    private fun maybeOfferBattery(state: StreamUiState) {
        if (!resumed || vm.dialog != MainViewModel.Dialog.NONE || vm.pending != null) return
        if (state.status != Status.STREAMING) return
        if (!store.firstStreamDone || store.batteryPromptShown) return
        store.batteryPromptShown = true
        if (!ignoringBattery) vm.dialog = MainViewModel.Dialog.BATTERY_EXPLAIN
    }

    // ------------------------------------------------------------------ dialogs

    /**
     * Shows the dialog the state asks for. Dialogs are rebuilt after rotation from the view
     * model; only a button or Cancel changes that state (never the dismissal on destroy).
     */
    private fun renderDialog() {
        val pending = vm.pending
        val wanted: Any? = pending ?: vm.dialog.takeIf { it != MainViewModel.Dialog.NONE }
        if (wanted != null && wanted == shownDialogKey && shownDialog?.isShowing == true) return
        shownDialog?.setOnCancelListener(null)
        shownDialog?.dismiss()
        shownDialog = null
        shownDialogKey = null
        if (wanted == null || isFinishing) return
        val dialog = when (wanted) {
            is MainViewModel.PendingPairing -> pairDialog(wanted)
            MainViewModel.Dialog.FORGET_CONFIRM -> forgetDialog()
            MainViewModel.Dialog.CAMERA_EXPLAIN -> explainDialog(R.string.explain_camera_title, R.string.explain_camera, R.string.action_cancel) { ok ->
                vm.dialog = MainViewModel.Dialog.NONE
                if (ok) requestCameraPermission()
            }
            MainViewModel.Dialog.NOTIFICATIONS_EXPLAIN -> explainDialog(R.string.explain_notifications_title, R.string.explain_notifications, R.string.action_not_now) { ok ->
                vm.dialog = MainViewModel.Dialog.NONE
                store.notificationPromptShown = true
                if (ok && Build.VERSION.SDK_INT >= 33) notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS) else startNow()
            }
            MainViewModel.Dialog.BATTERY_EXPLAIN -> explainDialog(R.string.explain_battery_title, R.string.explain_battery, R.string.action_not_now) { ok ->
                vm.dialog = MainViewModel.Dialog.NONE
                if (ok) openBatteryDialog()
            }
            else -> return
        }
        shownDialog = dialog
        shownDialogKey = wanted
        dialog.show()
        if (wanted is MainViewModel.PendingPairing || wanted == MainViewModel.Dialog.CAMERA_EXPLAIN) {
            // No tapjacking of "Pair", or of the step towards the camera (brief 5.6): ignore
            // taps while another window covers the button.
            dialog.getButton(DialogInterface.BUTTON_POSITIVE)?.filterTouchesWhenObscured = true
        }
    }

    /** The pairing confirmation, worded as brief 5.3 says. */
    private fun pairDialog(p: MainViewModel.PendingPairing): AlertDialog {
        var text = getString(R.string.pair_confirm_message, p.link.host.toString())
        if (p.plan == PairingPlan.REPLACES_CURRENT_LAPTOP) {
            val name = p.currentLaptopName?.takeIf { it.isNotBlank() }
            text += "\n\n" + if (name != null) getString(R.string.pair_confirm_replaces, name) else getString(R.string.pair_confirm_replaces_unnamed)
        }
        return AlertDialog.Builder(this)
            .setTitle(R.string.pair_confirm_title)
            .setMessage(text)
            .setPositiveButton(R.string.pair_confirm_pair) { _, _ -> vm.confirmPairing { stopStream() } }
            .setNegativeButton(R.string.action_cancel) { _, _ -> vm.cancelPairing() }
            .setOnCancelListener { vm.cancelPairing() }
            .create()
    }

    private fun forgetDialog(): AlertDialog {
        val name = store.pairing()?.laptopName?.takeIf { it.isNotBlank() } ?: getString(R.string.the_laptop)
        return AlertDialog.Builder(this)
            .setTitle(R.string.forget_title)
            .setMessage(getString(R.string.forget_message, name))
            .setPositiveButton(R.string.forget_confirm) { _, _ -> vm.forgetLaptop { stopStream() } }
            .setNegativeButton(R.string.action_cancel) { _, _ -> vm.dialog = MainViewModel.Dialog.NONE }
            .setOnCancelListener { vm.dialog = MainViewModel.Dialog.NONE }
            .create()
    }

    /** A one-sentence explanation before one of Android's own prompts or screens. */
    private fun explainDialog(@StringRes title: Int, @StringRes message: Int, @StringRes negative: Int, done: (Boolean) -> Unit): AlertDialog =
        AlertDialog.Builder(this)
            .setTitle(title)
            .setMessage(message)
            .setPositiveButton(R.string.action_continue) { _, _ -> done(true) }
            .setNegativeButton(negative) { _, _ -> done(false) }
            .setOnCancelListener { done(false) }
            .create()

    private companion object {
        const val DEFAULT_PREVIEW_WIDTH = 640
        const val STATE_USER_LEFT = "user_left"
        const val STATE_OPENED_OTHER_SCREEN = "opened_other_screen"
    }
}
