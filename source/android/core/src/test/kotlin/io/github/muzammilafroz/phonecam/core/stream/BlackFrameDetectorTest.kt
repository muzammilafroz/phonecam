package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BlackFrameDetectorTest {
    private val clock = ManualScheduler(startMs = 0)

    private fun BlackFrameDetector.frames(ms: Long, mean: Int, peak: Int = mean): List<BlackFrameDetector.Change> {
        val out = ArrayList<BlackFrameDetector.Change>()
        val end = clock.nowMs() + ms
        while (clock.nowMs() < end) {
            onFrame(mean, peak, clock.nowMs())?.let { out += it }
            clock.advanceBy(33)
        }
        return out
    }

    @Test fun reportsBlackAfterTwoSecondsAndNormalOnTheFirstGoodFrame() {
        val d = BlackFrameDetector(enabled = true, clock = clock)
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(1_900, mean = 0))
        assertFalse(d.isBlack)
        assertEquals(listOf(BlackFrameDetector.Change.BLACK), d.frames(500, mean = 0))
        assertTrue(d.isBlack)
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(5_000, mean = 1)) // reported once
        assertEquals(BlackFrameDetector.Change.NORMAL, d.onFrame(120, 250, clock.nowMs()))
        assertFalse(d.isBlack)
        assertNull(d.onFrame(120, 250, clock.nowMs()))
    }

    @Test fun limitedRangeBlackCountsToo() {
        val d = BlackFrameDetector(enabled = true, clock = clock)
        assertEquals(listOf(BlackFrameDetector.Change.BLACK), d.frames(2_500, mean = 16, peak = 16))
    }

    @Test fun aDarkRoomWithSomeLightIsNotTheToggle() {
        val d = BlackFrameDetector(enabled = true, clock = clock)
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(10_000, mean = 8, peak = 90))
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(10_000, mean = 40, peak = 40))
    }

    @Test fun aBrightFrameRestartsTheTimer() {
        val d = BlackFrameDetector(enabled = true, clock = clock)
        d.frames(1_500, mean = 0)
        d.onFrame(100, 200, clock.nowMs())
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(1_500, mean = 0))
        assertEquals(listOf(BlackFrameDetector.Change.BLACK), d.frames(1_000, mean = 0))
    }

    @Test fun disabledNeverReportsBlack() {
        val d = BlackFrameDetector(enabled = false, clock = clock)
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(10_000, mean = 0))
    }

    @Test fun disablingWhileBlackReportsNormalAndResetForgets() {
        val d = BlackFrameDetector(enabled = true, clock = clock)
        d.frames(2_500, mean = 0)
        assertTrue(d.isBlack)
        d.enabled = false
        assertEquals(BlackFrameDetector.Change.NORMAL, d.onFrame(0, 0, clock.nowMs()))
        d.enabled = true
        d.frames(2_500, mean = 0)
        d.reset()
        assertFalse(d.isBlack)
        assertEquals(emptyList<BlackFrameDetector.Change>(), d.frames(1_000, mean = 0))
    }
}
