package io.github.muzammilafroz.phonecam.camera

import android.content.Context
import android.hardware.SensorPrivacyManager
import android.os.Build
import android.util.Log
import android.util.Range
import android.util.Size
import android.view.OrientationEventListener
import androidx.camera.core.Camera
import androidx.camera.core.CameraSelector
import androidx.camera.core.CameraState
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.SessionConfig
import androidx.camera.core.ZoomState
import androidx.camera.core.resolutionselector.AspectRatioStrategy
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.LiveData
import androidx.lifecycle.Observer
import io.github.muzammilafroz.phonecam.core.control.CameraCondition
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.stream.BlackFrameDetector
import io.github.muzammilafroz.phonecam.core.stream.FrameRateGovernor
import io.github.muzammilafroz.phonecam.service.ZoomInfo
import io.github.muzammilafroz.phonecam.storage.CameraFacing
import io.github.muzammilafroz.phonecam.storage.Framing
import io.github.muzammilafroz.phonecam.storage.RotationSetting
import io.github.muzammilafroz.phonecam.storage.StreamSettings
import java.util.concurrent.Executor
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import kotlin.math.abs

/**
 * CameraX for the streaming service (brief 5.5): one `ImageAnalysis` use case bound to the
 * service's lifecycle through a `SessionConfig` (with a supported frame-rate range, context.md),
 * the analyzer that copies frames out quickly, the encoder thread, the black-frame detector, the
 * orientation listener (Auto rotation) and zoom.
 *
 * "Release the camera" = [unbind]: the use cases are unbound; the foreground service is never
 * stopped or changed here (brief 3.2c).
 *
 * Threading: every public method on the MAIN thread (CameraX binding must happen there).
 * [Listener] calls arrive on the main thread. The analyzer runs on its own thread and the
 * encoder on another; [frameSink] is read from those.
 */
