package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.Clock

/**
 * Detects the Android 12+ Quick Settings camera toggle (brief 3.5): with camera access turned
 * off there, apps get no error, only a uniformly black picture. If the frames stay uniformly
 * dark for [durationMs] while the camera is open, [onFrame] reports [Change.BLACK]; the first
 * normal frame afterwards reports [Change.NORMAL].
 *
 * "Uniformly dark" = mean luma ≤ [maxMeanLuma] AND brightest sampled pixel ≤ [maxPeakLuma].
 * The peak check keeps a dark room (noisy, with some brighter pixels) from looking like the
 * toggle. The default thresholds allow both full-range black (Y = 0) and limited-range black
 * (Y = 16), since devices differ.
 *
 * The thresholds are constructor parameters because they are a guess until checked on real
 * phones (manual checklist: turn the toggle off while streaming, and stream a dark room / the
 * phone face down, which must NOT be reported).
 *
 * Only enable it ([enabled]) when `SensorPrivacyManager.supportsSensorToggle(CAMERA)` is true.
 * Not thread-safe: feed it from the analyzer thread only.
 */
class BlackFrameDetector(
    var enabled: Boolean,
    private val clock: Clock = Clock.MONOTONIC,
    private val durationMs: Long = DEFAULT_DURATION_MS,
    private val maxMeanLuma: Int = DEFAULT_MAX_MEAN_LUMA,
    private val maxPeakLuma: Int = DEFAULT_MAX_PEAK_LUMA,
) {
    enum class Change { BLACK, NORMAL }

    private var darkSince: Long? = null

    /** True while the black state is reported (until the next normal frame or [reset]). */
    var isBlack: Boolean = false
        private set

    /**
     * Feed one frame's mean luma (0..255) and its brightest sampled luma [peakLuma] (0..255).
     * Both are required: the peak check is what tells a dark room or a phone lying face down
     * (dark, but noisy) from the toggle's uniformly black picture. Returns a change, or null
     * when nothing changed.
     */
    fun onFrame(meanLuma: Int, peakLuma: Int, nowMs: Long = clock.nowMs()): Change? {
        if (!enabled) return if (isBlack) normal() else null
        val dark = meanLuma <= maxMeanLuma && peakLuma <= maxPeakLuma
        if (!dark) {
            darkSince = null
            return if (isBlack) normal() else null
        }
        val since = darkSince ?: nowMs.also { darkSince = it }
        if (!isBlack && nowMs - since >= durationMs) {
            isBlack = true
            return Change.BLACK
        }
        return null
    }

    private fun normal(): Change {
        isBlack = false
        darkSince = null
        return Change.NORMAL
    }

    /** The camera closed or rebound: start over (no change is reported). */
    fun reset() {
        darkSince = null
        isBlack = false
    }

    companion object {
        const val DEFAULT_DURATION_MS = 2_000L
        const val DEFAULT_MAX_MEAN_LUMA = 20
        const val DEFAULT_MAX_PEAK_LUMA = 28
    }
}
