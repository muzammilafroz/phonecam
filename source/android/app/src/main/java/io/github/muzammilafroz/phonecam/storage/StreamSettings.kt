package io.github.muzammilafroz.phonecam.storage

import io.github.muzammilafroz.phonecam.core.stream.QualityPreset
import java.util.Locale

/** Which camera to send. */
enum class CameraFacing { BACK, FRONT;

    /** The other camera (Switch camera). */
    val other: CameraFacing get() = if (this == BACK) FRONT else BACK
}

/**
 * Settings > Rotation (brief 5.5). [AUTO] follows the phone's orientation; the others turn the
 * picture by [manualDegrees] from upright-in-the-phone's-natural-orientation.
 */
enum class RotationSetting(val manualDegrees: Int?) {
    AUTO(null),
    DEG_0(0),
    DEG_90(90),
    DEG_180(180),
    DEG_270(270),
}

/** Settings > Framing: [FIT] sends the whole picture; [FILL] crops it to the laptop's 16:9 frame. */
enum class Framing { FIT, FILL }

/**
 * The user's settings (brief 5.6, plus the owner's zoom decision). All of them apply live to a
 * running stream (`StreamControl.applySettings`).
 *
 * @property flip mirror the picture left-right (the front camera is sent unmirrored by default:
 *   video apps mirror the self-view themselves).
 * @property frameRate 15, 24 or 30 frames per second, or null for "Same as laptop".
 * @property startOnOpenChoice the user's "Start sending when I open the app" switch; null = never
 *   touched since the last pairing (then the default applies: see [startOnOpen]).
 * @property zoom CameraX linear zoom, 0 (widest) to 1 (closest).
 */
data class StreamSettings(
    val camera: CameraFacing = CameraFacing.BACK,
    val rotation: RotationSetting = RotationSetting.AUTO,
    val framing: Framing = Framing.FIT,
    val flip: Boolean = false,
    val quality: QualityPreset = QualityPreset.DEFAULT,
    val frameRate: Int? = null,
    val startOnOpenChoice: Boolean? = null,
    val zoom: Float = 0f,
) {
    /**
     * "Start sending when I open the app": OFF until the first successful stream to the paired
     * laptop ([firstStreamDone]), then ON unless the user turned it off (brief 5.3, 5.6).
     */
    fun startOnOpen(firstStreamDone: Boolean): Boolean = firstStreamDone && (startOnOpenChoice ?: true)

    companion object {
        /** The frame-rate choices besides "Same as laptop" (null). */
        @JvmField
        val FRAME_RATE_CHOICES: List<Int> = listOf(15, 24, 30)
    }
}

/**
 * Turns [StreamSettings] into string values for SharedPreferences and back. Unknown or broken
 * values (an older or newer app version, a hand-edited file) fall back to the defaults instead
 * of crashing. Pure Kotlin: unit-tested on the JVM.
 */
object SettingsCodec {
    const val KEY_CAMERA = "setting_camera"
    const val KEY_ROTATION = "setting_rotation"
    const val KEY_FRAMING = "setting_framing"
    const val KEY_FLIP = "setting_flip"
    const val KEY_QUALITY = "setting_quality"
    const val KEY_FRAME_RATE = "setting_frame_rate"
    const val KEY_START_ON_OPEN = "setting_start_on_open"
    const val KEY_ZOOM = "setting_zoom"

    @JvmField
    val KEYS: List<String> = listOf(KEY_CAMERA, KEY_ROTATION, KEY_FRAMING, KEY_FLIP, KEY_QUALITY, KEY_FRAME_RATE, KEY_START_ON_OPEN, KEY_ZOOM)

    /** The values to store; a null value means "remove the key" (default). */
    fun encode(settings: StreamSettings): Map<String, String?> = mapOf(
        KEY_CAMERA to settings.camera.name,
        KEY_ROTATION to settings.rotation.name,
        KEY_FRAMING to settings.framing.name,
        KEY_FLIP to settings.flip.toString(),
        KEY_QUALITY to settings.quality.name,
        KEY_FRAME_RATE to settings.frameRate?.takeIf { it in StreamSettings.FRAME_RATE_CHOICES }?.toString(),
        KEY_START_ON_OPEN to settings.startOnOpenChoice?.toString(),
        KEY_ZOOM to String.format(Locale.ROOT, "%.3f", clampZoom(settings.zoom)),
    )

    /** Reads settings through [get] (a stored string, or null when missing). */
    fun decode(get: (String) -> String?): StreamSettings {
        val d = StreamSettings()
        return StreamSettings(
            camera = enumOr(get(KEY_CAMERA), d.camera),
            rotation = enumOr(get(KEY_ROTATION), d.rotation),
            framing = enumOr(get(KEY_FRAMING), d.framing),
            flip = boolOr(get(KEY_FLIP)) ?: d.flip,
            quality = enumOr(get(KEY_QUALITY), d.quality),
            frameRate = get(KEY_FRAME_RATE)?.toIntOrNull()?.takeIf { it in StreamSettings.FRAME_RATE_CHOICES },
            startOnOpenChoice = boolOr(get(KEY_START_ON_OPEN)),
            zoom = get(KEY_ZOOM)?.toFloatOrNull()?.let { clampZoom(it) } ?: d.zoom,
        )
    }

    /** [zoom] within 0..1 (NaN becomes 0). */
    fun clampZoom(zoom: Float): Float = if (zoom.isNaN()) 0f else zoom.coerceIn(0f, 1f)

    private inline fun <reified E : Enum<E>> enumOr(value: String?, default: E): E =
        enumValues<E>().firstOrNull { it.name == value } ?: default

    private fun boolOr(value: String?): Boolean? = when (value) {
        "true" -> true
        "false" -> false
        else -> null
    }
}
