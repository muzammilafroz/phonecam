package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.control.Effect
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.protocol.CloseAction
import io.github.muzammilafroz.phonecam.core.protocol.CloseCodes
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.stream.Backoff
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.BeforeClass
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestName
import org.junit.rules.Timeout

/**
 * Brief 9.2: how sessions end (revoke, replaced, busy, laptop quit) with the real server, seen
 * by the client (close codes) and by the StreamController driven like the app's service
 * ([ServiceSim]: real network time, virtual controller time).
 */
class SessionE2eTest {
    @get:Rule val timeout: Timeout = Timeout.seconds(90)
    @get:Rule val testName = TestName()
    private val closer = Closer()

    @After fun tearDown() = closer.close()

    companion object {
        /** The synthetic frames are made here, outside every test's real-time waits. */
        @JvmStatic @BeforeClass fun makeFrames() = SyntheticFrames.prepare()
    }

    private fun harness(host: String = "127.0.0.1"): Harness =
        closer.add(Harness.start("${javaClass.simpleName}.${testName.methodName}", host))

    private fun sim(name: String, h: Harness, token: String): ServiceSim =
        closer.add(ServiceSim(name, h.host, h.port, h.pin, token))

    private val thirtyMinutes = 30 * 60_000L

    /** Starts [sim] and waits until the laptop shows its frames. */
    private fun streaming(sim: ServiceSim, h: Harness, deviceId: String) {
        sim.start()
        sim.awaitStatus(Status.STREAMING)
        h.awaitState("${deviceId.take(4)}… streaming") { it.deviceId == deviceId && it.streaming && it.frames > 0 }
    }

    /**
     * 9.2 case 5: revoked on the laptop -> `revoked` + 4403 -> FORGET_PAIRING: the controller
     * releases the camera, forgets the pairing and stops (PAIR_AGAIN), never retrying. The old
     * token then gets 4401 (unknown), the other "pair again" code.
     */
    @Test fun revokeCloses4403AndTheControllerForgetsThePairing() {
        val h = harness()
        val a = pairOk(h, "A")
        val sim = sim("A", h, a.token)
        streaming(sim, h, a.deviceId)

        assertTrue(h.revoke(a.deviceId))
        sim.awaitStatus(Status.PAIR_AGAIN)
        val info = sim.closes.onlyOne("closes")
        assertEquals(CloseCodes.REVOKED, info.code)
        assertTrue(info.sawRevoked)
        assertTrue(info.wasWelcomed)
        assertEquals(CloseAction.FORGET_PAIRING, CloseAction.of(info))
        assertTrue("the pairing was forgotten", sim.forgotten)
        assertEquals(StopReason.PAIR_AGAIN, sim.stopReason)
        assertFalse(sim.cameraBound)
        assertFalse(sim.isRunning)
        val effects = sim.effects.toList()
        val unbind = effects.lastIndexOf(Effect.UnbindCamera)
        val forget = effects.indexOf(Effect.ForgetPairing)
        val stop = effects.indexOf(Effect.StopService(StopReason.PAIR_AGAIN))
        assertTrue("UnbindCamera, ForgetPairing, then StopService: $effects", unbind in 0 until forget && forget < stop)
        assertTrue(unbind > effects.indexOfLast { it is Effect.BindCamera })
        sim.advance(thirtyMinutes + 60_000)
        assertEquals("never retried", 1, sim.connects.size)
        assertTrue(h.deviceIds().isEmpty())
        assertFalse(h.state().connected)

        val handle = closer.add(ClientHandle())
        val rec = Recorder()
        handle.connect(h, a.token, rec)
        val unknown = rec.awaitClose()
        assertEquals(CloseCodes.UNAUTHORIZED, unknown.code)
        assertEquals("unauthorized", unknown.sawErrorCode)
        assertFalse(unknown.wasWelcomed)
        assertEquals(CloseAction.FORGET_PAIRING, CloseAction.of(unknown))
    }

    /**
     * 9.2 case 6: the same token connecting twice (e.g. the app restarted while its old
     * connection lingered): the first gets `replaced` + 4409 and stops without retrying; the
     * second works.
     */
    @Test fun sameTokenTwiceReplacesTheFirstConnection() {
        val h = harness()
        val a = pairOk(h, "A")
        val old = sim("A-old", h, a.token)
        streaming(old, h, a.deviceId)

        val current = sim("A-new", h, a.token)
        current.start()
        current.awaitStatus(Status.STREAMING)
        old.awaitStatus(Status.REPLACED)
        val info = old.closes.onlyOne("closes of the old connection")
        assertEquals(CloseCodes.REPLACED, info.code)
        assertTrue(info.sawReplaced)
        assertEquals(CloseAction.REPLACED, CloseAction.of(info))
        assertEquals(StopReason.REPLACED, old.stopReason)
        assertFalse(old.cameraBound)
        old.advance(thirtyMinutes + 60_000)
        assertEquals("no automatic retry", 1, old.connects.size)

        val before = current.acks.get()
        h.awaitState("the second connection streams") { it.deviceId == a.deviceId && it.streaming && it.frames >= 5 }
        waitUntil({ "acks keep coming on the second connection (${current.acks.get() - before} new; closes ${current.closes})" }) {
            current.acks.get() >= before + 5
        }
        assertTrue(current.closes.isEmpty())
        assertEquals(Status.STREAMING, current.status)
    }

