package io.github.muzammilafroz.phonecam.core.net

import io.github.muzammilafroz.phonecam.core.TestCerts
import io.github.muzammilafroz.phonecam.core.ip
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.atomic.AtomicInteger

class DiscoveryTest {
    private val policy = ProductionAddressPolicy()
    private val pin = TestCerts.pinOf(TestCerts.laptop)
    private val hotspot = LocalInterface("wlan1", ip("192.168.43.1"), 24)
    private val wifi = LocalInterface("wlan0", ip("10.42.0.17"), 24, isWifi = true)
    private val cellular = LocalInterface("rmnet_data0", ip("10.200.0.9"), 24, isCellularOrVpn = true)

    @Test fun slash24AroundTheOwnAddress() {
        val c = Discovery.candidates(hotspot, policy)
        assertEquals(253, c.size) // .2 .. .254
        assertEquals(ip("192.168.43.2"), c.first())
        assertEquals(ip("192.168.43.254"), c.last())
        assertFalse(ip("192.168.43.1") in c) // own address
        assertFalse(ip("192.168.43.0") in c)
        assertFalse(ip("192.168.43.255") in c)
        assertTrue(c.all { hotspot.subnet.contains(it) })
    }

    @Test fun smallSubnetsStayInside() {
        val small = LocalInterface("ap0", ip("10.42.0.5"), 28)
        val c = Discovery.candidates(small, policy)
        assertEquals((1..14).map { ip("10.42.0.$it") } - ip("10.42.0.5"), c)
    }

    @Test fun largeSubnetsOnlyTheSlash24() {
        val big = LocalInterface("wlan2", ip("172.20.5.9"), 16)
        val c = Discovery.candidates(big, policy)
        assertEquals(255, c.size) // 172.20.5.0..255 without the own address
        assertTrue(c.all { Subnet.of(ip("172.20.5.0"), 24).contains(it) })
        assertFalse(ip("172.20.5.9") in c)
    }

    @Test fun refusedInterfacesGiveNothing() {
        assertEquals(emptyList<Ipv4>(), Discovery.candidates(cellular, policy))
        assertEquals(emptyList<Ipv4>(), Discovery.candidates(LocalInterface("rmnet0", ip("10.1.1.1"), 24), policy))
        assertEquals(emptyList<Ipv4>(), Discovery.candidates(hotspot.copy(isUp = false), policy))
        assertEquals(emptyList<Ipv4>(), Discovery.candidates(LocalInterface("eth0", ip("203.0.113.5"), 24), policy))
    }

    @Test fun otherOwnAddressesAreExcludedToo() {
        val second = LocalInterface("wlan1", ip("192.168.43.77"), 24)
        val c = Discovery.candidates(hotspot, policy, listOf(hotspot, second))
        assertFalse(ip("192.168.43.77") in c)
        assertEquals(252, c.size)
    }

    @Test fun nearestToTheLastHostFirst() {
        val c = Discovery.candidates(hotspot, policy, nearHost = ip("192.168.43.100"))
        assertEquals(listOf("192.168.43.100", "192.168.43.99", "192.168.43.101", "192.168.43.98", "192.168.43.102").map(::ip), c.take(5))
        assertEquals(253, c.size)
    }

    private fun List<ScanGroup>.hosts(): List<Ipv4> = flatMap { it.hosts }

    @Test fun candidatesForUsesTheLastInterfaceThenWifiOnlyForWifiPairings() {
        val all = listOf(hotspot, wifi, cellular)
        val hotspotOnly = Discovery.candidatesFor(all, policy, "wlan1", ip("192.168.43.5"), pairedOnWifi = false)
        assertEquals(listOf(hotspot), hotspotOnly.map { it.iface })
        assertTrue(hotspotOnly.hosts().all { hotspot.subnet.contains(it) })
        assertEquals(253, hotspotOnly.hosts().size)
        val wifiPairing = Discovery.candidatesFor(all, policy, "wlan0", ip("10.42.0.50"), pairedOnWifi = true)
        assertEquals(listOf(wifi), wifiPairing.map { it.iface })
        assertTrue(wifiPairing.hosts().all { wifi.subnet.contains(it) })
        assertEquals(ip("10.42.0.50"), wifiPairing.hosts().first())
        val both = Discovery.candidatesFor(all, policy, "wlan1", null, pairedOnWifi = true)
        assertEquals(listOf(hotspot, wifi), both.map { it.iface }) // one group per interface, in order
        assertEquals(listOf(253, 253), both.map { it.hosts.size })
        assertTrue(both[0].hosts.all { hotspot.subnet.contains(it) })
        assertTrue(both[1].hosts.all { wifi.subnet.contains(it) })
        assertTrue(both.hosts().none { cellular.subnet.contains(it) })
    }

