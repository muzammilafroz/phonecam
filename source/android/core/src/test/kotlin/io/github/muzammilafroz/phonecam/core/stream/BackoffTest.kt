package io.github.muzammilafroz.phonecam.core.stream

import org.junit.Assert.assertEquals
import org.junit.Test

class BackoffTest {
    private fun Backoff.take(n: Int) = List(n) { next() }

    @Test fun reconnectSequence() {
        val b = Backoff.reconnect()
        assertEquals(listOf(1_000L, 2_000L, 4_000L, 8_000L, 10_000L, 10_000L, 10_000L), b.take(7))
        assertEquals(7, b.attempts)
        b.reset()
        assertEquals(0, b.attempts)
        assertEquals(1_000L, b.peek())
        assertEquals(listOf(1_000L, 2_000L), b.take(2))
    }

    @Test fun laptopQuitEvery10Seconds() {
        assertEquals(List(5) { 10_000L }, Backoff.laptopQuit().take(5))
        assertEquals(10_000L, Backoff.LAPTOP_QUIT_RETRY_MS)
    }

    @Test fun discoverySequence() {
        val b = Backoff.discovery()
        assertEquals(listOf(30_000L, 60_000L, 120_000L, 300_000L, 300_000L, 300_000L), b.take(6))
        b.reset()
        assertEquals(30_000L, b.next())
    }

    @Test(expected = IllegalArgumentException::class)
    fun needsAtLeastOneDelay() {
        Backoff(emptyList())
    }
}
