package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.service.StreamStats
import io.github.muzammilafroz.phonecam.service.StreamUiState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class UiTextTest {
    private val pin = Fingerprint.ofBytes(ByteArray(32) { (it * 7 + 1).toByte() })

    @Test
    fun shortFingerprintIsTheFirstAndLastFourBytes() {
        val hex = pin.toColonHex().split(":")
        val expected = hex.take(4).joinToString(":") + "…" + hex.takeLast(4).joinToString(":")
        assertEquals(expected, UiText.shortFingerprint(pin))
        assertEquals("01:08:0F:16…C5:CC:D3:DA", UiText.shortFingerprint(pin))
        // Never the whole value.
        assertFalse(UiText.shortFingerprint(pin).contains(hex[10]))
    }

    @Test
    fun previewSampleSize() {
        assertEquals(1, UiText.previewSampleSize(640, 360, 1080, 720))
        assertEquals(2, UiText.previewSampleSize(1280, 720, 600, 300))
        assertEquals(2, UiText.previewSampleSize(1280, 720, 328, 240))
        assertEquals(4, UiText.previewSampleSize(1920, 1080, 400, 200))
        // Portrait frames: the height limit decides.
        assertEquals(2, UiText.previewSampleSize(720, 1280, 1000, 600))
        // Nonsense sizes decode at full size instead of failing.
        assertEquals(1, UiText.previewSampleSize(0, 0, 640, 360))
        assertEquals(1, UiText.previewSampleSize(1280, 720, 0, 0))
        assertEquals(64, UiText.previewSampleSize(4096 * 64, 4096 * 64, 1, 1))
    }

    @Test
    fun diagnosticsCarryNumbersButNoNamesAddressesOrSecrets() {
        val state = StreamUiState(
            running = true,
            status = Status.STREAMING,
            laptopName = "Study laptop",
            lastCloseCode = 4409,
            cameraLabel = "Back camera",
            stats = StreamStats(ackedFps = 27.6, effectiveFps = 28, targetFps = 30, jpegQuality = 70, encodeMs = 12.25, ackLatencyMs = 48.0),
        )
        val text = UiText.diagnostics("1.0.0", "16", 36, "Pixel 9", state, StopReason.REPLACED, 10)
        assertTrue(text, text.contains("App version: 1.0.0"))
        assertTrue(text, text.contains("Android: 16 (API 36)"))
        assertTrue(text, text.contains("State: streaming"))
        assertTrue(text, text.contains("Last close code: 4409"))
        assertTrue(text, text.contains("Encode time: 12.3 ms") || text.contains("Encode time: 12.2 ms"))
        assertTrue(text, text.contains("28 fps (target 30"))
        assertTrue(text, text.contains("Ack latency: 48.0 ms"))
        assertTrue(text, text.contains("JPEG quality: 70"))
        assertTrue(text, text.contains("Last exit reason: 10"))
        // While running, the stored reason of an older session isn't reported.
        assertFalse(text, text.contains("Last stop"))
        assertFalse(text, text.contains("Study laptop"))
        assertFalse(text, text.contains(pin.short()))
    }

    @Test
    fun diagnosticsAfterASessionEnded() {
        val ended = StreamUiState(running = false, status = Status.REPLACED, stopReason = StopReason.REPLACED, lastCloseCode = 4409)
        val text = UiText.diagnostics("1.0.0", "14", 34, "SM-A546B", ended, null, null)
        assertTrue(text, text.contains("State: not running"))
        assertTrue(text, text.contains("Last stop: replaced"))
        assertTrue(text, text.contains("Last exit reason: unknown"))

        val fresh = UiText.diagnostics("1.0.0", "8.0.0", 26, "Moto", StreamUiState.IDLE, StopReason.LAPTOP_NOT_FOUND, null)
        assertTrue(fresh, fresh.contains("Last stop: laptop_not_found"))
        assertTrue(fresh, fresh.contains("Last close code: none"))
    }
}
