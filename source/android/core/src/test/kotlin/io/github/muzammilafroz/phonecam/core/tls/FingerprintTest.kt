package io.github.muzammilafroz.phonecam.core.tls

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.MessageDigest
import java.util.Base64

class FingerprintTest {
    private val bytes = ByteArray(32) { (it * 7 + 0xA0).toByte() }
    private val b64 = Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)
    private val hex = bytes.joinToString("") { "%02x".format(it.toInt() and 0xFF) }
    private val colon = bytes.joinToString(":") { "%02X".format(it.toInt() and 0xFF) }

    @Test fun parsesAllThreeFormats() {
        val fromB64 = Fingerprint.parse(b64)
        val fromHex = Fingerprint.parse(hex)
        val fromHexUpper = Fingerprint.parse(hex.uppercase())
        val fromColon = Fingerprint.parse(colon)
        val fromColonLower = Fingerprint.parse(colon.lowercase())
        assertNotNull(fromB64)
        assertEquals(43, b64.length)
        for (fp in listOf(fromHex, fromHexUpper, fromColon, fromColonLower)) {
            assertNotNull(fp)
            assertTrue(fromB64!!.matches(fp!!))
            assertEquals(fromB64, fp)
        }
        assertTrue(fromB64!!.toBytes().contentEquals(bytes))
    }

    @Test fun formatsBackOut() {
        val fp = Fingerprint.ofBytes(bytes)
        assertEquals(b64, fp.toBase64Url())
        assertEquals(colon, fp.toColonHex())
        assertEquals(colon.substring(0, 11) + "…" + colon.substring(colon.length - 11), fp.short())
        assertEquals("Fingerprint(${fp.short()})", fp.toString())
        assertFalse(fp.toString().contains(fp.toColonHex()))
    }

    @Test fun refusesBadInput() {
        val bad = listOf(
            "", b64.dropLast(1), "$b64=", b64 + "A", "$b64==",
            b64.replaceFirstChar { if (it == '+') 'A' else '+' }, // '+' is standard base64, not base64url
            b64.substring(0, 42) + "/",
            hex.dropLast(2), hex + "00", hex.replaceRange(0, 1, "g"),
            colon.replace(':', '-'), "$colon:", ":$colon", colon.replaceFirst(":", "::").dropLast(1),
            colon.replaceFirst(":", ""), // 31 colons, 64 digits: neither form
            " $hex", "$hex ",
        )
        for (b in bad) assertNull("should refuse '$b'", Fingerprint.parse(b))
    }

    @Test fun refusesNonCanonicalBase64() {
        // 43 chars carry 258 bits; the last 2 must be zero. Flip one of them.
        val last = b64.last()
        val alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        val idx = alphabet.indexOf(last)
        val altered = b64.dropLast(1) + alphabet[idx xor 1]
        assertNull(Fingerprint.parse(altered))
    }

    @Test fun ofDerIsSha256AndMatchesCertificate() {
        val der = "not really a certificate".toByteArray()
        val fp = Fingerprint.of(der)
        assertTrue(fp.toBytes().contentEquals(MessageDigest.getInstance("SHA-256").digest(der)))
        assertTrue(fp.matchesCertificate(der))
        assertFalse(fp.matchesCertificate("other".toByteArray()))
        assertFalse(fp.matches(Fingerprint.ofBytes(bytes)))
    }

    @Test(expected = IllegalArgumentException::class)
    fun ofBytesNeeds32Bytes() {
        Fingerprint.ofBytes(ByteArray(31))
    }

    @Test fun toBytesIsADefensiveCopy() {
        val fp = Fingerprint.ofBytes(bytes)
        fp.toBytes()[0] = 0
        assertTrue(fp.toBytes().contentEquals(bytes))
    }
}