    /**
     * 9.2 case 6, stale generation: ONE client connects again while its old connection is still
     * open at the laptop (its close frame held back on the phone), so the laptop's `replaced` +
     * 4409 really reaches the old, stale connection. Nothing of it may reach the old or the
     * new listener; the new connection keeps working.
     */
    @Test fun aStaleGenerationsReplacedDoesNotAffectTheCurrentConnection() {
        val h = harness()
        val a = pairOk(h, "A")
        val handle = closer.add(ClientHandle())
        val tap = TapSocketFactory()
        closer.add(AutoCloseable { tap.releaseWrites() })
        val rec1 = Recorder()
        val gen1 = handle.client.connect(h.host, h.port, h.pin, a.token, E2eDevice.name("A"), E2eDevice.userAgent, rec1, tap)
        rec1.awaitWelcome()
        handle.streamPaced(rec1, 3)

        tap.holdWrites() // from now on nothing of the first connection leaves the phone
        val before = tap.bytesRead.get()
        val rec2 = Recorder()
        val gen2 = handle.connect(h, a.token, rec2)
        assertTrue(gen2 > gen1)
        rec2.awaitWelcome()
        // The laptop took the old session over (its own log says so) and sent `replaced` + 4409
        // down the old connection, which received those bytes.
        waitUntil("the laptop to replace the old session") { h.logContains("took over from the previous session") }
        waitUntil("the laptop's replaced/4409 to reach the old connection") { tap.bytesRead.get() > before }
        hold(300)
        tap.releaseWrites()
        hold(300)

        assertEquals("the old listener heard nothing after its welcome", 1, rec1.welcomes.size)
        assertTrue("no close reported for the stale connection: ${rec1.closes}", rec1.closes.isEmpty())
        assertEquals(3, rec1.acks.size)
        assertTrue(rec1.errors.isEmpty())
        assertTrue(rec2.closes.isEmpty())
        assertEquals(gen2, handle.client.generation)
        assertTrue(handle.client.isWelcomed)
        handle.streamPaced(rec2, 10)
        assertEquals(List(10) { true }, rec2.acks.toList())
        val st = h.state()
        assertTrue(st.connected)
        assertEquals(a.deviceId, st.deviceId)
        assertEquals("the new session's frames", 10, st.frames)
    }

    /**
     * 9.2 case 7 (paused): a second device connects while the first is PAUSED (StreamController
     * pause: camera released, `paused` sent): the first gets 4409 and stops (REPLACED, no
     * retry); the second streams.
     */
    @Test fun secondDeviceWhileTheFirstIsPausedReplacesIt() {
        val h = harness()
        val a = pairOk(h, "A")
        h.newCode()
        val b = pairOk(h, "B")
        val simA = sim("A", h, a.token)
        streaming(simA, h, a.deviceId)
        simA.pause()
        simA.awaitStatus(Status.USER_PAUSED)
        h.awaitState("A paused") { it.paused && !it.streaming }

        val simB = sim("B", h, b.token)
        streaming(simB, h, b.deviceId)
        simA.awaitStatus(Status.REPLACED)
        val info = simA.closes.onlyOne("closes of A")
        assertEquals(CloseCodes.REPLACED, info.code)
        assertTrue(info.sawReplaced)
        assertEquals(CloseAction.REPLACED, CloseAction.of(info))
        assertEquals(StopReason.REPLACED, simA.stopReason)
        simA.advance(thirtyMinutes + 60_000)
        assertEquals("no automatic retry", 1, simA.connects.size)
        assertTrue(simB.closes.isEmpty())
        assertFalse(h.state().paused)
    }

    /**
     * 9.2 case 7 (idle): the first device stopped sending frames more than 2 s ago (not paused);
     * a second device connects: the first gets 4409.
     */
    @Test fun secondDeviceWhileTheFirstIsIdleReplacesIt() {
        val h = harness()
        val a = pairOk(h, "A")
        h.newCode()
        val b = pairOk(h, "B")
        val first = closer.add(ClientHandle())
        val recA = Recorder()
        first.connect(h, a.token, recA, "A")
        recA.awaitWelcome()
        first.streamPaced(recA, 5)
        // The laptop's 2 s "streaming" window is real time: wait until it has passed.
        h.awaitState("A idle for 2 s", timeoutMs = 5_000) { it.connected && !it.paused && !it.streaming && it.frames == 5 }

        val second = closer.add(ClientHandle())
        val recB = Recorder()
        second.connect(h, b.token, recB, "B")
        recB.awaitWelcome()
        val info = recA.awaitClose()
        assertEquals(CloseCodes.REPLACED, info.code)
        assertTrue(info.sawReplaced)
        assertTrue(info.wasWelcomed)
        assertEquals(CloseAction.REPLACED, CloseAction.of(info))
        second.streamPaced(recB, 3)
        assertEquals(b.deviceId, h.state().deviceId)
        assertTrue(recB.closes.isEmpty())
    }