    @Test fun aHotspotPairingNeverScansTheWifiEvenWhenTheNamesMatch() {
        // Phones without hotspot + Wi-Fi at the same time use one name (wlan0) for both. The
        // laptop was found on the hotspot's wlan0; now wlan0 is a Wi-Fi client (home, office,
        // café): it must not be scanned for a hotspot pairing.
        val wifiNow = LocalInterface("wlan0", ip("10.42.0.17"), 24, isWifi = true)
        assertEquals(emptyList<ScanGroup>(), Discovery.candidatesFor(listOf(wifiNow), policy, "wlan0", ip("192.168.43.5"), pairedOnWifi = false))
        assertEquals(emptyList<ScanGroup>(), Discovery.candidatesFor(listOf(wifiNow, cellular), policy, "wlan0", null, pairedOnWifi = false))
        // With the hotspot back (under another name), only the hotspot is scanned.
        val ap = LocalInterface("ap0", ip("192.168.43.1"), 24)
        val groups = Discovery.candidatesFor(listOf(wifiNow, ap), policy, "wlan0", ip("192.168.43.5"), pairedOnWifi = false)
        assertEquals(listOf(ap), groups.map { it.iface })
        assertTrue(groups.hosts().none { wifiNow.subnet.contains(it) })
        // A same-Wi-Fi pairing does scan it.
        assertEquals(listOf(wifiNow), Discovery.candidatesFor(listOf(wifiNow), policy, "wlan0", null, pairedOnWifi = true).map { it.iface })
    }

    @Test fun candidatesForFallsBackToHotspotLikeInterfaces() {
        // The hotspot came back on a different interface name.
        val renamed = LocalInterface("swlan0", ip("192.168.120.1"), 24)
        val c = Discovery.candidatesFor(listOf(renamed, wifi, cellular), policy, "wlan1", ip("192.168.43.5"), pairedOnWifi = false)
        assertEquals(listOf(renamed), c.map { it.iface })
        assertEquals(253, c.hosts().size)
        assertTrue(c.hosts().all { renamed.subnet.contains(it) })
        assertEquals(emptyList<ScanGroup>(), Discovery.candidatesFor(listOf(cellular), policy, "wlan1", null, pairedOnWifi = true))
        assertEquals(10, Discovery.candidatesFor(listOf(hotspot), policy, "wlan1", null, false, maxHosts = 10).hosts().size)
        val capped = Discovery.candidatesFor(listOf(hotspot, wifi), policy, "wlan1", null, true, maxHosts = 300)
        assertEquals(listOf(253, 47), capped.map { it.hosts.size })
    }

    // ------------------------------------------------------------ scan (fake probe)

    @Test fun scanFindsTheMatchingHostAndProbesOnlyCandidates() {
        val candidates = (1..200).map { ip("10.42.0.$it") }
        val probed = Collections.synchronizedSet(HashSet<Ipv4>())
        val found = Discovery.scan(candidates, 8443, pin, probe = { h, port, p, timeout, _ ->
            assertEquals(8443, port)
            assertTrue(p.matches(pin))
            assertEquals(Discovery.DEFAULT_TIMEOUT_MS, timeout)
            probed += h
            h == ip("10.42.0.150")
        })
        assertEquals(ip("10.42.0.150"), found)
        assertTrue(candidates.containsAll(probed))
    }

