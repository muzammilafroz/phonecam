package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.service.StartProblem
import io.github.muzammilafroz.phonecam.service.StreamStats
import io.github.muzammilafroz.phonecam.service.StreamUiState
import io.github.muzammilafroz.phonecam.ui.MainScreen.Line
import io.github.muzammilafroz.phonecam.ui.MainScreen.Primary
import io.github.muzammilafroz.phonecam.ui.MainScreen.Secondary
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class MainScreenTest {
    private val stats = StreamStats(ackedFps = 27.6, effectiveFps = 28, targetFps = 30, jpegQuality = 72, encodeMs = 11.0, ackLatencyMs = 40.0)

    private fun input(
        state: StreamUiState = StreamUiState.IDLE,
        paired: Boolean = true,
        lastStopReason: StopReason? = null,
        localProblem: StartProblem? = null,
        cameraGranted: Boolean = true,
        permanentlyDenied: Boolean = false,
        busy: Boolean = false,
    ) = MainScreen.Input(paired, "Study laptop", state, lastStopReason, localProblem, cameraGranted, permanentlyDenied, busy)

    private fun running(status: Status, userPaused: Boolean = false, stats: StreamStats? = null) =
        StreamUiState(running = true, status = status, laptopName = "Study laptop", userPaused = userPaused, stats = stats)

    @Test
    fun notPairedShowsTheStepsAndNoStart() {
        val m = MainScreen.model(input(paired = false))
        assertEquals(Line.Message(R.string.main_not_paired), m.status)
        assertTrue(m.showPairingSteps)
        assertFalse(m.showPrimary)
        assertFalse(m.primaryEnabled)
        assertFalse(m.showPause)
    }

    @Test
    fun pairAgainAfterTheLaptopForgotThePhone() {
        val ended = StreamUiState(status = Status.PAIR_AGAIN, stopReason = StopReason.PAIR_AGAIN)
        val m = MainScreen.model(input(ended, paired = false))
        assertEquals(Line.Message(R.string.status_pair_again), m.status)
        assertTrue(m.showPairingSteps)
        // Also from the stored reason after a restart.
        assertEquals(Line.Message(R.string.status_pair_again), MainScreen.model(input(paired = false, lastStopReason = StopReason.PAIR_AGAIN)).status)
        // A saved pairing that can never be read again: pair again, without blaming the laptop.
        val lost = StreamUiState(status = Status.PAIR_AGAIN, startProblem = StartProblem.PAIRING_LOST)
        val lostModel = MainScreen.model(input(lost, paired = false))
        assertEquals(Line.Message(R.string.main_pairing_lost), lostModel.status)
        assertTrue(lostModel.showPairingSteps)
        assertEquals(
            Line.Message(R.string.status_cert_changed),
            MainScreen.model(input(paired = false, lastStopReason = StopReason.CERTIFICATE_CHANGED)).status,
        )
    }

    @Test
    fun readyWithTheLaptopsName() {
        val m = MainScreen.model(input())
        assertEquals(Line.Message(R.string.main_ready_named, listOf("Study laptop")), m.status)
        assertEquals(Primary.START, m.primary)
        assertTrue(m.showPrimary && m.primaryEnabled)
        assertEquals(Secondary.NONE, m.secondary)
        assertFalse(m.showPairingSteps)
        assertEquals(
            Line.Message(R.string.main_ready),
            MainScreen.model(input().copy(laptopName = null)).status,
        )
    }

    @Test
    fun afterTheUsersOwnStopItIsJustReady() {
        val stopped = StreamUiState(status = Status.STOPPED, stopReason = StopReason.USER)
        assertEquals(Line.Message(R.string.main_ready_named, listOf("Study laptop")), MainScreen.model(input(stopped)).status)
    }

    @Test
    fun endingsThatOfferReconnect() {
        for ((reason, text) in listOf(
            StopReason.REPLACED to R.string.stopped_replaced,
            StopReason.BUSY_TIMEOUT to R.string.stopped_busy_timeout,
            StopReason.LAPTOP_NOT_FOUND to R.string.stopped_laptop_not_found,
        )) {
            val live = MainScreen.model(input(StreamUiState(status = Status.STOPPED, stopReason = reason)))
            assertEquals(reason.name, Line.Message(text), live.status)
            assertEquals(reason.name, Primary.RECONNECT, live.primary)
            // The same after the process restarted (only the stored reason is left).
            val stored = MainScreen.model(input(lastStopReason = reason))
            assertEquals(reason.name, Primary.RECONNECT, stored.primary)
        }
        val cameraFailed = MainScreen.model(input(lastStopReason = StopReason.CAMERA_FAILED))
        assertEquals(Line.Message(R.string.stopped_camera_failed), cameraFailed.status)
        assertEquals(Primary.START, cameraFailed.primary)
    }

    @Test
    fun streamingShowsTheLaptopFpsQualityAndPreview() {
        val m = MainScreen.model(input(running(Status.STREAMING, stats = stats)))
        assertEquals(Line.Session(Status.STREAMING, "Study laptop", 28, false, quality = 72), m.status)
        assertEquals(Primary.STOP, m.primary)
        assertTrue(m.showPause)
        assertFalse(m.pauseIsResume)
        assertTrue(m.showPreview)
        assertEquals(Secondary.NONE, m.secondary)
    }

    @Test
    fun noAckYetMeansNoFpsRatherThanZero() {
        val first = stats.copy(ackedFps = 0.0)
        val m = MainScreen.model(input(running(Status.STREAMING, stats = first)))
        assertEquals(Line.Session(Status.STREAMING, "Study laptop", null, false, quality = 72), m.status)
    }

    @Test
    fun connectingHasNoPauseNoPreviewAndNoNumbers() {
        val m = MainScreen.model(input(running(Status.CONNECTING, stats = stats)))
        assertEquals(Line.Session(Status.CONNECTING, "Study laptop", null, false), m.status)
        assertFalse(m.showPause)
        assertFalse(m.showPreview)
        assertEquals(Primary.STOP, m.primary)
    }

    @Test
    fun pausedOffersResumeEvenWhileReconnecting() {
        val paused = MainScreen.model(input(running(Status.USER_PAUSED, userPaused = true)))
        assertTrue(paused.showPause)
        assertTrue(paused.pauseIsResume)
        assertFalse(paused.showPreview)
        val reconnecting = MainScreen.model(input(running(Status.CONNECTING, userPaused = true)))
        assertTrue(reconnecting.showPause)
        assertTrue(reconnecting.pauseIsResume)
    }

    @Test
    fun reconnectWhereTheTableSaysSo() {
        for (status in listOf(Status.WAITING_FOR_LAPTOP, Status.LAPTOP_NOT_FOUND, Status.LAPTOP_QUIT, Status.BUSY, Status.REPLACED)) {
            assertEquals(status.name, Secondary.RECONNECT, MainScreen.model(input(running(status))).secondary)
        }
        for (status in listOf(Status.CAMERA_BLOCKED, Status.DND_BLOCKED)) {
            assertEquals(status.name, Secondary.START_AGAIN, MainScreen.model(input(running(status))).secondary)
        }
        assertEquals(Secondary.NONE, MainScreen.model(input(running(Status.CAMERA_IN_USE))).secondary)
    }

    @Test
    fun cameraPermissionProblems() {
        val denied = MainScreen.model(input(localProblem = StartProblem.NO_CAMERA_PERMISSION, cameraGranted = false))
        assertEquals(Line.Message(R.string.main_camera_needed), denied.status)
        assertEquals(Secondary.NONE, denied.secondary)

        val forGood = MainScreen.model(input(localProblem = StartProblem.NO_CAMERA_PERMISSION, cameraGranted = false, permanentlyDenied = true))
        assertEquals(Line.Message(R.string.main_camera_needed_settings), forGood.status)
        assertEquals(Secondary.CAMERA_SETTINGS, forGood.secondary)

        // Reported by the service, then allowed in Settings: the problem is gone.
        val fromService = StreamUiState(startProblem = StartProblem.NO_CAMERA_PERMISSION)
        val fixed = MainScreen.model(input(fromService, cameraGranted = true))
        assertEquals(Line.Message(R.string.main_ready_named, listOf("Study laptop")), fixed.status)
    }

    @Test
    fun aCertificateChangeShowsHowToPairAgain() {
        // The pairing is kept (Start scans once more for the pinned laptop), but the steps show.
        val ended = StreamUiState(status = Status.CERT_CHANGED, stopReason = StopReason.CERTIFICATE_CHANGED)
        for (m in listOf(MainScreen.model(input(ended)), MainScreen.model(input(lastStopReason = StopReason.CERTIFICATE_CHANGED)))) {
            assertEquals(Line.Message(R.string.status_cert_changed), m.status)
            assertTrue(m.showPairingSteps)
            assertTrue(m.showPrimary)
        }
        assertFalse(MainScreen.model(input(lastStopReason = StopReason.LAPTOP_NOT_FOUND)).showPairingSteps)
    }

    @Test
    fun aKeystoreHiccupKeepsThePairingAndAsksToTryAgain() {
        val fromService = StreamUiState(startProblem = StartProblem.PAIRING_UNREADABLE_NOW)
        val m = MainScreen.model(input(fromService))
        assertEquals(Line.Message(R.string.main_pairing_unreadable_now), m.status)
        assertEquals(Primary.START, m.primary)
        assertTrue(m.showPrimary && m.primaryEnabled)
        assertFalse(m.showPairingSteps)
    }

    @Test
    fun androidRefusedTheStart() {
        val m = MainScreen.model(input(localProblem = StartProblem.FOREGROUND_NOT_ALLOWED))
        assertEquals(Line.Message(R.string.main_start_not_allowed), m.status)
        assertEquals(Primary.START, m.primary)
    }

    @Test
    fun startWaitsForPairing() {
        val m = MainScreen.model(input(busy = true))
        assertTrue(m.showPrimary)
        assertFalse(m.primaryEnabled)
    }

    @Test
    fun cameraToggleSupportIsPassedOn() {
        val state = running(Status.CAMERA_BLOCKED).copy(cameraToggleSupported = true)
        assertEquals(Line.Session(Status.CAMERA_BLOCKED, "Study laptop", null, true), MainScreen.model(input(state)).status)
    }
}
