package io.github.muzammilafroz.phonecam.camera

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class FrameRatesTest {
    private val typical = listOf(15..15, 7..30, 15..30, 24..24, 30..30)

    @Test
    fun thirtyPicksTheWidestRangeThatStaysAboveHalf() {
        assertEquals(15..30, FrameRates.choose(typical, 30))
    }

    @Test
    fun twentyFourPrefersAnExactCap() {
        assertEquals(24..24, FrameRates.choose(typical, 24))
    }

    @Test
    fun fifteenUsesTheSmallestUpperBound() {
        assertEquals(15..15, FrameRates.choose(typical, 15))
        assertEquals(10..15, FrameRates.choose(listOf(5..15, 10..15, 15..30), 15))
    }

    @Test
    fun noRangeReachesTheTargetUsesTheFastest() {
        assertEquals(15..30, FrameRates.choose(listOf(15..30, 30..30, 10..24), 60))
    }

    @Test
    fun onlyLowRangesFallBackToTheHighestLowerBound() {
        assertEquals(8..30, FrameRates.choose(listOf(5..30, 8..30), 60))
        assertEquals(7..30, FrameRates.choose(listOf(5..30, 7..30), 30))
    }

    @Test
    fun nothingUsableMeansBindWithoutARange() {
        assertNull(FrameRates.choose(emptyList(), 30))
        assertNull(FrameRates.choose(listOf(0..0), 30))
        assertNull(FrameRates.choose(typical, 0))
    }

    @Test
    fun raisingTheFrameRateWhileStreamingReopensTheCamera() {
        // Bound for 15 fps (15..15), then the user picks 30 or "Same as the laptop" (30).
        assertTrue(FrameRates.needsRebind(typical, 15..15, 30))
        assertTrue(FrameRates.needsRebind(typical, 24..24, 30))
        assertTrue(FrameRates.needsRebind(typical, 15..15, 24))
    }

    @Test
    fun loweringTheFrameRateOnlyDropsFrames() {
        assertFalse(FrameRates.needsRebind(typical, 15..30, 15))
        assertFalse(FrameRates.needsRebind(typical, 24..24, 24))
        assertFalse(FrameRates.needsRebind(typical, 15..30, 30))
    }

    @Test
    fun noRebindWhenNothingFasterExistsOrNoRangeWasChosen() {
        // The camera can't go above 24: reopening would only interrupt the video.
        assertFalse(FrameRates.needsRebind(listOf(15..15, 24..24), 24..24, 30))
        assertFalse(FrameRates.needsRebind(typical, null, 30))
        assertFalse(FrameRates.needsRebind(emptyList(), 15..15, 30))
    }
}
