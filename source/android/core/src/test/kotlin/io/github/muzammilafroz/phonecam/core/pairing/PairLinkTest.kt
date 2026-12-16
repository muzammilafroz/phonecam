package io.github.muzammilafroz.phonecam.core.pairing

import io.github.muzammilafroz.phonecam.core.ip
import io.github.muzammilafroz.phonecam.core.net.AddressRefusal
import io.github.muzammilafroz.phonecam.core.net.LocalInterface
import io.github.muzammilafroz.phonecam.core.net.ProductionAddressPolicy
import io.github.muzammilafroz.phonecam.core.net.TestAddressPolicy
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class PairLinkTest {
    private val fpBytes = ByteArray(32) { (it + 1).toByte() }
    private val fp = Fingerprint.ofBytes(fpBytes)
    private val f = fp.toBase64Url()
    private val code = "Abc_def-0123456789xyz1" // 22 chars, like secrets.token_urlsafe(16)
    private val hotspot = LocalInterface("wlan1", ip("192.168.43.1"), 24)
    private val wifi = LocalInterface("wlan0", ip("10.42.0.17"), 24, isWifi = true)
    private val cellular = LocalInterface("rmnet_data0", ip("10.200.0.9"), 24, isCellularOrVpn = true)
    private val interfaces = listOf(hotspot, wifi, cellular)
    private val policy = ProductionAddressPolicy()

    private fun link(h: String = "192.168.43.5", p: String = "8443", c: String = code, fp: String = f) =
        "phonecam://pair?h=$h&p=$p&c=$c&f=$fp"

    private fun parse(text: String) = PairLink.parse(text, policy, interfaces)

    private fun valid(text: String): PairLink = when (val r = parse(text)) {
        is PairLink.Result.Valid -> r.link
        is PairLink.Result.Rejected -> {
            fail("expected valid, got $r for a test link")
            throw AssertionError()
        }
    }

    private fun assertRejected(error: PairLink.Error, text: String, refusal: AddressRefusal? = null) {
        val r = parse(text)
        assertTrue("expected rejection $error, got $r", r is PairLink.Result.Rejected)
        r as PairLink.Result.Rejected
        assertEquals(error, r.error)
        if (refusal != null) assertEquals(refusal, r.addressRefusal)
    }

    @Test fun acceptsAGoodLink() {
        val l = valid(link())
        assertEquals(ip("192.168.43.5"), l.host)
        assertEquals(8443, l.port)
        assertEquals(code, l.code)
        assertTrue(l.fingerprint.matches(fp))
        assertEquals("wlan1", l.interfaceName)
        assertEquals(hotspot, l.iface)
    }

    @Test fun toStringNeverContainsTheCode() {
        val l = valid(link())
        assertFalse(l.toString().contains(code))
        assertFalse(parse(link()).toString().contains(code))
    }

    @Test fun acceptsVariants() {
        assertEquals(ip("10.42.0.99"), valid(link(h = "10.42.0.99")).host) // same-Wi-Fi mode
        assertEquals("wlan0", valid(link(h = "10.42.0.99")).interfaceName)
        valid("PHONECAM://PAIR?h=192.168.43.5&p=8443&c=$code&f=$f") // scheme and host in any case
        valid("phonecam://pair/?h=192.168.43.5&p=8443&c=$code&f=$f") // empty path or "/"
        valid("phonecam://pair?f=$f&c=$code&p=8443&h=192.168.43.5") // any order
        valid(link() + "&x=1&utm=y&x=2") // unknown (even repeated) parameters are ignored
        valid(link() + "#fragment") // a fragment is ignored
        valid("phonecam://pair?h=192%2E168.43.5&p=%38443&c=$code&f=$f") // percent-decoding
        valid(link(fp = fp.toColonHex())) // 32 hex pairs with colons
        valid(link(fp = fp.toColonHex().replace(":", "%3A"))) // ...percent-encoded
        valid(link(fp = fp.toColonHex().replace(":", "").lowercase())) // 64 hex digits
        assertEquals(1, valid(link(p = "1")).port)
        assertEquals(65535, valid(link(p = "65535")).port)
        valid(link(c = "abcdEFGH")) // 8 chars
        valid(link(c = "a".repeat(128)))
    }

    @Test fun rejectsMalformedLinks() {
        assertRejected(PairLink.Error.MALFORMED, link().replace("phonecam://", "https://"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("phonecam://", "phonecam:"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("phonecam://", "intent://"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("//pair", "//other"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("//pair", "//pair/x"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("//pair", "//pair:80"))
        assertRejected(PairLink.Error.MALFORMED, link().replace("//pair", "//user@pair"))
        assertRejected(PairLink.Error.MALFORMED, link() + " ")
        assertRejected(PairLink.Error.MALFORMED, link().replace("&p=", "&p=\n"))
        assertRejected(PairLink.Error.MALFORMED, link() + "&x=é")
        assertRejected(PairLink.Error.MALFORMED, link() + "&x=%zz")
        assertRejected(PairLink.Error.MALFORMED, link() + "&x=%4")
        assertRejected(PairLink.Error.MALFORMED, link() + "&x=%C3%28") // invalid UTF-8
        assertRejected(PairLink.Error.MALFORMED, link() + "&pad=" + "a".repeat(PairLink.MAX_LINK_CHARS))
        assertRejected(PairLink.Error.MALFORMED, "")
    }

    @Test fun rejectsMissingAndDuplicateParameters() {
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?p=8443&c=$code&f=$f")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?h=192.168.43.5&c=$code&f=$f")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?h=192.168.43.5&p=8443&f=$f")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?h=192.168.43.5&p=8443&c=$code")
        assertRejected(PairLink.Error.MISSING_PARAMETER, "phonecam://pair?H=192.168.43.5&p=8443&c=$code&f=$f")
        assertRejected(PairLink.Error.DUPLICATE_PARAMETER, link() + "&h=192.168.43.6")
        assertRejected(PairLink.Error.DUPLICATE_PARAMETER, link() + "&p=8443")
        assertRejected(PairLink.Error.DUPLICATE_PARAMETER, link() + "&c=$code")
        assertRejected(PairLink.Error.DUPLICATE_PARAMETER, link() + "&f=$f")
        assertRejected(PairLink.Error.DUPLICATE_PARAMETER, link() + "&%68=192.168.43.5") // "h", encoded
    }

    @Test fun rejectsHostnamesAndIpv6() {
        for (h in listOf("laptop", "laptop.local", "localhost", "example.com", "[::1]", "::1", "fe80::1",
            "%5B%3A%3A1%5D", "192.168.43", "192.168.43.5.1", "0300.0250.43.5", "192.168.043.5", "")) {
            assertRejected(PairLink.Error.HOST_NOT_IPV4, link(h = h))
        }
    }

    @Test fun rejectsPublicLoopbackAndOutsideHosts() {
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "198.51.100.7"), AddressRefusal.PUBLIC)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "203.0.113.9"), AddressRefusal.PUBLIC)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "127.0.0.1"), AddressRefusal.LOOPBACK)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "169.254.0.5"), AddressRefusal.LINK_LOCAL)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "192.168.44.5"), AddressRefusal.NOT_ON_ALLOWED_INTERFACE)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "172.16.0.5"), AddressRefusal.NOT_ON_ALLOWED_INTERFACE)
        // Next to the carrier address on the mobile-data interface: never.
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "10.200.0.10"), AddressRefusal.CARRIER_OR_VPN_NETWORK)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "192.168.43.1"), AddressRefusal.OWN_ADDRESS)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "192.168.43.255"), AddressRefusal.BROADCAST_OR_RESERVED)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "224.0.0.1"), AddressRefusal.MULTICAST)
        assertRejected(PairLink.Error.NOT_ON_HOTSPOT, link(h = "0.0.0.0"), AddressRefusal.UNSPECIFIED)
        // No allowed interface at all (hotspot off).
        val r = PairLink.parse(link(), policy, listOf(cellular))
        assertEquals(PairLink.Result.Rejected(PairLink.Error.NOT_ON_HOTSPOT, AddressRefusal.NOT_ON_ALLOWED_INTERFACE), r)
    }

    @Test fun rejectsBadPorts() {
        for (p in listOf("0", "65536", "99999", "-1", "+8443", "08443", "8443a", "", "84%2043", "1e3", "0x20FB", "123456")) {
            assertRejected(PairLink.Error.BAD_PORT, link(p = p))
        }
    }

    @Test fun rejectsBadCodes() {
        for (c in listOf("", "short", "abcdefg", "a".repeat(129), "abc+defghij", "abc.defghij", "abc%20defghij",
            "abcdefgh%00", "abc/defghij", "%C3%A9bcdefghi")) {
            assertRejected(PairLink.Error.BAD_CODE, link(c = c))
        }
    }

    @Test fun rejectsBadFingerprints() {
        for (bad in listOf("", "abc", f.dropLast(1), "$f=", f + "A", "+" + f.drop(1), fp.toColonHex().dropLast(3),
            fp.toColonHex().replace(':', '-'), "AB:CD")) {
            assertRejected(PairLink.Error.BAD_FINGERPRINT, link(fp = bad))
        }
        // A '+' in the query stays a '+' (it is not turned into a space), so it fails as base64url.
        assertRejected(PairLink.Error.BAD_FINGERPRINT, link(fp = "+" + f.drop(1)))
    }

    @Test fun formatErrorsComeBeforeTheHotspotCheck() {
        assertRejected(PairLink.Error.BAD_CODE, link(h = "198.51.100.7", c = "bad"))
    }

    @Test fun testPolicyAllowsLoopbackLinks() {
        val r = PairLink.parse(link(h = "127.0.0.1"), TestAddressPolicy(), emptyList())
        assertTrue(r is PairLink.Result.Valid)
        assertNull((r as PairLink.Result.Valid).link.interfaceName)
    }

    @Test fun pairingPlan() {
        val l = valid(link())
        assertEquals(PairingPlan.NEW_PAIRING, PairingPlan.of(l, null, hasStoredToken = false))
        assertEquals(PairingPlan.NEW_PAIRING, PairingPlan.of(l, fp, hasStoredToken = false))
        assertEquals(PairingPlan.ALREADY_PAIRED, PairingPlan.of(l, Fingerprint.ofBytes(fpBytes.copyOf()), hasStoredToken = true))
        assertEquals(PairingPlan.REPLACES_CURRENT_LAPTOP, PairingPlan.of(l, Fingerprint.ofBytes(ByteArray(32)), hasStoredToken = true))
        assertEquals(PairingPlan.REPLACES_CURRENT_LAPTOP, PairingPlan.of(l, null, hasStoredToken = true))
    }
}
