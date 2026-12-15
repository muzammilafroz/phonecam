package io.github.muzammilafroz.phonecam.core.control

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import io.github.muzammilafroz.phonecam.core.ip
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StreamControllerTest {
    private val host = ip("192.168.43.5")
    private val sched = ManualScheduler(startMs = 0)
    private val effects = ArrayList<Effect>()
    private var allowed: (Ipv4) -> Boolean = { true }
    private val minute = 60_000L

    private fun controller(config: StreamController.Config = StreamController.Config(host, 8443, "laptop", cameraLabel = "Back camera")) =
        StreamController(config, sched, sched, { allowed(it) }, { effects += it })

    private fun take(): List<Effect> = effects.toList().also { effects.clear() }
    private inline fun <reified T : Effect> List<Effect>.ofType(): List<T> = filterIsInstance<T>()
    private fun List<Effect>.connects() = ofType<Effect.Connect>()
    private fun List<Effect>.statuses() = ofType<Effect.ShowStatus>().map { it.model.status }
    private fun List<Effect>.states() = ofType<Effect.SendState>().map { it.live }

    private val welcome = ServerMessage.Welcome("test-laptop", "Phone (app)", VideoFormat.DEFAULT)

    private fun closeInfo(code: Int? = null, failure: CloseFailure? = null, welcomed: Boolean = true, revoked: Boolean = false,
                          replaced: Boolean = false, bye: Boolean = false, error: String? = null) =
        CloseInfo(generation = 99, code = code, failure = failure, wasWelcomed = welcomed, sawRevoked = revoked,
            sawReplaced = replaced, sawBye = bye, sawErrorCode = error)

    /** Starts, welcomes and opens the camera: the Streaming state. Returns the connection id. */
    private fun StreamController.streaming(): Long {
        start()
        val id = take().connects().last().connectionId
        onWelcome(id, welcome)
        onCameraCondition(CameraCondition.OPEN)
        take()
        assertEquals(Status.STREAMING, status.status)
        return id
    }

    private fun StreamController.currentId(): Long = take().connects().last().connectionId

    // ------------------------------------------------------------------ start / streaming

    @Test fun startBindsTheCameraAndConnects() {
        val c = controller()
        c.start()
        val e = take()
        assertEquals(listOf(Effect.Connect(1, host, 8443)), e.connects())
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), e.ofType<Effect.BindCamera>())
        assertEquals(listOf(Status.CONNECTING), e.statuses())
        assertTrue(c.isRunning)
        assertEquals("laptop", c.status.laptopName)
    }

    @Test fun welcomeThenCameraOpenIsStreamingAndLive() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onWelcome(id, welcome)
        var e = take()
        assertEquals(listOf(Effect.SendState(false, "Back camera")), e.ofType<Effect.SendState>()) // camera not open yet
        assertEquals(listOf(Status.CAMERA_STARTING), e.statuses())
        assertEquals("test-laptop", c.status.laptopName)
        c.onCameraCondition(CameraCondition.OPEN)
        e = take()
        assertEquals(listOf(Effect.SendState(true, "Back camera")), e.ofType<Effect.SendState>())
        assertEquals(listOf(Status.STREAMING), e.statuses())
        c.onCameraCondition(CameraCondition.OPEN)
        assertEquals(emptyList<Effect>(), take()) // nothing changes, nothing is emitted
    }

    @Test fun cameraOpenBeforeWelcomeSendsLiveOnWelcome() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onCameraCondition(CameraCondition.OPEN)
        take()
        c.onWelcome(id, welcome)
        val e = take()
        assertEquals(listOf(true), e.states())
        assertEquals(listOf(Status.STREAMING), e.statuses())
    }

    @Test fun aDifferentFormatInWelcomeRebindsTheCamera() {
        val c = controller()
        c.start()
        val id = c.currentId()
        val fmt = VideoFormat(1920, 1080, 24, 2)
        c.onWelcome(id, welcome.copy(format = fmt))
        assertEquals(listOf(Effect.BindCamera(fmt)), take().ofType<Effect.BindCamera>())
        // Only max_in_flight differs: no rebind.
        val c2 = controller()
        effects.clear()
        c2.start()
        val id2 = c2.currentId()
        c2.onWelcome(id2, welcome.copy(format = VideoFormat.DEFAULT.copy(maxInFlight = 5)))
        assertEquals(emptyList<Effect.BindCamera>(), take().ofType<Effect.BindCamera>())
    }

    @Test fun cameraSwitchSendsTheNewLabel() {
        val c = controller()
        c.streaming()
        c.onCameraSwitched("Front camera")
        assertEquals(listOf(Effect.SendState(true, "Front camera")), take().ofType<Effect.SendState>())
    }

    // ------------------------------------------------------------------ user pause / stop

    @Test fun userPauseReleasesTheCameraButKeepsTheConnection() {
        val c = controller()
        c.streaming()
        c.pause()
        var e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.USER_PAUSED), e.statuses())
        assertFalse(e.any { it is Effect.Disconnect || it is Effect.StopService })
        assertTrue(c.status.userPaused)
        // Camera conditions from the released camera are ignored.
        c.onCameraCondition(CameraCondition.IN_USE_BY_OTHER_APP)
        assertEquals(emptyList<Effect>(), take())
        c.resume()
        e = take()
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), e.ofType<Effect.BindCamera>())
        assertEquals(listOf(Status.CAMERA_STARTING), e.statuses())
        c.onCameraCondition(CameraCondition.OPEN)
        assertEquals(listOf(true), take().states())
    }

    @Test fun pauseWhileConnectingSendsPausedOnWelcome() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.pause()
        assertTrue(Effect.UnbindCamera in take())
        c.onWelcome(id, welcome)
        val e = take()
        assertEquals(listOf(false), e.states())
        assertEquals(emptyList<Effect.BindCamera>(), e.ofType<Effect.BindCamera>())
        assertEquals(listOf(Status.USER_PAUSED), e.statuses())
    }

    @Test fun userStopReleasesEverythingAndStops() {
        val c = controller()
        c.streaming()
        c.stop()
        val e = take()
        assertEquals(
            listOf(Effect.SendState(false, "Back camera"), Effect.Disconnect, Effect.UnbindCamera),
            e.filter { it is Effect.SendState || it is Effect.Disconnect || it is Effect.UnbindCamera },
        )
        assertEquals(Effect.StopService(StopReason.USER), e.last())
        assertEquals(listOf(Status.STOPPED), e.statuses())
        assertFalse(c.isRunning)
        // Nothing happens any more: no timers, no inputs.
        c.start()
        c.onCameraCondition(CameraCondition.OPEN)
        c.reconnect()
        sched.advanceBy(60 * minute)
        assertEquals(emptyList<Effect>(), take())
    }

    @Test fun stopBeforeStart() {
        val c = controller()
        c.stop()
        val e = take()
        assertEquals(Effect.StopService(StopReason.USER), e.last())
        assertFalse(e.any { it is Effect.UnbindCamera })
    }

    // ------------------------------------------------------------------ camera conditions

    @Test fun cameraTakenByAnotherAppPausesAndResumesByItself() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.IN_USE_BY_OTHER_APP)
        var e = take()
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.CAMERA_IN_USE), e.statuses())
        assertFalse("the camera stays bound so CameraX can reopen it", Effect.UnbindCamera in e)
        c.onCameraCondition(CameraCondition.OPEN)
        e = take()
        assertEquals(listOf(true), e.states())
        assertEquals(listOf(Status.STREAMING), e.statuses())
    }

    @Test fun recoverableErrorAndQuickSettingsToggle() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.RECOVERABLE_ERROR)
        var e = take()
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.CAMERA_RETRYING), e.statuses())
        c.onCameraCondition(CameraCondition.OPEN)
        take()
        c.onCameraCondition(CameraCondition.QS_TOGGLE_BLACK)
        e = take()
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.CAMERA_TOGGLE_OFF), e.statuses())
        assertFalse(Effect.UnbindCamera in e)
        // A CameraX OPEN doesn't mean the picture is back: only the detector can say that.
        c.onCameraCondition(CameraCondition.OPEN)
        assertEquals(emptyList<Effect>(), take())
        c.onCameraCondition(CameraCondition.FRAMES_NORMAL)
        e = take()
        assertEquals(listOf(true), e.states())
        assertEquals(listOf(Status.STREAMING), e.statuses())
    }

    @Test fun blackFramesSurviveAnotherAppTakingAndReleasingTheCamera() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.QS_TOGGLE_BLACK)
        assertEquals(listOf(false), take().states())
        c.onCameraCondition(CameraCondition.IN_USE_BY_OTHER_APP)
        assertEquals(listOf(Status.CAMERA_IN_USE), take().statuses())
        c.onCameraCondition(CameraCondition.OPEN) // the other app let go; the toggle is still off
        var e = take()
        assertEquals("never 'live' while the frames are black", emptyList<Boolean>(), e.states())
        assertEquals(listOf(Status.CAMERA_TOGGLE_OFF), e.statuses())
        assertEquals(Status.CAMERA_TOGGLE_OFF, c.status.status)
        c.onCameraCondition(CameraCondition.FRAMES_NORMAL)
        e = take()
        assertEquals(listOf(true), e.states())
        assertEquals(listOf(Status.STREAMING), e.statuses())
    }

    @Test fun aRebindForgetsTheBlackState() {
        // The app resets its BlackFrameDetector on every BindCamera; the controller does the same.
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.QS_TOGGLE_BLACK)
        take()
        c.pause()
        c.resume()
        assertEquals(1, take().ofType<Effect.BindCamera>().size)
        c.onCameraCondition(CameraCondition.OPEN)
        val e = take()
        assertEquals(listOf(true), e.states())
        assertEquals(listOf(Status.STREAMING), e.statuses())
    }

    @Test fun disabledCameraNeedsTheUserToTapStart() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.DISABLED)
        var e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.CAMERA_BLOCKED), e.statuses())
        sched.advanceBy(10 * minute)
        assertEquals(emptyList<Effect.BindCamera>(), take().ofType<Effect.BindCamera>())
        c.start() // the user opened PhoneCam and tapped Start
        e = take()
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), e.ofType<Effect.BindCamera>())
        assertEquals(emptyList<Effect.Connect>(), e.connects()) // still connected
    }

    @Test fun doNotDisturbBlocksUntilResume() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.DO_NOT_DISTURB)
        val e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertEquals(listOf(Status.DND_BLOCKED), e.statuses())
        c.resume()
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), take().ofType<Effect.BindCamera>())
    }

    @Test fun fatalCameraErrorStopsTheStream() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.FATAL)
        val e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertTrue(Effect.Disconnect in e)
        assertEquals(Effect.StopService(StopReason.CAMERA_FAILED), e.last())
        assertEquals(Status.CAMERA_FAILED, c.status.status)
    }

    @Test fun closedWithoutErrorWhileBoundMeansStartingAgain() {
        val c = controller()
        c.streaming()
        c.onCameraCondition(CameraCondition.CLOSED)
        val e = take()
        assertEquals(listOf(false), e.states())
        assertEquals(listOf(Status.CAMERA_STARTING), e.statuses())
    }

    // ------------------------------------------------------------------ unreachable laptop

    @Test fun reconnectBackoffAndCameraReleaseAfter30Seconds() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.SILENCE))
        var e = take()
        assertEquals(listOf(Status.CONNECTING), e.statuses())
        assertFalse("camera stays bound for the first 30 s", Effect.UnbindCamera in e)
        assertEquals(1, e.ofType<Effect.StartDiscovery>().size) // network failure: scan at once
        // Retries after 1, 2, 4, 8 s (each attempt fails).
        val gaps = ArrayList<Long>()
        var last = sched.nowMs()
        repeat(4) {
            var connect: Effect.Connect? = null
            while (connect == null) {
                sched.advanceBy(100)
                connect = take().connects().firstOrNull()
            }
            gaps += sched.nowMs() - last
            last = sched.nowMs()
            c.onConnectionClosed(connect.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        }
        assertEquals(listOf(1_000L, 2_000L, 4_000L, 8_000L), gaps)
        assertEquals(15_000L, sched.nowMs())
        sched.advanceBy(15_000) // 30 s unreachable
        e = take()
        assertTrue("camera released after 30 s", Effect.UnbindCamera in e)
        assertTrue(Status.WAITING_FOR_LAPTOP in e.statuses())
        assertFalse(e.any { it is Effect.StopService })
    }

    @Test fun retriesKeepGoingEvery10SecondsAndWelcomeRebindsTheCamera() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(code = 1006))
        var connects = 0
        var lastId = id
        repeat(12) {
            sched.advanceBy(10_000)
            take().connects().lastOrNull()?.let {
                connects++
                lastId = it.connectionId
                c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
            }
        }
        assertTrue(connects >= 10)
        take()
        sched.advanceBy(10_000)
        lastId = take().connects().last().connectionId
        c.onWelcome(lastId, welcome)
        val e = take()
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), e.ofType<Effect.BindCamera>())
        c.onCameraCondition(CameraCondition.OPEN)
        assertEquals(listOf(true), take().states())
        // The backoff starts from 1 s again after a success.
        c.onConnectionClosed(lastId, closeInfo(code = 1006))
        take()
        sched.advanceBy(1_000)
        assertEquals(1, take().connects().size)
    }

    @Test fun thirtyMinutesUnreachableStopsTheService() {
        val c = controller()
        c.start()
        var id = c.currentId()
        var stopped: Effect.StopService? = null
        var t = 0L
        while (stopped == null && t < 40 * minute) {
            c.onConnectionClosed(id, closeInfo(failure = CloseFailure.CONNECT_TIMEOUT, welcomed = false))
            var next: Effect.Connect? = null
            while (next == null && stopped == null) {
                sched.advanceBy(1_000)
                t += 1_000
                val e = take()
                next = e.connects().lastOrNull()
                stopped = e.ofType<Effect.StopService>().firstOrNull()
                e.ofType<Effect.StartDiscovery>().forEach { c.onDiscoveryResult(it.scanId, null) }
            }
            if (next != null) id = next.connectionId
        }
        assertEquals(Effect.StopService(StopReason.LAPTOP_NOT_FOUND), stopped)
        assertEquals(30 * minute, sched.nowMs())
        assertEquals(Status.STOPPED, c.status.status)
        assertEquals(StopReason.LAPTOP_NOT_FOUND, c.status.stopReason)
    }

    @Test fun reconnectLateInTheThirtyMinutesStartsTheClockAgain() {
        val c = controller()
        c.start()
        var id = c.currentId()
        // Unreachable: every attempt fails, every scan finds nothing.
        fun failEverything() {
            val e = take()
            e.connects().forEach { c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false)) }
            e.ofType<Effect.StartDiscovery>().forEach { c.onDiscoveryResult(it.scanId, null) }
        }
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        while (sched.nowMs() < 29 * minute + 50_000) {
            failEverything()
            sched.advanceBy(1_000)
        }
        failEverything()
        assertEquals(Status.LAPTOP_NOT_FOUND, c.status.status)
        c.reconnect() // the user taps Reconnect at 29:50
        var e = take()
        assertEquals(1, e.connects().size)
        assertEquals("the camera stays released until the laptop answers", emptyList<Effect.BindCamera>(), e.ofType<Effect.BindCamera>())
        id = e.connects().single().connectionId
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        var stoppedAt: Long? = null
        while (stoppedAt == null && sched.nowMs() < 70 * minute) {
            sched.advanceBy(1_000)
            e = take()
            if (e.any { it is Effect.StopService }) stoppedAt = sched.nowMs()
            e.connects().forEach { c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false)) }
            e.ofType<Effect.StartDiscovery>().forEach { c.onDiscoveryResult(it.scanId, null) }
            assertFalse(e.any { it is Effect.BindCamera })
        }
        assertEquals("30 minutes after the tap, not 10 s", 29 * minute + 50_000 + 30 * minute, stoppedAt)
        assertEquals(StopReason.LAPTOP_NOT_FOUND, c.status.stopReason)
    }

    @Test fun reconnectDuringTheFirst30SecondsKeepsTheCamera() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK))
        take()
        sched.advanceBy(5_000)
        take().connects().forEach { c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false)) }
        take()
        c.reconnect()
        val e = take()
        assertEquals(1, e.connects().size)
        assertFalse("still within the 30 s grace: the camera stays bound", Effect.UnbindCamera in e)
        assertEquals(Status.CONNECTING, c.status.status)
    }

    @Test fun aWelcomeTimeoutRetriesWithoutScanning() {
        // The socket opened with the pinned certificate at the saved address: the laptop is there.
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.WELCOME_TIMEOUT, welcomed = false))
        val e = take()
        assertEquals(emptyList<Effect.StartDiscovery>(), e.ofType<Effect.StartDiscovery>())
        sched.advanceBy(1_000)
        assertEquals(1, take().connects().size)
    }

    @Test fun aWelcomeCancelsTheThirtyMinuteStop() {
        val c = controller()
        c.start()
        val id = c.currentId()
        sched.advanceBy(29 * minute)
        c.onWelcome(id, welcome)
        sched.advanceBy(10 * minute)
        assertFalse(take().any { it is Effect.StopService })
    }

    // ------------------------------------------------------------------ discovery

    @Test fun discoveryFindsANewAddress() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK))
        val scan = take().ofType<Effect.StartDiscovery>().single()
        assertEquals(host, scan.lastHost)
        assertEquals(8443, scan.port)
        val newHost = ip("192.168.43.77")
        c.onDiscoveryResult(scan.scanId, newHost, "wlan1")
        val e = take()
        assertTrue(Effect.HostChanged(newHost, "wlan1") in e)
        assertEquals(newHost, e.connects().single().host)
        // Later retries go to the new address.
        c.onConnectionClosed(e.connects().single().connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        sched.advanceBy(2_000) // second step of the backoff
        assertEquals(newHost, take().connects().single().host)
    }

    @Test fun discoveryBackoffAndNotFoundStatus() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        val scanTimes = ArrayList<Long>()
        repeat(6 * 60) { // 6 minutes, second by second
            val e = take()
            e.ofType<Effect.StartDiscovery>().forEach {
                scanTimes += sched.nowMs()
                c.onDiscoveryResult(it.scanId, null)
            }
            e.connects().forEach { c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false)) }
            sched.advanceBy(1_000)
        }
        assertEquals(listOf(0L, 30_000L, 90_000L, 210_000L), scanTimes.take(4))
        assertEquals(Status.LAPTOP_NOT_FOUND, c.status.status)
    }

    @Test fun staleOrLateScanResultsAreIgnored() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK))
        val scan = take().ofType<Effect.StartDiscovery>().single()
        c.onDiscoveryResult(scan.scanId + 5, ip("192.168.43.9"))
        assertEquals(emptyList<Effect>(), take())
        sched.advanceBy(1_000)
        val retry = take().connects().single()
        c.onWelcome(retry.connectionId, welcome)
        assertTrue(take().contains(Effect.StopDiscovery)) // the scan isn't needed any more
        c.onDiscoveryResult(scan.scanId, ip("192.168.43.9"))
        assertFalse(take().any { it is Effect.HostChanged || it is Effect.Connect })
    }

    @Test fun refusedSavedAddressCountsAsUnreachable() {
        allowed = { false }
        val c = controller()
        c.start()
        var e = take()
        assertEquals(emptyList<Effect.Connect>(), e.connects())
        assertEquals(1, e.ofType<Effect.StartDiscovery>().size)
        assertTrue(e.any { it is Effect.Log })
        allowed = { true }
        sched.advanceBy(1_000)
        e = take()
        assertEquals(host, e.connects().single().host)
    }

    @Test fun networkChangeRetriesAtOnce() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.NETWORK))
        val scan = take().ofType<Effect.StartDiscovery>().single()
        c.onDiscoveryResult(scan.scanId, null)
        sched.advanceBy(1_000)
        c.onConnectionClosed(take().connects().single().connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
        take()
        sched.advanceBy(10_500) // past the minimum rescan gap; next retry is 2 s after the last failure... already done
        take().connects().forEach { c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false)) }
        take()
        c.onNetworkChanged()
        val e = take()
        assertEquals(1, e.connects().size)
        assertEquals(1, e.ofType<Effect.StartDiscovery>().size)
        // While connected, network changes do nothing.
        c.onWelcome(e.connects().single().connectionId, welcome)
        take()
        c.onNetworkChanged()
        assertEquals(emptyList<Effect>(), take())
    }

    // ------------------------------------------------------------------ the 4.3 close-code table

    private fun assertForgetPairing(info: CloseInfo) {
        val c = controller()
        effects.clear()
        val id = c.streaming()
        c.onConnectionClosed(id, info)
        val e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertTrue(Effect.Disconnect in e)
        assertTrue(Effect.ForgetPairing in e)
        assertEquals(Effect.StopService(StopReason.PAIR_AGAIN), e.last())
        assertEquals(Status.PAIR_AGAIN, c.status.status)
        sched.advanceBy(60 * minute)
        assertEquals(emptyList<Effect>(), take()) // no retry
    }

    @Test fun unauthorizedAndRevokedForgetThePairing() {
        assertForgetPairing(closeInfo(code = 4401))
        assertForgetPairing(closeInfo(code = 4403))
        assertForgetPairing(closeInfo(code = 4403, revoked = true))
        assertForgetPairing(closeInfo(failure = CloseFailure.NETWORK, revoked = true))
        assertForgetPairing(closeInfo(code = 1006, error = "unauthorized"))
    }

    @Test fun replacedStopsWithoutRetry() {
        for (info in listOf(closeInfo(code = 4409), closeInfo(replaced = true, failure = CloseFailure.NETWORK))) {
            val c = controller()
            effects.clear()
            val id = c.streaming()
            c.onConnectionClosed(id, info)
            val e = take()
            assertTrue(Effect.UnbindCamera in e)
            assertFalse(Effect.ForgetPairing in e)
            assertEquals(Effect.StopService(StopReason.REPLACED), e.last())
            assertEquals(Status.REPLACED, c.status.status)
            sched.advanceBy(60 * minute)
            assertEquals(emptyList<Effect>(), take())
        }
    }

    @Test fun busyReleasesTheCameraNeverRetriesAndStopsAfter30Minutes() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(code = 4423, error = "busy", welcomed = false))
        var e = take()
        assertTrue(Effect.UnbindCamera in e)
        assertEquals(listOf(Status.BUSY), e.statuses())
        sched.advanceBy(29 * minute)
        e = take()
        assertEquals("no automatic retry", emptyList<Effect.Connect>(), e.connects())
        assertEquals(emptyList<Effect.StartDiscovery>(), e.ofType<Effect.StartDiscovery>())
        sched.advanceBy(1 * minute)
        e = take()
        assertEquals(Effect.StopService(StopReason.BUSY_TIMEOUT), e.last())
        assertEquals(Status.STOPPED, c.status.status)
    }

    @Test fun reconnectFromBusyBindsTheCameraOnlyAfterWelcome() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(code = 4423))
        take()
        c.reconnect()
        var e = take()
        val again = e.connects().single()
        assertEquals(emptyList<Effect.BindCamera>(), e.ofType<Effect.BindCamera>())
        assertEquals(listOf(Status.CONNECTING), e.statuses())
        // Busy again: still no camera, still no retry.
        c.onConnectionClosed(again.connectionId, closeInfo(code = 4423, welcomed = false))
        assertEquals(listOf(Status.BUSY), take().statuses())
        c.reconnect()
        val third = take().connects().single()
        c.onWelcome(third.connectionId, welcome)
        e = take()
        assertEquals(listOf(Effect.BindCamera(VideoFormat.DEFAULT)), e.ofType<Effect.BindCamera>())
        // The 30-minute busy stop was cancelled.
        sched.advanceBy(60 * minute)
        assertFalse(take().any { it is Effect.StopService })
    }

    @Test fun startWhileBusyBindsAtOnce() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(code = 4423))
        take()
        c.start()
        val e = take()
        assertEquals(1, e.connects().size)
        assertEquals(1, e.ofType<Effect.BindCamera>().size)
    }

    @Test fun laptopQuitRetriesEvery10SecondsAndScansOnlyLater() {
        val c = controller()
        val id = c.streaming()
        c.onConnectionClosed(id, closeInfo(code = 1001, bye = true))
        var e = take()
        assertEquals(listOf(Status.LAPTOP_QUIT), e.statuses())
        assertEquals(emptyList<Effect.StartDiscovery>(), e.ofType<Effect.StartDiscovery>())
        val connectTimes = ArrayList<Long>()
        var scanAt: Long? = null
        repeat(45) {
            sched.advanceBy(1_000)
            e = take()
            e.connects().forEach {
                connectTimes += sched.nowMs()
                c.onConnectionClosed(it.connectionId, closeInfo(failure = CloseFailure.NETWORK, welcomed = false))
            }
            if (scanAt == null && e.ofType<Effect.StartDiscovery>().isNotEmpty()) scanAt = sched.nowMs()
        }
        assertEquals(listOf(10_000L, 20_000L, 30_000L, 40_000L), connectTimes)
        assertEquals(30_000L, scanAt)
        assertEquals(Status.LAPTOP_QUIT, c.status.status)
        assertTrue(effects.isEmpty())
    }

    @Test fun protocolProblemsRetryWithBackoffWithoutScanning() {
        for (code in listOf(4408, 4400, 1009)) {
            val c = controller()
            effects.clear()
            val id = c.streaming()
            c.onConnectionClosed(id, closeInfo(code = code))
            val e = take()
            assertEquals(emptyList<Effect.StartDiscovery>(), e.ofType<Effect.StartDiscovery>())
            assertTrue(e.ofType<Effect.Log>().single().message.contains("$code"))
            sched.advanceBy(1_000)
            assertEquals(1, take().connects().size)
            assertEquals(code, c.status.lastCloseCode)
        }
    }

    @Test fun otherCodesRetryWithBackoff() {
        for (info in listOf(closeInfo(code = 1000), closeInfo(code = 1011), closeInfo(failure = CloseFailure.HTTP_REFUSED))) {
            val c = controller()
            effects.clear()
            val id = c.streaming()
            c.onConnectionClosed(id, info)
            assertFalse(take().any { it is Effect.StopService })
            sched.advanceBy(999)
            assertEquals(emptyList<Effect.Connect>(), take().connects())
            sched.advanceBy(1)
            assertEquals(1, take().connects().size)
        }
    }

    @Test fun certificateMismatchScansOnceThenStops() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.CERTIFICATE_MISMATCH, welcomed = false))
        var e = take()
        val scan = e.ofType<Effect.StartDiscovery>().single()
        sched.advanceBy(20_000)
        assertEquals("never retry a host with the wrong certificate", emptyList<Effect.Connect>(), take().connects())
        c.onDiscoveryResult(scan.scanId, null)
        e = take()
        assertEquals(Effect.StopService(StopReason.CERTIFICATE_CHANGED), e.last())
        assertEquals(Status.CERT_CHANGED, c.status.status)
        assertFalse(Effect.ForgetPairing in e)
    }

    @Test fun certificateMismatchButTheLaptopMovedConnectsThere() {
        val c = controller()
        c.start()
        val id = c.currentId()
        c.onConnectionClosed(id, closeInfo(failure = CloseFailure.CERTIFICATE_MISMATCH, welcomed = false))
        val scan = take().ofType<Effect.StartDiscovery>().single()
        val moved = ip("192.168.43.66")
        c.onDiscoveryResult(scan.scanId, moved)
        val e = take()
        assertEquals(moved, e.connects().single().host)
        assertFalse(e.any { it is Effect.StopService })
    }

    // ------------------------------------------------------------------ stale generations

    @Test fun eventsFromStaleConnectionsAreIgnored() {
        val c = controller()
        c.start()
        val first = c.currentId()
        c.reconnect() // a second connection replaces the first
        val second = c.currentId()
        assertTrue(second > first)
        // A 4409 aimed at the old duplicate connection must never stop the app.
        c.onConnectionClosed(first, closeInfo(code = 4409, replaced = true))
        c.onConnectionClosed(first, closeInfo(code = 4401))
        c.onWelcome(first, welcome)
        assertEquals(emptyList<Effect>(), take())
        assertTrue(c.isRunning)
        c.onWelcome(second, welcome)
        assertTrue(take().states().isNotEmpty())
        // A second close for the same connection is ignored too.
        c.onConnectionClosed(second, closeInfo(code = 1006))
        take()
        c.onConnectionClosed(second, closeInfo(code = 4409))
        assertEquals(emptyList<Effect>(), take())
        assertTrue(c.isRunning)
    }

    // ------------------------------------------------------------------ misc

    @Test fun pairingUnavailableForgetsAndStops() {
        val c = controller()
        c.onPairingUnavailable()
        val e = take()
        assertTrue(Effect.ForgetPairing in e)
        assertEquals(Effect.StopService(StopReason.PAIR_AGAIN), e.last())
    }

    @Test fun sinkMayCallBackSynchronously() {
        val sched2 = ManualScheduler(0)
        val seen = ArrayList<Effect>()
        lateinit var c: StreamController
        c = StreamController(StreamController.Config(host, 8443), sched2, sched2, { true }) { effect ->
            seen += effect
            // Executing a Connect "instantly succeeds": the welcome is queued, not nested.
            if (effect is Effect.Connect) c.onWelcome(effect.connectionId, welcome)
            if (effect is Effect.BindCamera) c.onCameraCondition(CameraCondition.OPEN)
        }
        c.start()
        assertEquals(Status.STREAMING, c.status.status)
        assertEquals(Effect.SendState(true, ""), seen.filterIsInstance<Effect.SendState>().last())
        val order = seen.map { it::class.simpleName }
        assertTrue(order.indexOf("Connect") < order.indexOf("SendState"))
    }

    @Test fun statusIsOnlyEmittedWhenItChanges() {
        val c = controller()
        c.streaming()
        repeat(5) { c.onCameraCondition(CameraCondition.OPEN) }
        c.onCameraSwitched("Back camera")
        assertEquals(emptyList<Effect>(), take())
    }

    @Test fun configValidation() {
        try {
            StreamController.Config(host, 0)
            throw AssertionError("port 0 accepted")
        } catch (_: IllegalArgumentException) {
        }
    }
}
