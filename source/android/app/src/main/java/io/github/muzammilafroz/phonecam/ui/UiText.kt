package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.diag.Diagnostics
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.service.StreamUiState

/** Small pure helpers of the main screen (unit-tested on the JVM). */
object UiText {

    /**
     * The "Paired laptop" card's fingerprint: first 4 and last 4 bytes ("AB:CD:EF:01…12:34:56:78",
     * brief 5.6), enough to compare with the laptop panel's footer. Never the full value.
     */
    fun shortFingerprint(pin: Fingerprint): String = pin.short()

    /**
     * The preview's `BitmapFactory.Options.inSampleSize`. The picture is shown fitted inside
     * [maxWidth] × [maxHeight] (fitCenter), so it is decoded at the largest power-of-two
     * reduction that is still at least that fitted size: a 1280×720 frame shown 328 px wide
     * decodes at 640×360 instead of full size, a portrait 720×1280 frame in a 600 px tall box
     * at 360×640.
     */
    fun previewSampleSize(srcWidth: Int, srcHeight: Int, maxWidth: Int, maxHeight: Int): Int {
        if (srcWidth <= 0 || srcHeight <= 0 || maxWidth <= 0 || maxHeight <= 0) return 1
        val scale = minOf(maxWidth.toDouble() / srcWidth, maxHeight.toDouble() / srcHeight)
        var sample = 1
        while (sample < 64 && sample * 2 * scale <= 1.0) sample *= 2
        return sample
    }

    /**
     * The "Copy diagnostics" text (brief 5.6) from the live [state], through core `Diagnostics`,
     * whose parameter list has no place for the token, the pairing code, names, addresses or the
     * fingerprint: none of them can end up in a public issue.
     *
     * @param lastStopReason the stored reason, used when this process has no session result.
     * @param lastExitReason the numeric `ApplicationExitInfo.getReason()` (never its description).
     */
    fun diagnostics(
        appVersion: String,
        androidRelease: String,
        sdkInt: Int,
        model: String,
        state: StreamUiState,
        lastStopReason: StopReason?,
        lastExitReason: Int?,
    ): String {
        val stats = state.stats
        return Diagnostics.build(
            appVersion = appVersion,
            androidRelease = androidRelease,
            sdkInt = sdkInt,
            model = model,
            status = if (state.running) state.status else null,
            stopReason = if (state.running) null else state.stopReason ?: lastStopReason,
            lastCloseCode = state.lastCloseCode,
            encodeMs = stats?.encodeMs,
            effectiveFps = stats?.effectiveFps,
            targetFps = stats?.targetFps,
            ackedFps = stats?.ackedFps,
            ackLatencyMs = stats?.ackLatencyMs,
            jpegQuality = stats?.jpegQuality,
            lastExitReason = lastExitReason,
        )
    }
}