    @Test fun scanNeverRunsMoreThanParallelismProbes() {
        val candidates = (1..254).map { ip("192.168.43.$it") }
        val running = AtomicInteger()
        val maxRunning = AtomicInteger()
        val calls = AtomicInteger()
        val found = Discovery.scan(candidates, 8443, pin, probe = { _, _, _, _, _ ->
            val now = running.incrementAndGet()
            maxRunning.accumulateAndGet(now) { a, b -> maxOf(a, b) }
            Thread.sleep(3)
            running.decrementAndGet()
            calls.incrementAndGet()
            false
        })
        assertNull(found)
        assertEquals(254, calls.get()) // every candidate tried once
        assertTrue("max ${maxRunning.get()}", maxRunning.get() <= Discovery.DEFAULT_PARALLELISM)
        val small = AtomicInteger()
        val smallMax = AtomicInteger()
        Discovery.scan(candidates.take(20), 1, pin, parallelism = 4, probe = { _, _, _, _, _ ->
            smallMax.accumulateAndGet(small.incrementAndGet()) { a, b -> maxOf(a, b) }
            Thread.sleep(2)
            small.decrementAndGet()
            false
        })
        assertTrue(smallMax.get() <= 4)
    }

    @Test fun scanCanBeCancelled() {
        val cancel = ScanCancellation()
        val calls = AtomicInteger()
        val start = System.nanoTime()
        val t = Thread { Thread.sleep(100); cancel.cancel() }
        t.start()
        val found = Discovery.scan((1..254).map { ip("192.168.43.$it") }, 8443, pin, parallelism = 2, cancel = cancel,
            probe = { _, _, _, _, _ -> calls.incrementAndGet(); Thread.sleep(50); false })
        val ms = (System.nanoTime() - start) / 1_000_000
        assertNull(found)
        assertTrue("took $ms ms", ms < 1_000)
        assertTrue(calls.get() < 254)
        val after = calls.get()
        Thread.sleep(150)
        assertTrue(calls.get() <= after + 2) // workers stop picking new hosts
        assertNull(Discovery.scan(listOf(ip("10.0.0.1")), 1, pin, cancel = cancel, probe = { _, _, _, _, _ -> true }))
    }

    @Test fun scanToleratesThrowingProbesAndEmptyLists() {
        assertNull(Discovery.scan(emptyList(), 8443, pin, probe = { _, _, _, _, _ -> true }))
        val found = Discovery.scan(listOf(ip("10.0.0.1"), ip("10.0.0.2")), 8443, pin, parallelism = 1, probe = { h, _, _, _, _ ->
            if (h == ip("10.0.0.1")) throw IllegalStateException("boom")
            true
        })
        assertEquals(ip("10.0.0.2"), found)
    }

    /** A socket that remembers which factory (network) made it. */
    private class TaggedSocket(val tag: String) : java.net.Socket()

    /** Stands in for one network's socket factory (Android: `Network.getSocketFactory()`). */
    private class TaggingFactory(private val tag: String) : javax.net.SocketFactory() {
        override fun createSocket(): java.net.Socket = TaggedSocket(tag)
        override fun createSocket(h: String?, p: Int): java.net.Socket = throw UnsupportedOperationException()
        override fun createSocket(h: String?, p: Int, a: InetAddress?, lp: Int): java.net.Socket = throw UnsupportedOperationException()
        override fun createSocket(h: InetAddress?, p: Int): java.net.Socket = throw UnsupportedOperationException()
        override fun createSocket(h: InetAddress?, p: Int, a: InetAddress?, lp: Int): java.net.Socket = throw UnsupportedOperationException()
    }

