package io.github.muzammilafroz.phonecam.core.stream

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.random.Random

class FlowControlTest {
    @Test fun sendsUntilTheWindowIsFull() {
        val f = FlowControl<String>(2)
        assertTrue(f.hasRoom)
        assertEquals("a", f.offer("a", 0))
        assertEquals("b", f.offer("b", 10))
        assertEquals(2, f.inFlight)
        assertFalse(f.hasRoom)
        assertNull(f.offer("c", 20)) // kept as pending
        assertTrue(f.hasPending)
        assertEquals(2, f.inFlight)
    }

    @Test fun newestPendingFrameWins() {
        val f = FlowControl<String>(1)
        f.offer("a", 0)
        assertNull(f.offer("b", 10))
        assertNull(f.offer("c", 20))
        assertNull(f.offer("d", 30))
        assertEquals(2, f.droppedPending) // b and c were replaced
        val ack = f.onAck(40)
        assertEquals(40L, ack.rttMs)
        assertEquals("d", ack.sendNow) // the newest one goes out at once
        assertEquals(1, f.inFlight)
        assertFalse(f.hasPending)
        val ack2 = f.onAck(100)
        assertEquals(60L, ack2.rttMs) // d was sent at 40
        assertNull(ack2.sendNow)
        assertEquals(0, f.inFlight)
    }

    @Test fun rttComesFromTheSendTimeFifo() {
        val f = FlowControl<Int>(3)
        f.offer(1, 0)
        f.offer(2, 5)
        f.offer(3, 50)
        assertEquals(100L, f.onAck(100).rttMs)
        assertEquals(105L, f.onAck(110).rttMs)
        assertEquals(70L, f.onAck(120).rttMs)
    }

    @Test fun staleAcksChangeNothing() {
        val f = FlowControl<Int>(2)
        val r = f.onAck(10)
        assertNull(r.rttMs)
        assertNull(r.sendNow)
        assertEquals(0, f.inFlight)
    }

    @Test fun pendingFrameThatWentStaleIsDropped() {
        val f = FlowControl<String>(1, maxPendingAgeMs = 500)
        f.offer("a", 0)
        f.offer("b", 100)
        val r = f.onAck(2_000)
        assertNull(r.sendNow)
        assertEquals(1, f.droppedPending)
        assertEquals(0, f.inFlight)
    }

    @Test fun unsendTakesBackAFrame() {
        val f = FlowControl<String>(1)
        f.offer("a", 0)
        f.unsend()
        assertEquals(0, f.inFlight)
        assertTrue(f.hasRoom)
        f.unsend() // harmless
        assertEquals(0, f.inFlight)
    }

    @Test fun resetForANewConnection() {
        val f = FlowControl<String>(2)
        f.offer("a", 0)
        f.offer("b", 0)
        f.offer("c", 0)
        f.reset(4)
        assertEquals(0, f.inFlight)
        assertEquals(4, f.maxInFlight)
        assertFalse(f.hasPending)
        assertNull(f.onAck(5).rttMs)
    }

    /** Random offers and acks: the window is never exceeded and the newest frame is never lost. */
    @Test fun neverMoreThanMaxInFlight() {
        val rnd = Random(42)
        for (max in 1..4) {
            val f = FlowControl<Int>(max)
            var t = 0L
            var newestOffered = -1
            val wire = ArrayList<Int>()
            var outstanding = 0
            repeat(5_000) { i ->
                t += rnd.nextLong(0, 20)
                if (rnd.nextBoolean()) {
                    newestOffered = i
                    f.offer(i, t)?.let { wire += it; outstanding++ }
                } else if (outstanding > 0) {
                    outstanding--
                    f.onAck(t).sendNow?.let { wire += it; outstanding++ }
                }
                assertTrue(f.inFlight <= max)
                assertEquals(outstanding, f.inFlight)
            }
            // Frames go out in increasing order (never an older frame after a newer one).
            assertEquals(wire, wire.sorted())
            while (outstanding > 0) {
                outstanding--
                f.onAck(t).sendNow?.let { wire += it; outstanding++ }
            }
            assertTrue(wire.last() == newestOffered || !f.hasPending)
        }
    }
}
