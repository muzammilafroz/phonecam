package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.Clock

/**
 * Decides which camera frames to encode so the stream holds an effective frame rate (brief
 * 5.5), and lowers that rate by itself when the phone can't encode fast enough.
 *
 * - Target fps = the laptop's fps (from `welcome`), or the user's choice (15/24/30) if lower.
 * - Call [shouldKeepFrame] for each camera frame that could be encoded now (the encoder is
 *   free and the client can take a frame); it keeps frames on a steady schedule, with half a
 *   frame interval of slack to absorb camera jitter (like the web page).
 * - Call [onFrameEncoded] with each frame's measured encode time. About every 2 s, if the
 *   average encode time is above 90 % of the frame interval, the effective fps steps down
 *   (30 → 24 → 20 → 15 → 10, never below 10). When encoding has had clear headroom (average
 *   below 60 % of the next higher step's interval) for [UPGRADE_AFTER_MS], it steps back up,
 *   never above the target.
 *
 * Not thread-safe: use it from the camera/encoder pipeline only (or lock around it).
 */
class FrameRateGovernor(private val clock: Clock = Clock.MONOTONIC) {
    private var laptopFps = DEFAULT_FPS
    private var userFps: Int? = null
    private var autoCap: Int? = null

    private val encodeSamples = ArrayDeque<DoubleArray>() // [time, ms]
    private var lastEvaluationAt = clock.nowMs()
    private var headroomSince: Long? = null
    private var nextDueAt = 0.0

    /** The laptop's fps from `welcome` (1..60; other values are clamped). */
    fun setLaptopFps(fps: Int) {
        laptopFps = fps.coerceIn(1, 60)
        clampCap()
    }

    /** The user's choice: 15, 24 or 30, or null for "same as the laptop". */
    fun setUserFps(fps: Int?) {
        userFps = fps?.coerceIn(1, 60)
        clampCap()
    }

    /** min(laptop fps, user choice). */
    val targetFps: Int get() = userFps?.let { minOf(it, laptopFps) } ?: laptopFps

    /** The rate frames are kept at now: [targetFps], or lower if encoding is too slow. */
    val effectiveFps: Int get() = autoCap?.let { minOf(it, targetFps) } ?: targetFps

    /** True while the rate is lowered because encoding is too slow. */
    val isThrottled: Boolean get() = effectiveFps < targetFps

    /** Average encode time over the last ~2 s, or null with no samples (for diagnostics). */
    val averageEncodeMs: Double?
        get() {
            prune(clock.nowMs())
            if (encodeSamples.isEmpty()) return null
            return encodeSamples.sumOf { it[1] } / encodeSamples.size
        }

    /** Should the camera frame arriving at [nowMs] be encoded and sent? */
    fun shouldKeepFrame(nowMs: Long = clock.nowMs()): Boolean {
        val interval = 1000.0 / effectiveFps
        if (nowMs + interval * 0.5 < nextDueAt) return false
        nextDueAt = maxOf(nextDueAt + interval, nowMs.toDouble())
        return true
    }

    /** Record one frame's encode time (YUV conversion + rotation + JPEG), measured at [nowMs]. */
    fun onFrameEncoded(encodeMs: Double, nowMs: Long = clock.nowMs()) {
        if (encodeMs.isNaN() || encodeMs < 0) return
        encodeSamples.addLast(doubleArrayOf(nowMs.toDouble(), encodeMs))
        prune(nowMs)
        if (nowMs - lastEvaluationAt >= EVALUATION_MS && encodeSamples.size >= MIN_SAMPLES) {
            lastEvaluationAt = nowMs
            evaluate(nowMs)
        }
    }

    private fun evaluate(nowMs: Long) {
        val avg = encodeSamples.sumOf { it[1] } / encodeSamples.size
        val current = effectiveFps
        if (avg > SLOW_FRACTION * (1000.0 / current)) {
            val lower = LADDER.firstOrNull { it < current }
            if (lower != null) {
                autoCap = lower
                // Start measuring afresh at the new rate.
                encodeSamples.clear()
            }
            headroomSince = null
            return
        }
        val cap = autoCap ?: run {
            headroomSince = null
            return
        }
        val higher = LADDER.lastOrNull { it > cap } ?: Int.MAX_VALUE
        val nextFps = minOf(higher, targetFps)
        if (avg < FAST_FRACTION * (1000.0 / nextFps)) {
            val since = headroomSince ?: nowMs.also { headroomSince = it }
            if (nowMs - since >= UPGRADE_AFTER_MS) {
                autoCap = if (nextFps >= targetFps) null else nextFps
                headroomSince = null
                encodeSamples.clear()
            }
        } else {
            headroomSince = null
        }
    }

    private fun prune(nowMs: Long) {
        while (encodeSamples.isNotEmpty() && encodeSamples.first()[0] < nowMs - WINDOW_MS) encodeSamples.removeFirst()
    }

    private fun clampCap() {
        val cap = autoCap ?: return
        if (cap >= targetFps) autoCap = null
    }

    /** New session (or the camera restarted): forget measurements and the frame schedule. */
    fun reset(nowMs: Long = clock.nowMs()) {
        encodeSamples.clear()
        headroomSince = null
        lastEvaluationAt = nowMs
        nextDueAt = 0.0
    }

    companion object {
        const val DEFAULT_FPS = 30

        /** Rates the governor steps down through when encoding is too slow. */
        @JvmField
        val LADDER: List<Int> = listOf(30, 24, 20, 15, 10)

        const val WINDOW_MS = 2_000L
        const val EVALUATION_MS = 2_000L
        const val MIN_SAMPLES = 5
        const val SLOW_FRACTION = 0.9
        const val FAST_FRACTION = 0.6
        const val UPGRADE_AFTER_MS = 4_000L
    }
}
