package io.github.muzammilafroz.phonecam.core.pairing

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

    @Test fun userAgent() {
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", DeviceName.userAgent("1.0.0", "16", "Pixel 9"))
        assertEquals("PhoneCam-Android/1.0.0 (Android 8.0.0; SM X)", DeviceName.userAgent("1.0.0", "8.0.0", "SM\r\nX"))
        // HTTP headers are ASCII only.
        val ua = DeviceName.userAgent("1.0.0", "15", "Café")
        assertEquals("PhoneCam-Android/1.0.0 (Android 15; Caf?)", ua)
        assertTrue(DeviceName.userAgent("1", "2", "m".repeat(500)).length <= DeviceName.MAX_USER_AGENT)
    }
}
