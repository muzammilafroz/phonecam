package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class FrameRateGovernorTest {
    private val clock = ManualScheduler(startMs = 0)

    /** Camera frames at [cameraFps] for [ms]; returns how many were kept. */
    private fun FrameRateGovernor.run(ms: Long, cameraFps: Int = 30, encodeMs: Double? = null): Int {
        var kept = 0
        val step = 1000.0 / cameraFps
        var t = 0.0
        val start = clock.nowMs()
        while (t < ms) {
            clock.advanceTo(start + t.toLong())
            if (shouldKeepFrame(clock.nowMs())) {
                kept++
                if (encodeMs != null) onFrameEncoded(encodeMs, clock.nowMs())
            }
            t += step
        }
        clock.advanceTo(start + ms)
        return kept
    }

    @Test fun targetIsTheLowerOfLaptopAndUser() {
        val g = FrameRateGovernor(clock)
        assertEquals(30, g.targetFps)
        g.setLaptopFps(24)
        assertEquals(24, g.targetFps)
        g.setUserFps(15)
        assertEquals(15, g.targetFps)
        g.setUserFps(30)
        assertEquals(24, g.targetFps) // never more than the laptop shows
        g.setUserFps(null)
        g.setLaptopFps(60)
        assertEquals(60, g.targetFps)
        assertEquals(60, g.effectiveFps)
        assertFalse(g.isThrottled)
    }

    @Test fun keepsFramesAtTheEffectiveRate() {
        val g = FrameRateGovernor(clock)
        assertEquals(300.0, g.run(10_000).toDouble(), 3.0) // 30 fps camera, target 30: every frame
        g.reset(clock.nowMs())
        g.setUserFps(15)
        assertEquals(150.0, g.run(10_000).toDouble(), 3.0)
        g.reset(clock.nowMs())
        g.setUserFps(24)
        assertEquals(240.0, g.run(10_000).toDouble(), 5.0)
        g.reset(clock.nowMs())
        g.setUserFps(null)
        g.setLaptopFps(60)
        assertEquals(300.0, g.run(10_000).toDouble(), 3.0) // can't keep more than the camera delivers
    }

    @Test fun slowEncodingStepsDownTheLadder() {
        val g = FrameRateGovernor(clock)
        g.run(3_000, encodeMs = 40.0) // 40 ms > 0.9 x 33.3 ms
        assertEquals(24, g.effectiveFps)
        assertTrue(g.isThrottled)
        g.run(3_000, encodeMs = 40.0) // 40 ms > 0.9 x 41.7 ms
        assertEquals(20, g.effectiveFps)
        g.run(3_000, encodeMs = 40.0) // 40 < 45: stays at 20
        assertEquals(20, g.effectiveFps)
        g.run(3_000, encodeMs = 80.0)
        assertEquals(15, g.effectiveFps)
        g.run(3_000, encodeMs = 200.0)
        assertEquals(10, g.effectiveFps)
        g.run(3_000, encodeMs = 500.0)
        assertEquals(10, g.effectiveFps) // never below 10
        assertEquals(500.0, g.averageEncodeMs!!, 0.001)
    }

    @Test fun headroomStepsBackUpAfterAFewSeconds() {
        val g = FrameRateGovernor(clock)
        g.run(3_000, encodeMs = 60.0)
        g.run(3_000, encodeMs = 60.0)
        val throttled = g.effectiveFps
        assertTrue(throttled < 30)
        // Fast encoding again: the rate climbs back, but only after headroom for a few seconds.
        val fastStart = clock.nowMs()
        var firstRiseAt: Long? = null
        var last = throttled
        repeat(60) {
            g.run(500, encodeMs = 5.0)
            if (g.effectiveFps > last && firstRiseAt == null) firstRiseAt = clock.nowMs()
            last = g.effectiveFps
        }
        assertEquals(30, g.effectiveFps)
        assertFalse(g.isThrottled)
        assertTrue(firstRiseAt!! - fastStart >= FrameRateGovernor.UPGRADE_AFTER_MS)
    }

    @Test fun middlingEncodeTimesDontOscillate() {
        val g = FrameRateGovernor(clock)
        g.run(3_000, encodeMs = 35.0)
        assertEquals(24, g.effectiveFps)
        // 35 ms: too slow for 30 (limit 30), but not fast enough to go back (needs < 20).
        g.run(30_000, encodeMs = 35.0)
        assertEquals(24, g.effectiveFps)
    }

    @Test fun capIsDroppedWhenTheTargetFallsBelowIt() {
        val g = FrameRateGovernor(clock)
        g.run(3_000, encodeMs = 40.0)
        assertEquals(24, g.effectiveFps)
        g.setUserFps(15)
        assertEquals(15, g.effectiveFps)
        assertFalse(g.isThrottled)
    }

    @Test fun averageEncodeMsForDiagnostics() {
        val g = FrameRateGovernor(clock)
        assertNull(g.averageEncodeMs)
        g.onFrameEncoded(10.0, clock.nowMs())
        g.onFrameEncoded(20.0, clock.nowMs())
        assertEquals(15.0, g.averageEncodeMs!!, 0.0)
        clock.advanceBy(5_000)
        assertNull(g.averageEncodeMs) // older than the 2 s window
        g.onFrameEncoded(Double.NaN, clock.nowMs())
        g.onFrameEncoded(-1.0, clock.nowMs())
        assertNull(g.averageEncodeMs)
    }
}
