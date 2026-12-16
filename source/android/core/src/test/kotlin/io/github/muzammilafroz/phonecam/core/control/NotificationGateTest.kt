package io.github.muzammilafroz.phonecam.core.control

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class NotificationGateTest {
    private val clock = ManualScheduler(startMs = 0)
    private val gate = NotificationGate(clock, minRefreshMs = 3_000)

    @Test fun statusChangesPostAtOnce() {
        assertTrue(gate.shouldPost(Status.CONNECTING, false, "Connecting…"))
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 30 fps"))
        assertTrue(gate.shouldPost(Status.CAMERA_IN_USE, false, "Paused: camera in use by another app"))
        assertFalse(gate.shouldPost(Status.CAMERA_IN_USE, false, "Paused: camera in use by another app"))
    }

    @Test fun refreshesAreRateLimited() {
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 30 fps"))
        clock.advanceBy(1_000)
        assertFalse(gate.shouldPost(Status.STREAMING, false, "Sending · 28 fps"))
        clock.advanceBy(2_000)
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 28 fps"))
        clock.advanceBy(10_000)
        assertFalse(gate.shouldPost(Status.STREAMING, false, "Sending · 28 fps")) // same text: nothing to do
    }

    @Test fun afterASwipeOnlyMeaningfulChangesPost() {
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 30 fps"))
        gate.onDismissed()
        assertTrue(gate.dismissed)
        clock.advanceBy(60_000)
        assertFalse("fps refreshes stop after a swipe", gate.shouldPost(Status.STREAMING, false, "Sending · 24 fps"))
        assertTrue("a pause is meaningful", gate.shouldPost(Status.CAMERA_IN_USE, false, "Paused"))
        assertFalse(gate.dismissed)
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 30 fps"))
        clock.advanceBy(5_000)
        assertTrue(gate.shouldPost(Status.STREAMING, false, "Sending · 29 fps")) // refreshes resume once re-posted
    }

    @Test fun pausingWhileConnectingIsMeaningfulEvenAfterASwipe() {
        // The status stays CONNECTING, but the action must switch from Pause to Resume.
        val connecting = StatusModel(Status.CONNECTING, "laptop", userPaused = false)
        assertTrue(gate.shouldPost(connecting, "Connecting…"))
        gate.onDismissed()
        clock.advanceBy(500) // well inside the refresh limit
        assertTrue("paused: post at once", gate.shouldPost(connecting.copy(userPaused = true), "Connecting…"))
        assertFalse(gate.dismissed)
        assertFalse(gate.shouldPost(connecting.copy(userPaused = true), "Connecting…"))
        gate.onDismissed()
        assertTrue("resumed: post at once", gate.shouldPost(connecting, "Connecting…"))
        // Other model fields alone (e.g. the last close code) are not a reason to re-post.
        gate.onDismissed()
        assertFalse(gate.shouldPost(connecting.copy(lastCloseCode = 1006), "Connecting…"))
    }
}
