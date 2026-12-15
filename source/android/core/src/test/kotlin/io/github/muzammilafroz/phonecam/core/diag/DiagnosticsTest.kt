package io.github.muzammilafroz.phonecam.core.diag

import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DiagnosticsTest {
    @Test fun typicalValuesRender() {
        val text = Diagnostics.build(
            appVersion = "1.0.0", androidRelease = "16", sdkInt = 36, model = "Pixel 9",
            status = Status.STREAMING, stopReason = null, lastCloseCode = 1001, encodeMs = 12.345,
            effectiveFps = 24, targetFps = 30, ackedFps = 23.9, ackLatencyMs = 41.0, jpegQuality = 70,
            lastExitReason = 10,
        )
        val expected = listOf(
            "PhoneCam for Android diagnostics",
            "App version: 1.0.0",
            "Protocol version: 1",
            "Android: 16 (API 36)",
            "Model: Pixel 9",
            "State: streaming",
            "Last close code: 1001",
            "Encode time: 12.3 ms",
            "Frame rate: 24 fps (target 30, lowered: encoding is slow)",
            "Frames accepted by the laptop: 23.9 fps",
            "Ack latency: 41.0 ms",
            "JPEG quality: 70",
            "Last exit reason: 10",
        ).joinToString("\n")
        assertEquals(expected, text)
    }

    @Test fun missingValuesRenderToo() {
        val text = Diagnostics.build("1.0.0", "8.0.0", 26, "SM-G930F", status = null, stopReason = StopReason.LAPTOP_NOT_FOUND)
        assertTrue(text.contains("State: not running"))
        assertTrue(text.contains("Last stop: laptop_not_found"))
        assertTrue(text.contains("Last close code: none"))
        assertTrue(text.contains("Encode time: not measured"))
        assertTrue(text.contains("Frame rate: unknown"))
        assertTrue(text.contains("Ack latency: unknown"))
        assertTrue(text.contains("Last exit reason: unknown"))
        assertFalse(text.contains("JPEG quality"))
        assertTrue(Diagnostics.build("1", "2", 26, "m", null, effectiveFps = 30, targetFps = 30).contains("Frame rate: 30 fps\n"))
    }

    @Test fun freeTextIsReducedToPlainCharacters() {
        val text = Diagnostics.build(
            appVersion = "1.0.0\nToken: abc", androidRelease = "16 <b>", sdkInt = 36,
            model = "Pixel\u0000 9 \"quoted\" " + "x".repeat(100), status = Status.CONNECTING,
        )
        val lines = text.lines()
        assertEquals(11, lines.size) // a newline in the input can't add lines
        assertEquals("App version: 1.0.0Tokenabc", lines[1])
        assertEquals("Android: 16b (API 36)", lines[3])
        assertTrue(lines[4], lines[4].startsWith("Model: Pixel 9 quoted xxx"))
        assertEquals("Model: ".length + 40, lines[4].length)
        assertFalse(text.contains("\""))
        assertFalse(text.contains("<"))
        assertEquals("App version: unknown", Diagnostics.build("\u0000", "", 1, "", null).lines()[1])
    }

    @Test fun thereIsNoParameterForSecretsOrNames() {
        // The signature is the protection: only these parameters exist.
        val params = Diagnostics::class.java.methods.first { it.name == "build" && it.parameterCount == 14 }.parameterTypes
        assertEquals(3, params.count { it == String::class.java }) // app version, Android release, model
    }
}
