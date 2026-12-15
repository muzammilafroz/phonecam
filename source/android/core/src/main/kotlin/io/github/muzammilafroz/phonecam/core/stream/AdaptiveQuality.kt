package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.Clock
import kotlin.math.roundToInt

/** The user's quality choice (Settings > Quality). */
enum class QualityPreset(val quality: Double) {
    SAVER(0.60),
    BALANCED(0.75),
    BEST(0.88),
    ;

    companion object {
        @JvmField
        val DEFAULT = BALANCED
    }
}

/**
 * JPEG quality that follows the network, like the web page's `adaptQuality` (brief 5.5):
 * every 2 s, if at least 3 frames were acknowledged in the last 2 s, look at their average
 * ack time: above 250 ms go one step (0.05) down, never below 0.45; below 120 ms go one step
 * up, never above the preset. Changing the preset clamps at once. Values are rounded to two
 * decimals.
 *
 * Not thread-safe: [PhoneCamClient] uses it under its lock.
 */
class AdaptiveQuality(preset: QualityPreset = QualityPreset.DEFAULT, private val clock: Clock = Clock.MONOTONIC) {

    var preset: QualityPreset = preset
        set(value) {
            field = value
            if (quality > value.quality) quality = value.quality
        }

    /** The current quality, 0.45..preset. */
    var quality: Double = preset.quality
        private set

    /** [quality] as the 0..100 value `YuvImage.compressToJpeg` takes. */
    val jpegQuality: Int get() = (quality * 100).roundToInt()

    private val samples = ArrayDeque<LongArray>() // [time, rtt]
    private var lastAdaptAt = clock.nowMs()

    /** Record the ack time [rttMs] of one frame, measured at [nowMs]; may adjust [quality]. */
    fun onAck(rttMs: Long, nowMs: Long = clock.nowMs()) {
        samples.addLast(longArrayOf(nowMs, rttMs))
        val cutoff = nowMs - 2 * WINDOW_MS
        while (samples.isNotEmpty() && samples.first()[0] < cutoff) samples.removeFirst()
        adapt(nowMs)
    }

    private fun adapt(nowMs: Long) {
        if (nowMs - lastAdaptAt < WINDOW_MS) return
        var n = 0
        var sum = 0L
        for (s in samples) {
            if (s[0] >= nowMs - WINDOW_MS) {
                n++
                sum += s[1]
            }
        }
        if (n < MIN_SAMPLES) return
        lastAdaptAt = nowMs
        val avg = sum.toDouble() / n
        val target = preset.quality
        if (avg > SLOW_ACK_MS) {
            quality = maxOf(MIN_QUALITY, round2(quality - STEP))
        } else if (avg < FAST_ACK_MS && quality < target) {
            quality = minOf(target, round2(quality + STEP))
        }
        if (quality > target) quality = target
    }

    /** A frame came out bigger than the laptop accepts: drop straight to the minimum. */
    fun onFrameTooBig() {
        quality = MIN_QUALITY
    }

    /** New connection: forget the samples (keep the adapted quality, as the web page does). */
    fun resetWindow(nowMs: Long = clock.nowMs()) {
        samples.clear()
        lastAdaptAt = nowMs
    }

    companion object {
        const val MIN_QUALITY = 0.45
        const val STEP = 0.05
        const val WINDOW_MS = 2_000L
        const val MIN_SAMPLES = 3
        const val SLOW_ACK_MS = 250.0
        const val FAST_ACK_MS = 120.0

        private fun round2(x: Double): Double = Math.round(x * 100) / 100.0
    }
}
