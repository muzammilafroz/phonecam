package io.github.muzammilafroz.phonecam.storage

import io.github.muzammilafroz.phonecam.core.stream.QualityPreset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SettingsCodecTest {
    private fun roundTrip(settings: StreamSettings): StreamSettings {
        val stored = SettingsCodec.encode(settings).filterValues { it != null }
        return SettingsCodec.decode { stored[it] }
    }

    @Test
    fun defaultsWhenNothingIsStored() {
        assertEquals(StreamSettings(), SettingsCodec.decode { null })
        val d = StreamSettings()
        assertEquals(CameraFacing.BACK, d.camera)
        assertEquals(RotationSetting.AUTO, d.rotation)
        assertEquals(Framing.FIT, d.framing)
        assertFalse(d.flip)
        assertEquals(QualityPreset.BALANCED, d.quality)
        assertNull("same as the laptop", d.frameRate)
        assertEquals(0f, d.zoom)
    }

    @Test
    fun everySettingSurvivesStorage() {
        val s = StreamSettings(
            camera = CameraFacing.FRONT,
            rotation = RotationSetting.DEG_270,
            framing = Framing.FILL,
            flip = true,
            quality = QualityPreset.SAVER,
            frameRate = 24,
            startOnOpenChoice = false,
            zoom = 0.375f,
        )
        assertEquals(s, roundTrip(s))
        assertEquals(StreamSettings(), roundTrip(StreamSettings()))
    }

    @Test
    fun brokenValuesFallBackToDefaults() {
        val stored = mapOf(
            SettingsCodec.KEY_CAMERA to "SIDEWAYS",
            SettingsCodec.KEY_ROTATION to "45",
            SettingsCodec.KEY_FRAMING to "",
            SettingsCodec.KEY_FLIP to "yes",
            SettingsCodec.KEY_QUALITY to "ULTRA",
            SettingsCodec.KEY_FRAME_RATE to "60",
            SettingsCodec.KEY_START_ON_OPEN to "maybe",
            SettingsCodec.KEY_ZOOM to "NaN",
        )
        assertEquals(StreamSettings(), SettingsCodec.decode { stored[it] })
    }

    @Test
    fun zoomIsClampedAndFrameRateLimitedToTheChoices() {
        assertEquals(1f, SettingsCodec.decode { if (it == SettingsCodec.KEY_ZOOM) "7.5" else null }.zoom)
        assertEquals(0f, SettingsCodec.decode { if (it == SettingsCodec.KEY_ZOOM) "-1" else null }.zoom)
        assertNull(SettingsCodec.encode(StreamSettings(frameRate = 60))[SettingsCodec.KEY_FRAME_RATE])
        for (fps in StreamSettings.FRAME_RATE_CHOICES) assertEquals(fps, roundTrip(StreamSettings(frameRate = fps)).frameRate)
        assertEquals(0f, SettingsCodec.clampZoom(Float.NaN))
    }

    @Test
    fun encodedZoomDoesNotDependOnTheLocale() {
        val default = java.util.Locale.getDefault()
        try {
            java.util.Locale.setDefault(java.util.Locale.GERMANY) // decimal comma
            assertEquals("0.500", SettingsCodec.encode(StreamSettings(zoom = 0.5f))[SettingsCodec.KEY_ZOOM])
        } finally {
            java.util.Locale.setDefault(default)
        }
    }

    @Test
    fun startOnOpenIsOffUntilTheFirstStreamThenOnByDefault() {
        assertFalse(StreamSettings().startOnOpen(firstStreamDone = false))
        assertFalse("even if switched on before the first stream", StreamSettings(startOnOpenChoice = true).startOnOpen(false))
        assertTrue(StreamSettings().startOnOpen(firstStreamDone = true))
        assertFalse(StreamSettings(startOnOpenChoice = false).startOnOpen(true))
    }

    @Test
    fun otherCamera() {
        assertEquals(CameraFacing.FRONT, CameraFacing.BACK.other)
        assertEquals(CameraFacing.BACK, CameraFacing.FRONT.other)
    }
}
