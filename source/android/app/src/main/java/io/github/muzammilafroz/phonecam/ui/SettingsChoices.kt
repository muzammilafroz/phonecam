package io.github.muzammilafroz.phonecam.ui

import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.stream.QualityPreset
import io.github.muzammilafroz.phonecam.storage.CameraFacing
import io.github.muzammilafroz.phonecam.storage.Framing
import io.github.muzammilafroz.phonecam.storage.RotationSetting
import io.github.muzammilafroz.phonecam.storage.StreamSettings

/**
 * The drop-down settings of the main screen (brief 5.6) and how each list position maps to a
 * [StreamSettings] value. Pure Kotlin: unit-tested on the JVM, so the spinner order, the labels
 * and the stored values can't drift apart.
 */
object SettingsChoices {

    /** One drop-down on the main screen. */
    enum class Field { CAMERA, ROTATION, FRAMING, QUALITY, FRAME_RATE }

    private val CAMERAS = listOf(CameraFacing.BACK, CameraFacing.FRONT)
    private val ROTATIONS = listOf(
        RotationSetting.AUTO,
        RotationSetting.DEG_0,
        RotationSetting.DEG_90,
        RotationSetting.DEG_180,
        RotationSetting.DEG_270,
    )
    private val FRAMINGS = listOf(Framing.FIT, Framing.FILL)
    private val QUALITIES = listOf(QualityPreset.SAVER, QualityPreset.BALANCED, QualityPreset.BEST)

    /** null = "Same as laptop". */
    private val FRAME_RATES: List<Int?> = listOf<Int?>(null) + StreamSettings.FRAME_RATE_CHOICES

    /** The label of each position of [field]'s drop-down, in order. */
    fun labels(field: Field): List<Int> = when (field) {
        Field.CAMERA -> listOf(R.string.setting_camera_back, R.string.setting_camera_front)
        Field.ROTATION -> listOf(
            R.string.setting_rotation_auto,
            R.string.setting_rotation_0,
            R.string.setting_rotation_90,
            R.string.setting_rotation_180,
            R.string.setting_rotation_270,
        )
        Field.FRAMING -> listOf(R.string.setting_framing_fit, R.string.setting_framing_fill)
        Field.QUALITY -> listOf(R.string.setting_quality_saver, R.string.setting_quality_balanced, R.string.setting_quality_best)
        Field.FRAME_RATE -> listOf(R.string.setting_fps_same, R.string.setting_fps_15, R.string.setting_fps_24, R.string.setting_fps_30)
    }

    /** The label shown next to [field]'s drop-down. */
    @StringRes
    fun title(field: Field): Int = when (field) {
        Field.CAMERA -> R.string.setting_camera
        Field.ROTATION -> R.string.setting_rotation
        Field.FRAMING -> R.string.setting_framing
        Field.QUALITY -> R.string.setting_quality
        Field.FRAME_RATE -> R.string.setting_frame_rate
    }

    /** The position [settings] has in [field]'s drop-down. */
    fun position(settings: StreamSettings, field: Field): Int {
        val index = when (field) {
            Field.CAMERA -> CAMERAS.indexOf(settings.camera)
            Field.ROTATION -> ROTATIONS.indexOf(settings.rotation)
            Field.FRAMING -> FRAMINGS.indexOf(settings.framing)
            Field.QUALITY -> QUALITIES.indexOf(settings.quality)
            Field.FRAME_RATE -> FRAME_RATES.indexOf(settings.frameRate)
        }
        return if (index >= 0) index else 0
    }

    /**
     * [settings] with [field] set to the choice at [position]; unchanged for a position outside
     * the list (a drop-down reporting "nothing selected").
     */
    fun withChoice(settings: StreamSettings, field: Field, position: Int): StreamSettings {
        if (position !in labels(field).indices) return settings
        return when (field) {
            Field.CAMERA -> settings.copy(camera = CAMERAS[position])
            Field.ROTATION -> settings.copy(rotation = ROTATIONS[position])
            Field.FRAMING -> settings.copy(framing = FRAMINGS[position])
            Field.QUALITY -> settings.copy(quality = QUALITIES[position])
            Field.FRAME_RATE -> settings.copy(frameRate = FRAME_RATES[position])
        }
    }

    /** The zoom slider's range: 0..[ZOOM_STEPS] for CameraX linear zoom 0..1. */
    const val ZOOM_STEPS = 100

    fun zoomToProgress(zoom: Float): Int =
        (if (zoom.isNaN()) 0f else zoom.coerceIn(0f, 1f) * ZOOM_STEPS).let { kotlin.math.round(it).toInt() }

    fun progressToZoom(progress: Int): Float = progress.coerceIn(0, ZOOM_STEPS).toFloat() / ZOOM_STEPS
}
