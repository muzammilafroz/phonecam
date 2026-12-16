package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.control.Effect
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.net.Discovery
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.ScanGroup
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.BeforeClass
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestName
import org.junit.rules.Timeout

/** Brief 9.2 case 10 / 5.4: finding the laptop again when its address changed. */
class DiscoveryE2eTest {
    @get:Rule val timeout: Timeout = Timeout.seconds(90)
    @get:Rule val testName = TestName()
    private val closer = Closer()

    @After fun tearDown() = closer.close()

    companion object {
        /** The synthetic frames are made here, outside every test's real-time waits. */
        @JvmStatic @BeforeClass fun makeFrames() = SyntheticFrames.prepare()
    }

    /**
     * The laptop is at 127.0.0.7, the phone saved 127.0.0.3 (nothing there), and ANOTHER
     * PhoneCam laptop (different certificate) listens on 127.0.0.5 with the same port. Scanning
     * 127.0.0.1–127.0.0.20 finds only the pinned one; through the StreamController the failed
     * saved host leads to a scan, HostChanged(127.0.0.7) and a working stream.
     */
    @Test fun discoveryFindsThePinnedLaptopWhenTheSavedHostIsWrong() {
        val name = "${javaClass.simpleName}.${testName.methodName}"
        val real = closer.add(Harness.start(name, "127.0.0.7"))
        val decoy = closer.add(Harness.start("$name-decoy", "127.0.0.5", real.port))
        assertEquals(real.port, decoy.port)
        assertFalse("the decoy has its own certificate", decoy.pin.matches(real.pin))
        val candidates = loopbackRange(1, 20)

        assertEquals(ip("127.0.0.7"), Discovery.scan(candidates, real.port, real.pin))
        // The decoy is reachable on that port: it is skipped only because of its certificate.
        assertEquals(ip("127.0.0.5"), Discovery.scan(candidates, real.port, decoy.pin))
        assertNull(Discovery.scan(candidates - ip("127.0.0.7"), real.port, real.pin))
        // The app's own path: candidates from the interface (the /24 around the phone's address,
        // nearest to the saved host first), probed group by group.
        val groups = Discovery.candidatesFor(E2ePolicy.interfaces, E2ePolicy.policy, "lo", ip("127.0.0.3"), pairedOnWifi = false)
        assertEquals(listOf(ScanGroup(E2ePolicy.interfaces[0], groups[0].hosts)), groups)
        assertEquals(listOf(ip("127.0.0.3"), ip("127.0.0.2"), ip("127.0.0.4")), groups[0].hosts.take(3))
        val match = Discovery.scanGroups(groups, real.port, real.pin)
        assertEquals(ip("127.0.0.7"), match?.host)
        assertEquals("lo", match?.iface?.name)

        val a = pairOk(real, "A")
        val sim = closer.add(ServiceSim("A", ip("127.0.0.3"), real.port, real.pin, a.token, candidates = candidates))
        sim.start()
        sim.awaitStatus(Status.STREAMING, timeoutMs = 10_000)
        assertEquals(listOf(ip("127.0.0.3"), ip("127.0.0.7")), sim.connects.map { it.host })
        assertEquals(CloseFailure.NETWORK, sim.closes.onlyOne("closes").failure)
        assertEquals(listOf(ip("127.0.0.7")), sim.scanResults.toList())
        assertEquals(listOf(Effect.HostChanged(ip("127.0.0.7"))), sim.effects.filterIsInstance<Effect.HostChanged>())
        real.awaitState("frames from the found phone") { it.connected && it.deviceId == a.deviceId && it.frames > 0 }
        assertFalse("the decoy never saw the phone", decoy.state().connected)
        assertEquals(emptyList<String>(), decoy.deviceIds())
    }

    /**
     * Owner decision (certificate mismatch at the saved host): another PhoneCam laptop (another
     * certificate) now answers at the saved address. The controller scans ONCE for the pinned
     * certificate: if the paired laptop moved, it connects there; if it is gone, the service
     * stops with CERT_CHANGED. The other certificate is never accepted, nothing is sent to it.
     */
    @Test fun aDifferentCertificateAtTheSavedHostScansOnceThenStops() {
        val name = "${javaClass.simpleName}.${testName.methodName}"
        val real = closer.add(Harness.start(name, "127.0.0.7"))
        val decoy = closer.add(Harness.start("$name-decoy", "127.0.0.5", real.port))
        val candidates = loopbackRange(1, 20)
        val a = pairOk(real, "A")

        // The paired laptop moved to 127.0.0.7; the saved 127.0.0.5 is now the other laptop.
        val moved = closer.add(ServiceSim("A", ip("127.0.0.5"), real.port, real.pin, a.token, candidates = candidates))
        moved.start()
        moved.awaitStatus(Status.STREAMING, timeoutMs = 10_000)
        assertEquals(CloseFailure.CERTIFICATE_MISMATCH, moved.closes.onlyOne("closes").failure)
        assertEquals(listOf(ip("127.0.0.5"), ip("127.0.0.7")), moved.connects.map { it.host })
        assertEquals(listOf(Effect.HostChanged(ip("127.0.0.7"))), moved.effects.filterIsInstance<Effect.HostChanged>())
        real.awaitState("frames from the phone") { it.connected && it.deviceId == a.deviceId && it.frames > 0 }
        moved.close()

        // The paired laptop is gone as well: one scan finds nothing -> stop, no retries.
        real.quit()
        val gone = closer.add(ServiceSim("A2", ip("127.0.0.5"), real.port, real.pin, a.token, candidates = candidates))
        gone.start()
        gone.awaitStatus(Status.CERT_CHANGED, timeoutMs = 10_000)
        assertEquals(StopReason.CERTIFICATE_CHANGED, gone.stopReason)
        assertEquals(CloseFailure.CERTIFICATE_MISMATCH, gone.closes.onlyOne("closes").failure)
        assertEquals("exactly one scan", listOf<Ipv4?>(null), gone.scanResults.toList())
        gone.advance(31 * 60_000L)
        assertEquals(1, gone.connects.size)
        assertEquals(1, gone.effects.count { it is Effect.StartDiscovery })
        assertFalse("the other laptop never saw the phone", decoy.state().connected)
        assertEquals(emptyList<String>(), decoy.deviceIds())
    }
}