    /**
     * 9.2 case 8: a second device while the first STREAMS (frames < 2 s apart, not paused) gets
     * `busy` + 4423 and does NOT retry by itself (neither in real time nor in 30 minutes of the
     * controller's time); Reconnect (the user's tap) is refused the same way; after 30 minutes
     * busy the service stops. The first device is never disturbed.
     */
    @Test fun secondDeviceWhileTheFirstStreamsIsBusyAndDoesNotRetry() {
        val h = harness()
        val a = pairOk(h, "A")
        h.newCode()
        val b = pairOk(h, "B")
        val simA = sim("A", h, a.token)
        streaming(simA, h, a.deviceId)

        val simB = sim("B", h, b.token)
        simB.start()
        simB.awaitStatus(Status.BUSY)
        val info = simB.closes.onlyOne("closes of B")
        assertEquals(CloseCodes.BUSY, info.code)
        assertEquals("busy", info.sawErrorCode)
        assertFalse(info.wasWelcomed)
        assertEquals(CloseAction.BUSY, CloseAction.of(info))
        assertFalse("busy releases the camera", simB.cameraBound)
        assertTrue(simB.effects.contains(Effect.Disconnect))

        hold(1_000)
        simB.advance(thirtyMinutes - 1)
        hold(200)
        assertEquals("no automatic retry", 1, simB.connects.size)
        assertEquals(Status.BUSY, simB.status)
        assertTrue(simB.isRunning)
        val ackBefore = simA.acks.get()
        waitUntil({ "A keeps streaming (${simA.acks.get() - ackBefore} new acks; closes ${simA.closes})" }) { simA.acks.get() > ackBefore + 3 }
        assertTrue(simA.closes.isEmpty())
        assertEquals(a.deviceId, h.state().deviceId)

        simB.reconnect() // the user taps Reconnect while A still streams
        waitUntil({ "the second refusal (closes of B: ${simB.closes})" }) { simB.closes.size >= 2 }
        assertEquals("closes of B: ${simB.closes}", 2, simB.closes.size)
        assertEquals(CloseCodes.BUSY, simB.closes[1].code)
        simB.awaitStatus(Status.BUSY)
        assertEquals(2, simB.connects.size)
        assertTrue("A was never taken over", simA.closes.isEmpty())
        assertEquals(Status.STREAMING, simA.status)

        simB.advance(thirtyMinutes)
        simB.awaitStatus(Status.STOPPED)
        assertEquals(StopReason.BUSY_TIMEOUT, simB.stopReason)
        assertEquals(2, simB.connects.size)
        val st = h.state()
        assertEquals(a.deviceId, st.deviceId)
        assertTrue(st.streaming)
    }

    /**
     * 9.2 case 9: the laptop app quits -> `bye` + 1001 -> LAPTOP_QUIT: the controller retries
     * every 10 s (the policy value, checked on its own clock to the millisecond) and reconnects
     * once the laptop is back (harness restart on the same port).
     */
    @Test fun laptopQuitRetriesEveryTenSecondsAndReconnectsAfterARestart() {
        assertEquals(10_000L, Backoff.LAPTOP_QUIT_RETRY_MS)
        val quitBackoff = Backoff.laptopQuit()
        assertEquals(listOf(10_000L, 10_000L, 10_000L), List(3) { quitBackoff.next() })

        val h = harness()
        val a = pairOk(h, "A")
        val sim = sim("A", h, a.token)
        streaming(sim, h, a.deviceId)

        h.quit()
        sim.awaitStatus(Status.LAPTOP_QUIT)
        val bye = sim.closes.onlyOne("closes")
        assertEquals(CloseCodes.GOING_AWAY, bye.code)
        assertTrue(bye.sawBye)
        assertEquals(CloseAction.LAPTOP_QUIT, CloseAction.of(bye))
        assertEquals(1, sim.connects.size)

        sim.advance(9_999)
        hold(200)
        assertEquals("not before 10 s", 1, sim.connects.size)
        sim.advance(1)
        assertEquals("retried at 10 s", 2, sim.connects.size)
        waitUntil({ "the retry to fail (the laptop is still gone; closes ${sim.closes})" }) { sim.closes.size >= 2 }
        assertEquals("closes: ${sim.closes}", 2, sim.closes.size)
        assertEquals(CloseFailure.NETWORK, sim.closes[1].failure)
        assertNull(sim.closes[1].code)
        assertEquals(Status.LAPTOP_QUIT, sim.status)

        h.restart()
        sim.advance(9_999)
        hold(200)
        assertEquals("still every 10 s", 2, sim.connects.size)
        sim.advance(1)
        assertEquals(3, sim.connects.size)
        sim.awaitStatus(Status.STREAMING)
        h.awaitState("frames after the restart") { it.connected && it.deviceId == a.deviceId && it.streaming && it.frames > 0 }
        assertEquals("closes: ${sim.closes}", 2, sim.closes.size)
        assertTrue(sim.isRunning)
    }
}