class CameraPipeline(
    context: Context,
    private val owner: LifecycleOwner,
    private val listener: Listener,
) {
    /** Camera events for the service. All on the main thread. */
    interface Listener {
        /** A CameraX state change, mapped with [CameraStates]. */
        fun onCameraCondition(condition: CameraCondition)

        /** The black-frame detector (Quick Settings camera toggle) changed its mind. */
        fun onBlackFrames(change: BlackFrameDetector.Change)

        /** A camera was bound; [facing] may differ from the setting when the phone lacks that camera. */
        fun onCameraBound(facing: CameraFacing)

        /** The available cameras or the zoom state changed (refresh the UI). */
        fun onCameraInfoChanged()
    }

    /**
     * Where frames go (analyzer and encoder threads). Null = nobody wants frames: the analyzer
     * only feeds the black-frame detector.
     */
    interface FrameSink : FrameEncoder.Sink {
        /** May a frame be encoded now? (`PhoneCamClient.canSendFrameNow()`.) */
        fun readyForFrame(): Boolean
    }

    /** The encode settings the analyzer reads for each frame (replaced as a whole). */
    private data class EncodeConfig(
        val manualDegrees: Int?,
        val mirror: Boolean,
        val fill: Boolean,
        val targetWidth: Int,
        val targetHeight: Int,
    )

    private val appContext = context.applicationContext
    private val mainExecutor: Executor = ContextCompat.getMainExecutor(appContext)
    private val analysisExecutor: ExecutorService = Executors.newSingleThreadExecutor { r -> Thread(r, "PhoneCam-analysis") }

    /** Frame pacing; guarded by itself (analyzer, encoder and main threads use it). */
    private val governor = FrameRateGovernor()

    /** True on Android 12+ phones with a Quick Settings camera switch (brief 3.5). */
    val cameraToggleSupported: Boolean = supportsCameraToggle(appContext)

    /** Guarded by itself (analyzer thread; reset from the main thread). */
    private val detector = BlackFrameDetector(enabled = cameraToggleSupported)
    private val encoder = FrameEncoder { ms -> synchronized(governor) { governor.onFrameEncoded(ms) } }

    @Volatile
    var frameSink: FrameSink? = null

    @Volatile
    private var encodeConfig = EncodeConfig(null, mirror = false, fill = false, targetWidth = 16, targetHeight = 9)
    private var scratch = ByteArray(0) // analyzer thread only
    private var lastFrameWarning = System.nanoTime() - WARN_EVERY_NS // analyzer thread only

    private var provider: ProcessCameraProvider? = null
    private var closed = false
    private var settings = StreamSettings()
    private var wantedFormat: VideoFormat? = null // bound, or to bind once the provider is ready
    private var camera: Camera? = null
    private var analysis: ImageAnalysis? = null
    private var stateData: LiveData<CameraState>? = null
    private var zoomData: LiveData<ZoomState>? = null
    private var deviceRotation = Rotations.ROTATION_0

    /** The frame-rate ranges the bound camera offered, and the one it was bound with (null: none). */
    private var supportedRanges: List<IntRange> = emptyList()
    private var boundRange: IntRange? = null

    /** Keeps an earlier binding's last state (e.g. CLOSED + an error) out of the new one. */
    private val staleState = CameraStates.StaleValueFilter<CameraState>()

    private val stateObserver = Observer<CameraState> { state ->
        if (!staleState.accept(state)) return@Observer
        CameraStates.conditionFor(state.type, state.error?.code)?.let { listener.onCameraCondition(it) }
    }
    private val zoomObserver = Observer<ZoomState> { listener.onCameraInfoChanged() }

    private val orientationListener = object : OrientationEventListener(appContext) {
        override fun onOrientationChanged(orientation: Int) {
            val rotation = Rotations.surfaceRotationFor(orientation, deviceRotation)
            if (rotation != deviceRotation) {
                deviceRotation = rotation
                if (settings.rotation == RotationSetting.AUTO) analysis?.targetRotation = rotation
            }
        }
    }

    private val analyzer = ImageAnalysis.Analyzer { image ->
        try {
            analyze(image)
        } catch (e: RuntimeException) {
            // At most one line every 10 s: a broken frame source must not flood the log.
            val now = System.nanoTime()
            if (now - lastFrameWarning > WARN_EVERY_NS) {
                lastFrameWarning = now
                Log.w(TAG, "A camera frame couldn't be read (${e.javaClass.simpleName}).")
            }
        } finally {
            image.close() // quickly: CameraX delivers the next frame only after this
        }
    }

    /** Starts loading CameraX (asynchronous). A [bind] before it is ready happens once it is. */
    fun init() {
        val future = ProcessCameraProvider.getInstance(appContext)
        future.addListener({
            if (closed) return@addListener
            val p = try {
                future.get()
            } catch (e: Exception) { // ExecutionException / InterruptedException: no camera stack
                Log.w(TAG, "CameraX couldn't start (${e.javaClass.simpleName}).")
                if (wantedFormat != null) listener.onCameraCondition(CameraCondition.FATAL)
                return@addListener
            }
            provider = p
            listener.onCameraInfoChanged()
            wantedFormat?.let { bindNow(it) }
        }, mainExecutor)
    }

    /** The settings in effect; [bind] and [updateSettings] change them. */
    val currentSettings: StreamSettings get() = settings

    /**
     * Binds (or rebinds) the camera for [format] with [settings]. Resets the frame pacing and
     * the black-frame detector (core: call `BlackFrameDetector.reset()` on every BindCamera).
     */
    fun bind(format: VideoFormat, settings: StreamSettings) {
        if (closed) return
        this.settings = settings
        wantedFormat = format
        synchronized(detector) { detector.reset() }
        synchronized(governor) {
            governor.setLaptopFps(format.fps)
            governor.setUserFps(settings.frameRate)
            governor.reset()
        }
        updateEncodeConfig()
        if (provider != null) bindNow(format)
    }

    /** Releases the camera (unbinds the use cases only). */
    fun unbind() {
        wantedFormat = null
        detach()
        orientationListener.disable()
    }

    /** True while a camera is bound (or waiting for CameraX to load to be bound). */
    val isBound: Boolean get() = wantedFormat != null

    /**
     * Applies changed settings live: a different camera, or a frame rate faster than the bound
     * camera's frame-rate range, rebinds (if bound); the rest changes the encoder, the frame
     * pacing or the zoom at once (a lower frame rate only drops more frames).
     */
    fun updateSettings(newSettings: StreamSettings) {
        val old = settings
        settings = newSettings
        synchronized(governor) { governor.setUserFps(newSettings.frameRate) }
        updateEncodeConfig()
        val format = wantedFormat
        if (format != null) {
            val otherCamera = newSettings.camera != old.camera
            val faster = camera != null && FrameRates.needsRebind(supportedRanges, boundRange, targetFps(format, newSettings))
            if (otherCamera || faster) {
                bind(format, newSettings)
                return
            }
        }
        if (newSettings.rotation != old.rotation) applyRotationMode()
        if (newSettings.zoom != old.zoom) camera?.cameraControl?.setLinearZoom(newSettings.zoom)
    }

    /** The laptop's frame rate from `welcome` (also set by [bind]). */
    fun setLaptopFps(fps: Int) {
        synchronized(governor) { governor.setLaptopFps(fps) }
    }

    /** Does the phone have a camera facing [facing]? Null while CameraX is still loading. */
    fun hasCamera(facing: CameraFacing): Boolean? {
        val p = provider ?: return null
        return try {
            p.hasCamera(selectorFor(facing))
        } catch (_: Exception) { // CameraInfoUnavailableException
            false
        }
    }

    /** True if the phone has both cameras (Switch camera makes sense). */
    fun canSwitchCamera(): Boolean = hasCamera(CameraFacing.BACK) == true && hasCamera(CameraFacing.FRONT) == true

    /** The bound camera's zoom, or null. */
    fun zoomInfo(): ZoomInfo? {
        val z = zoomData?.value ?: return null
        return ZoomInfo(z.minZoomRatio, z.maxZoomRatio, z.linearZoom)
    }

    /** Frame-rate numbers for the UI and diagnostics: (effective fps, target fps, average encode ms). */
    fun pacing(): Triple<Int, Int, Double?> = synchronized(governor) {
        Triple(governor.effectiveFps, governor.targetFps, governor.averageEncodeMs)
    }

    /** Releases everything; the pipeline can't be used afterwards. */
    fun shutdown() {
        if (closed) return
        frameSink = null
        unbind()
        closed = true
        analysisExecutor.shutdownNow()
        encoder.shutdown()
    }

    // ------------------------------------------------------------------ binding (main thread)

    private fun bindNow(format: VideoFormat) {
        val p = provider ?: return
        detach()
        val facing = when {
            hasCamera(settings.camera) == true -> settings.camera
            hasCamera(settings.camera.other) == true -> settings.camera.other
            else -> {
                Log.w(TAG, "This phone reports no usable camera.")
                listener.onCameraCondition(CameraCondition.FATAL)
                return
            }
        }
        val selector = selectorFor(facing)
        val useCase = ImageAnalysis.Builder()
            .setResolutionSelector(resolutionFor(format))
            .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
            .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_YUV_420_888)
            .setTargetRotation(targetRotation())
            .build()
        useCase.setAnalyzer(analysisExecutor, analyzer)
        val bound = try {
            bindWithFrameRate(p, selector, useCase, targetFps(format, settings))
        } catch (e: RuntimeException) { // IllegalArgumentException / IllegalStateException from CameraX
            Log.w(TAG, "The camera couldn't be opened (${e.javaClass.simpleName}).")
            useCase.clearAnalyzer()
            listener.onCameraCondition(CameraCondition.FATAL)
            return
        }
        camera = bound
        analysis = useCase
        // Observe the NEW camera only (the old one's observers were removed in detach()). The
        // state it holds right now is from before this binding (observe() delivers it at once):
        // the filter drops it.
        stateData = bound.cameraInfo.cameraState.also {
            staleState.arm(it.value)
            it.observe(owner, stateObserver)
        }
        zoomData = bound.cameraInfo.zoomState.also { it.observe(owner, zoomObserver) }
        bound.cameraControl.setLinearZoom(settings.zoom)
        applyRotationMode()
        listener.onCameraBound(facing)
        listener.onCameraInfoChanged()
    }

    /**
     * Binds with the best supported frame-rate range for [targetFps] (context.md: only a range
     * from `getSupportedFrameRateRanges(sessionConfig)`; an unsupported one throws at bind).
     * If binding with a range fails anyway, binds once more without one.
     */
    private fun bindWithFrameRate(p: ProcessCameraProvider, selector: CameraSelector, useCase: ImageAnalysis, targetFps: Int): Camera {
        val plain = SessionConfig(listOf(useCase))
        val supported = try {
            p.getCameraInfo(selector).getSupportedFrameRateRanges(plain).map { it.lower..it.upper }
        } catch (_: RuntimeException) {
            emptyList()
        }
        supportedRanges = supported
        val range = FrameRates.choose(supported, targetFps)
            ?: return p.bindToLifecycle(owner, selector, plain)
        val withRange = SessionConfig.Builder(listOf(useCase)).setFrameRateRange(Range(range.first, range.last)).build()
        return try {
            p.bindToLifecycle(owner, selector, withRange).also { boundRange = range }
        } catch (e: IllegalArgumentException) {
            Log.w(TAG, "Binding with a frame-rate range failed (${e.javaClass.simpleName}); retrying without one.")
            p.unbindAll()
            p.bindToLifecycle(owner, selector, plain)
        }
    }

    /** The frame rate the camera should deliver: the user's choice, at most the laptop's. */
    private fun targetFps(format: VideoFormat, settings: StreamSettings): Int =
        settings.frameRate?.let { minOf(it, format.fps) } ?: format.fps

    /** Unbinds and forgets the current camera, without telling the controller anything. */
    private fun detach() {
        stateData?.removeObserver(stateObserver)
        zoomData?.removeObserver(zoomObserver)
        stateData = null
        zoomData = null
        staleState.clear()
        supportedRanges = emptyList()
        boundRange = null
        analysis?.clearAnalyzer()
        analysis = null
        val hadCamera = camera != null
        camera = null
        provider?.unbindAll()
        if (hadCamera) listener.onCameraInfoChanged()
    }

    /** Auto: follow the device (orientation listener on); manual: the natural orientation. */
    private fun applyRotationMode() {
        if (settings.rotation == RotationSetting.AUTO && wantedFormat != null) {
            if (orientationListener.canDetectOrientation()) orientationListener.enable()
        } else {
            orientationListener.disable()
        }
        analysis?.targetRotation = targetRotation()
    }

    private fun targetRotation(): Int = if (settings.rotation == RotationSetting.AUTO) deviceRotation else Rotations.ROTATION_0

    private fun updateEncodeConfig() {
        val format = wantedFormat ?: VideoFormat.DEFAULT
        encodeConfig = EncodeConfig(
            manualDegrees = settings.rotation.manualDegrees,
            mirror = settings.flip,
            fill = settings.framing == Framing.FILL,
            targetWidth = format.width,
            targetHeight = format.height,
        )
    }

    // ------------------------------------------------------------------ analyzer thread

    private fun analyze(image: ImageProxy) {
        val planes = image.planes
        if (planes.size < 3) return
        val yPlane = planes[0]
        if (cameraToggleSupported) {
            val luma = YuvFrames.lumaStats(yPlane.buffer, yPlane.rowStride, yPlane.pixelStride, image.width, image.height)
            val change = synchronized(detector) { detector.onFrame(luma.mean, luma.peak) }
            if (change != null) mainExecutor.execute { if (!closed && wantedFormat != null) listener.onBlackFrames(change) }
        }
        val sink = frameSink ?: return
        // Drop the frame unless the encoder is free and the laptop can take one now; then let
        // the governor hold the frame rate.
        if (encoder.isBusy || !sink.readyForFrame()) return
        if (!synchronized(governor) { governor.shouldKeepFrame() }) return
        val width = image.width and 1.inv()
        val height = image.height and 1.inv()
        if (width < 2 || height < 2) return
        val u = planes[1]
        val v = planes[2]
        val needed = YuvFrames.scratchSize(width, yPlane.pixelStride, u.pixelStride, v.pixelStride)
        if (scratch.size < needed) scratch = ByteArray(needed)
        val buffer = encoder.claim(YuvFrames.nv21Size(width, height)) ?: return
        try {
            YuvFrames.yuv420ToNv21(
                width, height,
                yPlane.buffer, yPlane.rowStride, yPlane.pixelStride,
                u.buffer, u.rowStride, u.pixelStride,
                v.buffer, v.rowStride, v.pixelStride,
                buffer, scratch,
            )
        } catch (e: RuntimeException) {
            encoder.release()
            throw e
        }
        val cfg = encodeConfig
        val rotation = Rotations.frameRotation(image.imageInfo.rotationDegrees, cfg.manualDegrees)
        encoder.encode(width, height, rotation, cfg.mirror, cfg.fill, cfg.targetWidth, cfg.targetHeight, sink)
    }

    private companion object {
        const val TAG = "PhoneCamCamera"
        const val WARN_EVERY_NS = 10_000_000_000L

        fun selectorFor(facing: CameraFacing): CameraSelector =
            if (facing == CameraFacing.FRONT) CameraSelector.DEFAULT_FRONT_CAMERA else CameraSelector.DEFAULT_BACK_CAMERA

        /**
         * About the laptop's size (CameraX sizes are in the sensor's landscape orientation),
         * the closest larger size first, with the matching aspect ratio. Without a selector
         * ImageAnalysis would pick about 640×480.
         */
        fun resolutionFor(format: VideoFormat): ResolutionSelector {
            val long = maxOf(format.width, format.height)
            val short = minOf(format.width, format.height)
            val ratio = long.toDouble() / short
            val aspect = if (abs(ratio - 4.0 / 3.0) < abs(ratio - 16.0 / 9.0)) {
                AspectRatioStrategy.RATIO_4_3_FALLBACK_AUTO_STRATEGY
            } else {
                AspectRatioStrategy.RATIO_16_9_FALLBACK_AUTO_STRATEGY
            }
            return ResolutionSelector.Builder()
                .setAspectRatioStrategy(aspect)
                .setResolutionStrategy(ResolutionStrategy(Size(long, short), ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER))
                .build()
        }

        fun supportsCameraToggle(context: Context): Boolean {
            if (Build.VERSION.SDK_INT < 31) return false
            return try {
                context.getSystemService(SensorPrivacyManager::class.java)
                    ?.supportsSensorToggle(SensorPrivacyManager.Sensors.CAMERA) == true
            } catch (_: RuntimeException) {
                false
            }
        }
    }
}
