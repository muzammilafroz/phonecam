package io.github.muzammilafroz.phonecam.service

import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class StatusTextTest {
    @Test
    fun everyStatusHasItsOwnMessage() {
        val ids = Status.entries.map { StatusText.messageRes(it, cameraToggleSupported = false) }
        assertEquals("one message per status", ids.size, ids.toSet().size)
    }

    @Test
    fun cameraBlockedMentionsTheQuickSettingsSwitchWhereThereIsOne() {
        assertEquals(R.string.status_camera_blocked, StatusText.messageRes(Status.CAMERA_BLOCKED, false))
        assertEquals(R.string.status_camera_blocked_toggle, StatusText.messageRes(Status.CAMERA_BLOCKED, true))
        assertNotEquals(R.string.status_camera_blocked, R.string.status_camera_blocked_toggle)
    }

    @Test
    fun reconnectWhereTheBriefSaysSo() {
        val reconnect = Status.entries.filter { StatusText.offersReconnect(it) }.toSet()
        assertEquals(setOf(Status.WAITING_FOR_LAPTOP, Status.LAPTOP_NOT_FOUND, Status.LAPTOP_QUIT, Status.BUSY, Status.REPLACED), reconnect)
        assertFalse(StatusText.offersReconnect(null))
    }

    @Test
    fun alertForEveryEndExceptTheUsersOwnStop() {
        assertNull(StatusText.alertTitleRes(StopReason.USER))
        assertNull(StatusText.alertTextRes(StopReason.USER))
        for (reason in StopReason.entries.filter { it != StopReason.USER }) {
            assertNotNull(reason.name, StatusText.alertTitleRes(reason))
            assertNotNull(reason.name, StatusText.alertTextRes(reason))
        }
        assertEquals(R.string.alert_laptop_not_found_title, StatusText.alertTitleRes(StopReason.LAPTOP_NOT_FOUND))
        assertEquals(R.string.alert_pair_again_title, StatusText.alertTitleRes(StopReason.PAIR_AGAIN))
        assertEquals(R.string.alert_replaced_title, StatusText.alertTitleRes(StopReason.REPLACED))
        assertTrue(StatusText.alertTextRes(StopReason.REPLACED) == R.string.alert_replaced_text)
    }

    @Test
    fun theMainScreenUsesTheBriefsStatusLineWording() {
        assertEquals(R.string.main_laptop_not_reachable, StatusText.screenMessageRes(Status.WAITING_FOR_LAPTOP, false))
        assertEquals(R.string.main_connected, StatusText.screenMessageRes(Status.STREAMING, false))
        // Everything else reads the same as the notification.
        for (status in Status.entries.filter { it != Status.WAITING_FOR_LAPTOP && it != Status.STREAMING }) {
            for (toggle in listOf(false, true)) {
                assertEquals(status.name, StatusText.messageRes(status, toggle), StatusText.screenMessageRes(status, toggle))
            }
        }
        // The notification keeps its own wording (brief 5.2).
        assertEquals(R.string.status_waiting_for_laptop, StatusText.messageRes(Status.WAITING_FOR_LAPTOP, false))
    }
}