    @Test fun scanGroupsProbesEachGroupThroughItsOwnNetworkAndReportsTheInterface() {
        val groups = Discovery.candidatesFor(listOf(hotspot, wifi), policy, "wlan1", null, pairedOnWifi = true)
        val factoryOf = mapOf(hotspot to TaggingFactory("hotspot"), wifi to TaggingFactory("wifi"))
        // Which network's factory made the socket for each probed host.
        val viaHotspot = Collections.synchronizedSet(HashSet<Ipv4>())
        val viaWifi = Collections.synchronizedSet(HashSet<Ipv4>())
        val target = ip("10.42.0.99") // on the Wi-Fi
        val match = Discovery.scanGroups(groups, 8443, pin, socketFactoryFor = { factoryOf.getValue(it) }, probe = { h, _, _, _, f ->
            val socket = f!!.createSocket()
            when ((socket as TaggedSocket).tag) {
                "hotspot" -> viaHotspot += h
                "wifi" -> viaWifi += h
            }
            socket.close()
            h == target
        })
        assertEquals(ScanMatch(target, wifi), match)
        assertTrue(viaHotspot.isNotEmpty())
        assertTrue("hotspot hosts went through the hotspot's factory only", viaHotspot.all { hotspot.subnet.contains(it) })
        assertTrue("Wi-Fi hosts went through the Wi-Fi Network's factory only", viaWifi.all { wifi.subnet.contains(it) })
        assertTrue(target in viaWifi)
        // A null factory means the default one.
        val onHotspot = Discovery.scanGroups(groups, 8443, pin, probe = { h, _, _, _, f -> f!!.createSocket().close(); h == ip("192.168.43.20") })
        assertEquals(ScanMatch(ip("192.168.43.20"), hotspot), onHotspot)
        assertNull(Discovery.scanGroups(emptyList(), 8443, pin, probe = { _, _, _, _, _ -> true }))
    }

    @Test fun cancellingClosesTheSocketsOfProbesInFlight() {
        // A "server" that accepts TCP connections but never answers the TLS handshake: without
        // the cancellation closing the socket, each real probe would wait for its 2 s handshake timeout.
        java.net.ServerSocket(0, 50, InetAddress.getByName("127.0.0.1")).use { silent ->
            val cancel = ScanCancellation()
            val started = java.util.concurrent.CountDownLatch(2)
            val finishedAt = Collections.synchronizedList(ArrayList<Long>())
            val scanThread = Thread {
                Discovery.scan(listOf(ip("127.0.0.1"), ip("127.0.0.1")), silent.localPort, pin, parallelism = 2, cancel = cancel,
                    probe = { h, port, p, timeout, f ->
                        started.countDown()
                        val r = PinnedTls.probe(h, port, p, timeout, f)
                        finishedAt += System.nanoTime()
                        r
                    })
            }
            scanThread.start()
            assertTrue(started.await(5, java.util.concurrent.TimeUnit.SECONDS))
            Thread.sleep(150) // both probes are now waiting in the TLS handshake
            val cancelledAt = System.nanoTime()
            cancel.cancel()
            val deadline = System.nanoTime() + 1_500_000_000L
            while (finishedAt.size < 2 && System.nanoTime() < deadline) Thread.sleep(5)
            assertEquals("both probes ended", 2, finishedAt.size)
            val slowestMs = finishedAt.maxOf { (it - cancelledAt) / 1_000_000 }
            assertTrue("probes ended $slowestMs ms after cancel", slowestMs < 500)
            scanThread.join(2_000)
            // After cancelling, no new probe socket can be opened.
            assertNull(Discovery.scan(listOf(ip("127.0.0.1")), silent.localPort, pin, cancel = cancel))
        }
    }

    // ------------------------------------------------------------ scan (real TLS probes on loopback)

    @Test fun scanFindsTheRealServerAmongLoopbackCandidates() {
        TestCerts.httpsServer(TestCerts.laptop, "127.0.0.7").use { laptop ->
            val port = laptop.port
            // A decoy with ANOTHER certificate on the same port must not be chosen.
            val decoy = mockwebserver3.MockWebServer()
            decoy.useHttps(TestCerts.serverCertificates(TestCerts.other).sslSocketFactory())
            decoy.start(InetAddress.getByName("127.0.0.3"), port)
            decoy.use {
                val candidates = (1..20).map { ip("127.0.0.$it") }
                val found = Discovery.scan(candidates, port, pin, socketFactory = null)
                assertEquals(ip("127.0.0.7"), found)
                assertNull(Discovery.scan(candidates - ip("127.0.0.7"), port, pin))
            }
        }
    }
}
