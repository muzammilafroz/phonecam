package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import org.junit.Assert.assertEquals
import org.junit.Test

class AdaptiveQualityTest {
    private val clock = ManualScheduler(startMs = 0)

    /** Feeds [n] acks of [rtt] ms spread over the next [spanMs], then returns the quality. */
    private fun AdaptiveQuality.feed(rtt: Long, n: Int = 10, spanMs: Long = 2_000): Double {
        repeat(n) {
            clock.advanceBy(spanMs / n)
            onAck(rtt, clock.nowMs())
        }
        return quality
    }

    @Test fun presets() {
        assertEquals(0.60, QualityPreset.SAVER.quality, 0.0)
        assertEquals(0.75, QualityPreset.BALANCED.quality, 0.0)
        assertEquals(0.88, QualityPreset.BEST.quality, 0.0)
        assertEquals(QualityPreset.BALANCED, QualityPreset.DEFAULT)
        val q = AdaptiveQuality(clock = clock)
        assertEquals(0.75, q.quality, 0.0)
        assertEquals(75, q.jpegQuality)
    }

    @Test fun slowAcksLowerTheQualityOneStepEvery2s() {
        val q = AdaptiveQuality(QualityPreset.BALANCED, clock)
        assertEquals(0.70, q.feed(300), 1e-9)
        assertEquals(0.65, q.feed(300), 1e-9)
        assertEquals(0.60, q.feed(300), 1e-9)
        repeat(10) { q.feed(400) }
        assertEquals(0.45, q.quality, 1e-9) // never below the minimum
        assertEquals(45, q.jpegQuality)
    }

    @Test fun fastAcksRaiseItBackButNeverAboveThePreset() {
        val q = AdaptiveQuality(QualityPreset.SAVER, clock)
        repeat(4) { q.feed(500) }
        assertEquals(0.45, q.quality, 1e-9)
        assertEquals(0.50, q.feed(50), 1e-9)
        assertEquals(0.55, q.feed(50), 1e-9)
        assertEquals(0.60, q.feed(50), 1e-9)
        assertEquals(0.60, q.feed(50), 1e-9)
    }

    @Test fun inBetweenAcksKeepTheQuality() {
        val q = AdaptiveQuality(QualityPreset.BALANCED, clock)
        q.feed(300)
        assertEquals(0.70, q.feed(200), 1e-9)
        assertEquals(0.70, q.feed(120), 1e-9)
        assertEquals(0.70, q.feed(250), 1e-9)
    }

    @Test fun needsThreeSamplesAndTwoSeconds() {
        val q = AdaptiveQuality(QualityPreset.BALANCED, clock)
        clock.advanceBy(5_000)
        q.onAck(900, clock.nowMs())
        q.onAck(900, clock.nowMs())
        assertEquals(0.75, q.quality, 0.0) // only two samples
        q.onAck(900, clock.nowMs())
        assertEquals(0.70, q.quality, 1e-9)
        q.onAck(900, clock.nowMs())
        q.onAck(900, clock.nowMs())
        assertEquals(0.70, q.quality, 1e-9) // less than 2 s since the last step
        clock.advanceBy(1_000)
        q.onAck(900, clock.nowMs())
        assertEquals(0.70, q.quality, 1e-9)
        clock.advanceBy(1_000)
        q.onAck(900, clock.nowMs()) // 3 samples within the last 2 s now
        assertEquals(0.65, q.quality, 1e-9)
    }

    @Test fun oldSamplesDontCount() {
        val q = AdaptiveQuality(QualityPreset.BALANCED, clock)
        clock.advanceBy(2_000)
        repeat(5) { q.onAck(900, clock.nowMs()) }
        assertEquals(0.70, q.quality, 1e-9)
        clock.advanceBy(10_000)
        q.onAck(10, clock.nowMs()) // the slow samples are long gone: only 1 sample
        assertEquals(0.70, q.quality, 1e-9)
    }

    @Test fun changingThePresetClampsAtOnce() {
        val q = AdaptiveQuality(QualityPreset.BEST, clock)
        assertEquals(0.88, q.quality, 0.0)
        q.preset = QualityPreset.SAVER
        assertEquals(0.60, q.quality, 0.0)
        q.preset = QualityPreset.BEST
        assertEquals(0.60, q.quality, 0.0) // raising the preset doesn't jump; fast acks climb
        assertEquals(0.65, q.feed(50), 1e-9)
    }

    @Test fun roundsToTwoDecimals() {
        val q = AdaptiveQuality(QualityPreset.BEST, clock) // 0.88 - 0.05 = 0.83 exactly, not 0.8300000001
        assertEquals(0.83, q.feed(300), 0.0)
        assertEquals(0.78, q.feed(300), 0.0)
        assertEquals(0.83, q.feed(10), 0.0)
        assertEquals(0.88, q.feed(10), 0.0)
    }

    @Test fun tooBigFrameDropsToMinimumAndResetKeepsQuality() {
        val q = AdaptiveQuality(QualityPreset.BALANCED, clock)
        q.onFrameTooBig()
        assertEquals(0.45, q.quality, 0.0)
        q.resetWindow(clock.nowMs())
        assertEquals(0.45, q.quality, 0.0)
    }
}
