package io.github.muzammilafroz.phonecam.camera

/**
 * Picks the camera's frame-rate range (context.md: bind through a `SessionConfig` with a range
 * from `CameraInfo.getSupportedFrameRateRanges(sessionConfig)`; an unsupported range throws at
 * bind time, so only ever choose one of the supported ranges, or none).
 *
 * The analyzer still drops frames to hold the exact target (FrameRateGovernor), so the range
 * only has to be at least as fast as the target, and no faster than needed (power, heat):
 *
 * 1. Ranges whose upper bound reaches [targetFps]; if none does, the fastest ones.
 * 2. Of those, the smallest upper bound.
 * 3. Of those, the widest range whose lower bound is still at least half the target (lets the
 *    auto-exposure lengthen the exposure in a dim room without dropping to a slide show);
 *    failing that, the one with the highest lower bound.
 */
object FrameRates {
    fun choose(supported: Collection<IntRange>, targetFps: Int): IntRange? {
        val valid = supported.filter { it.first >= 1 && it.last >= it.first }
        if (valid.isEmpty() || targetFps < 1) return null
        val reaching = valid.filter { it.last >= targetFps }
        val pool = reaching.ifEmpty {
            val fastest = valid.maxOf { it.last }
            valid.filter { it.last == fastest }
        }
        val upper = pool.minOf { it.last }
        val tight = pool.filter { it.last == upper }
        val halfTarget = (minOf(targetFps, upper) + 1) / 2
        return tight.filter { it.first >= halfTarget }.minByOrNull { it.first }
            ?: tight.maxByOrNull { it.first }
    }

    /**
     * Must the camera be reopened for a new [targetFps] (the user raised the frame rate while
     * streaming)? The analyzer can only DROP frames, so a target above the bound range's upper
     * bound needs a faster range, but only if [supported] (from the last bind) offers one. A
     * lower target needs nothing: the governor drops frames. [bound] = null: the camera runs
     * without a chosen range (its own default), nothing to gain.
     */
    fun needsRebind(supported: Collection<IntRange>, bound: IntRange?, targetFps: Int): Boolean {
        if (bound == null || targetFps <= bound.last) return false
        val better = choose(supported, targetFps) ?: return false
        return better.last > bound.last
    }
}
