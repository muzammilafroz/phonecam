package io.github.muzammilafroz.phonecam.core

import org.junit.Assert.assertEquals
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class TimingTest {
    @Test fun manualSchedulerRunsTasksInDueOrder() {
        val s = ManualScheduler(startMs = 0)
        val ran = mutableListOf<String>()
        s.schedule(300) { ran += "c" }
        s.schedule(100) { ran += "a" }
        s.schedule(100) { ran += "b" } // same due time: submission order
        s.execute { ran += "now" }
        assertEquals(0, s.nowMs())
        s.runPending()
        assertEquals(listOf("now"), ran)
        s.advanceBy(150)
        assertEquals(listOf("now", "a", "b"), ran)
        assertEquals(150, s.nowMs())
        s.advanceBy(1000)
        assertEquals(listOf("now", "a", "b", "c"), ran)
        assertEquals(1150, s.nowMs())
    }

    @Test fun manualSchedulerCancelAndNestedScheduling() {
        val s = ManualScheduler(startMs = 0)
        val ran = mutableListOf<Long>()
        val c = s.schedule(50) { ran += -1 }
        c.cancel()
        s.schedule(100) {
            ran += s.nowMs()
            s.schedule(100) { ran += s.nowMs() }
        }
        s.advanceBy(1000)
        assertEquals(listOf(100L, 200L), ran)
        assertEquals(0, s.pendingCount())
    }

    @Test fun executorSchedulerRunsAndCancels() {
        val exec = Executors.newSingleThreadScheduledExecutor()
        try {
            val s = ExecutorScheduler(exec)
            val latch = CountDownLatch(1)
            var cancelledRan = false
            s.schedule(10_000) { cancelledRan = true }.cancel()
            s.schedule(1) { latch.countDown() }
            assert(latch.await(5, TimeUnit.SECONDS))
            assertEquals(false, cancelledRan)
        } finally {
            exec.shutdownNow()
        }
        // After shutdown, scheduling is a harmless no-op.
        ExecutorScheduler(exec).schedule(1) { }.cancel()
    }

    @Test fun monotonicClockDoesNotGoBackwards() {
        val a = Clock.MONOTONIC.nowMs()
        val b = Clock.MONOTONIC.nowMs()
        assert(b >= a)
    }
}
