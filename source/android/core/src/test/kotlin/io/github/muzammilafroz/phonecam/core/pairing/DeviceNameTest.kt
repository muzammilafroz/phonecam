package io.github.muzammilafroz.phonecam.core.pairing

import java.text.Normalizer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class DeviceNameTest {
    @Test fun usesTheUserSetName() {
        assertEquals("Kitchen phone (app)", DeviceName.forLaptop("Kitchen phone", "samsung", "SM-G991B"))
        assertEquals("My phone (app)", DeviceName.forLaptop("  My\tphone \n", "x", "y"))
    }

    @Test fun fallsBackToManufacturerAndModel() {
        assertEquals("Google Pixel 9 (app)", DeviceName.forLaptop(null, "Google", "Pixel 9"))
        assertEquals("samsung SM-G991B (app)", DeviceName.forLaptop("   ", "samsung", "SM-G991B"))
        // No "Samsung Samsung ..." when the model already starts with the maker.
        assertEquals("Samsung Galaxy S24 (app)", DeviceName.forLaptop(null, "samsung", "Samsung Galaxy S24"))
        assertEquals("OnePlus 12 (app)", DeviceName.forLaptop(null, "", "OnePlus 12"))
        assertEquals("Nokia (app)", DeviceName.forLaptop(null, "Nokia", ""))
        assertEquals("Android phone (app)", DeviceName.forLaptop("\u0000", " ", ""))
    }

    @Test fun dropsControlCharsAndCutsTo54() {
        assertEquals("ab (app)", DeviceName.forLaptop("a\u0001b", "", ""))
        val long = "x".repeat(80)
        val out = DeviceName.forLaptop(long, "", "")
        assertEquals("x".repeat(54) + " (app)", out)
        assertEquals(60, out.length)
        // Cut never ends with a space before the suffix.
        assertEquals("a".repeat(53) + " (app)", DeviceName.forLaptop("a".repeat(53) + " bbbb", "", ""))
    }

    @Test fun neverSplitsASurrogatePair() {
        val emoji = "📷" // camera emoji: 2 UTF-16 units, 1 code point
        val name = "a".repeat(53) + emoji + "zzz"
        val out = DeviceName.forLaptop(name, "", "")
        assertEquals("a".repeat(53) + emoji + " (app)", out)
        val name2 = emoji.repeat(60)
        val out2 = DeviceName.forLaptop(name2, "", "")
        assertEquals(emoji.repeat(54) + " (app)", out2)
        assertTrue(out2.codePoints().allMatch { !Character.isSurrogate(it.toChar()) || it > 0xFFFF })
    }

    @Test fun normalisesToNfcBeforeCutting() {
        // U+0958 (Devanagari QA) is a composition exclusion: NFC makes it two code points
        // (U+0915 U+093C). The laptop normalises to NFC and then cuts at 60, so counting the
        // precomposed form would cost the name its " (app)" there.
        val qa = "\u0958"
        val nfcQa = "\u0915\u093C"
        val out = DeviceName.forLaptop(qa.repeat(60), "", "")
        assertEquals(nfcQa.repeat(27) + " (app)", out)
        assertEquals(60, out.codePointCount(0, out.length))
        // Composing shortens: "e" + combining acute becomes one "e with acute" (U+00E9).
        assertEquals("Caf\u00E9 (app)", DeviceName.forLaptop("Cafe\u0301", "", ""))
        // The maker and model are normalised too.
        assertEquals("\u00C5 Phone (app)", DeviceName.forLaptop(null, "A\u030A", "Phone"))

        // Whatever the input, the laptop's NFC leaves the name as it is, so its 60-character
        // cut can't reach the suffix. (U+FB1D and U+0344 also grow under NFC; U+2126 and U+212B
        // are singletons; the zero-width space between "e" and the accent is dropped first.)
        val inputs = listOf(
            qa.repeat(60), "a" + qa.repeat(60), "\uFB1D".repeat(70), "\u0344".repeat(70),
            "\u2126\u212B".repeat(40), "e\u200B\u0301".repeat(30), "x".repeat(80),
        )
        for (input in inputs) {
            val name = DeviceName.forLaptop(input, "", "")
            assertTrue(name, Normalizer.isNormalized(name, Normalizer.Form.NFC))
            assertTrue(name, name.codePointCount(0, name.length) <= 60)
            assertTrue(name, name.endsWith(DeviceName.APP_SUFFIX))
        }
    }

    @Test fun userAgent() {
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", DeviceName.userAgent("1.0.0", "16", "Pixel 9"))
        assertEquals("PhoneCam-Android/1.0.0 (Android 8.0.0; SM X)", DeviceName.userAgent("1.0.0", "8.0.0", "SM\r\nX"))
        // HTTP headers are ASCII only.
        val ua = DeviceName.userAgent("1.0.0", "15", "Café")
        assertEquals("PhoneCam-Android/1.0.0 (Android 15; Caf?)", ua)
        assertTrue(DeviceName.userAgent("1", "2", "m".repeat(500)).length <= DeviceName.MAX_USER_AGENT)
    }
}
