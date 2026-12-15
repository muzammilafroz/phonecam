package io.github.muzammilafroz.phonecam.core.diag

import io.github.muzammilafroz.phonecam.core.PROTOCOL_VERSION
import io.github.muzammilafroz.phonecam.core.Text
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import java.util.Locale

/**
 * The "Copy diagnostics" text (brief 5.6). Users may paste it into PUBLIC issues, so it must
 * never contain the token, the pairing code, the laptop's or the phone's name, IP addresses or
 * the certificate fingerprint. The parameter list makes that structural: there is no parameter
 * for any of them, numbers are numbers, the state is an enum, and the three free-text values
 * (app version, Android version, model) are reduced to a short, plain character set.
 */
object Diagnostics {
    private val VERSION_CHARS = Regex("[^0-9A-Za-z.+_-]")
    private val MODEL_CHARS = Regex("[^0-9A-Za-z .+_()-]")

    /**
     * @param appVersion `versionName` (e.g. "1.0.0").
     * @param androidRelease `Build.VERSION.RELEASE` (e.g. "16").
     * @param sdkInt `Build.VERSION.SDK_INT`.
     * @param model `Build.MODEL` (a product code such as "SM-G991B", not a personal name).
     * @param status the current [Status], or null when the service isn't running.
     * @param stopReason why the last session stopped, if known.
     * @param lastCloseCode the last WebSocket close code from the laptop.
     * @param encodeMs the average JPEG encode time.
     * @param effectiveFps the frame rate frames are kept at.
     * @param targetFps the laptop's (or the user's) frame rate.
     * @param ackedFps frames per second the laptop accepted recently.
     * @param ackLatencyMs the average time to an ack.
     * @param jpegQuality the current JPEG quality (0..100).
     * @param lastExitReason the numeric `ApplicationExitInfo.getReason()` of the previous
     *   process exit (never its description, which may contain other text).
     */
    @JvmStatic
    @JvmOverloads
    fun build(
        appVersion: String,
        androidRelease: String,
        sdkInt: Int,
        model: String,
        status: Status?,
        stopReason: StopReason? = null,
        lastCloseCode: Int? = null,
        encodeMs: Double? = null,
        effectiveFps: Int? = null,
        targetFps: Int? = null,
        ackedFps: Double? = null,
        ackLatencyMs: Double? = null,
        jpegQuality: Int? = null,
        lastExitReason: Int? = null,
    ): String {
        val lines = ArrayList<String>()
        lines += "PhoneCam for Android diagnostics"
        lines += "App version: ${plain(appVersion, VERSION_CHARS, 32)}"
        lines += "Protocol version: $PROTOCOL_VERSION"
        lines += "Android: ${plain(androidRelease, VERSION_CHARS, 20)} (API $sdkInt)"
        lines += "Model: ${plain(model, MODEL_CHARS, 40)}"
        lines += "State: ${status?.name?.lowercase(Locale.ROOT) ?: "not running"}"
        if (stopReason != null) lines += "Last stop: ${stopReason.name.lowercase(Locale.ROOT)}"
        lines += "Last close code: ${lastCloseCode?.toString() ?: "none"}"
        lines += "Encode time: ${encodeMs?.let { "${fmt(it)} ms" } ?: "not measured"}"
        lines += "Frame rate: " + when {
            effectiveFps == null -> "unknown"
            targetFps != null && targetFps != effectiveFps -> "$effectiveFps fps (target $targetFps, lowered: encoding is slow)"
            else -> "$effectiveFps fps"
        }
        if (ackedFps != null) lines += "Frames accepted by the laptop: ${fmt(ackedFps)} fps"
        lines += "Ack latency: ${ackLatencyMs?.let { "${fmt(it)} ms" } ?: "unknown"}"
        if (jpegQuality != null) lines += "JPEG quality: $jpegQuality"
        lines += "Last exit reason: ${lastExitReason?.toString() ?: "unknown"}"
        return lines.joinToString("\n")
    }

    private fun plain(text: String, disallowed: Regex, max: Int): String {
        val cleaned = Text.cutCodePoints(Text.clean(text).replace(disallowed, ""), max)
        return cleaned.ifEmpty { "unknown" }
    }

    private fun fmt(value: Double): String =
        if (value.isNaN() || value.isInfinite()) "unknown" else String.format(Locale.ROOT, "%.1f", value)
}
