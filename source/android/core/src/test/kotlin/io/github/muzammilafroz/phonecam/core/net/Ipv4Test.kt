package io.github.muzammilafroz.phonecam.core.net

import io.github.muzammilafroz.phonecam.core.ip
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress

class Ipv4Test {
    @Test fun parsesStrictDottedQuads() {
        for (good in listOf("0.0.0.0", "10.42.0.1", "192.168.43.5", "255.255.255.255", "100.64.0.1", "127.0.0.1")) {
            val parsed = Ipv4.parse(good)
            assertNotNull(good, parsed)
            assertEquals(good, parsed.toString())
        }
        assertEquals(0x0A2A0001, ip("10.42.0.1").bits)
        assertEquals(0xC0A82B05L, ip("192.168.43.5").unsigned)
    }

    @Test fun refusesEverythingElse() {
        val bad = listOf(
            "", "1.2.3", "1.2.3.4.5", "256.1.1.1", "1.2.3.256", "01.2.3.4", "1.2.3.04", "1.2.3.00",
            " 1.2.3.4", "1.2.3.4 ", "1.2.3.4\n", "1..3.4", ".1.2.3", "1.2.3.", "+1.2.3.4", "-1.2.3.4",
            "1.2.3.4a", "a.b.c.d", "localhost", "laptop.local", "::1", "[::1]", "fe80::1", "::ffff:1.2.3.4",
            "1.2.3.4:8443", "0x7f.0.0.1", "1234.1.1.1", "1.2.3.4/24", "١.2.3.4", "1.2.3.４",
        )
        for (b in bad) assertNull("should refuse '$b'", Ipv4.parse(b))
    }

    @Test fun classifiesRanges() {
        for (p in listOf("10.0.0.1", "10.255.255.254", "172.16.0.1", "172.31.255.1", "192.168.0.1", "192.168.43.200", "100.64.0.1", "100.127.255.1")) {
            assertTrue(p, ip(p).isPrivate)
        }
        for (p in listOf("172.15.0.1", "172.32.0.1", "192.169.0.1", "100.63.255.255", "100.128.0.1", "198.51.100.7", "203.0.113.7", "127.0.0.1", "169.254.1.1")) {
            assertFalse(p, ip(p).isPrivate)
        }
        assertTrue(ip("127.0.0.1").isLoopback)
        assertTrue(ip("127.255.0.9").isLoopback)
        assertTrue(ip("169.254.10.1").isLinkLocal)
        assertTrue(ip("224.0.0.251").isMulticast)
        assertTrue(ip("255.255.255.255").isReserved)
        assertTrue(ip("0.0.0.0").isUnspecified)
    }

    @Test fun bytesAndInetAddressRoundTrip() {
        val a = ip("192.168.43.5")
        assertEquals(a, Ipv4.ofBytes(a.toBytes()))
        assertEquals(a, Ipv4.of(a.toInetAddress()))
        assertEquals("/192.168.43.5", a.toInetAddress().toString()) // no host name, no DNS lookup
        assertNull(Ipv4.ofBytes(ByteArray(3)))
        assertNull(Ipv4.of(InetAddress.getByName("::1")))
        assertEquals(ip("10.0.0.2"), ip("10.0.0.1") + 1)
        assertTrue(ip("10.0.0.2") > ip("10.0.0.1"))
        assertTrue(ip("203.0.113.1") > ip("10.0.0.1")) // unsigned compare
    }

    @Test fun subnets() {
        val s = Subnet.of(ip("192.168.43.77"), 24)
        assertEquals(ip("192.168.43.0"), s.network)
        assertEquals(ip("192.168.43.255"), s.broadcast)
        assertTrue(s.contains(ip("192.168.43.1")))
        assertFalse(s.contains(ip("192.168.44.1")))
        assertEquals(256L, s.size)
        assertTrue(s.isNetworkOrBroadcast(ip("192.168.43.0")))
        assertTrue(s.isNetworkOrBroadcast(ip("192.168.43.255")))
        assertFalse(s.isNetworkOrBroadcast(ip("192.168.43.1")))
        val small = Subnet.of(ip("10.42.0.5"), 28)
        assertEquals(ip("10.42.0.0"), small.network)
        assertEquals(ip("10.42.0.15"), small.broadcast)
        assertFalse(small.contains(ip("10.42.0.16")))
        assertFalse(Subnet.of(ip("10.0.0.1"), 31).isNetworkOrBroadcast(ip("10.0.0.0")))
        assertTrue(Subnet.of(ip("1.2.3.4"), 0).contains(ip("203.0.113.2")))
        assertEquals("10.42.0.0/28", small.toString())
        assertEquals(Subnet.of(ip("10.42.0.9"), 28), small)
    }
}
