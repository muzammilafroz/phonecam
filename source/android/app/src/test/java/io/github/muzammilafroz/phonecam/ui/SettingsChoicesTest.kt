package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.stream.QualityPreset
import io.github.muzammilafroz.phonecam.storage.CameraFacing
import io.github.muzammilafroz.phonecam.storage.Framing
import io.github.muzammilafroz.phonecam.storage.RotationSetting
import io.github.muzammilafroz.phonecam.storage.StreamSettings
import org.junit.Assert.assertEquals
import org.junit.Assert.assertSame
import org.junit.Test

class SettingsChoicesTest {
    private val fields = SettingsChoices.Field.entries

    @Test
    fun everyPositionRoundTrips() {
        for (field in fields) {
            for (position in SettingsChoices.labels(field).indices) {
                val chosen = SettingsChoices.withChoice(StreamSettings(), field, position)
                assertEquals("$field position $position", position, SettingsChoices.position(chosen, field))
            }
        }
    }

    @Test
    fun everyChoiceHasItsOwnLabel() {
        val all = fields.flatMap { SettingsChoices.labels(it) }
        assertEquals("labels are not shared between choices", all.size, all.toSet().size)
        assertEquals(5, SettingsChoices.labels(SettingsChoices.Field.ROTATION).size)
        assertEquals(StreamSettings.FRAME_RATE_CHOICES.size + 1, SettingsChoices.labels(SettingsChoices.Field.FRAME_RATE).size)
        assertEquals(QualityPreset.entries.size, SettingsChoices.labels(SettingsChoices.Field.QUALITY).size)
    }

    @Test
    fun theDefaultsAreWhatTheBriefSays() {
        val d = StreamSettings()
        // Back camera, Auto rotation, Fit, Balanced, "Same as the laptop" (brief 5.5, 5.6).
        assertEquals(R.string.setting_camera_back, label(d, SettingsChoices.Field.CAMERA))
        assertEquals(R.string.setting_rotation_auto, label(d, SettingsChoices.Field.ROTATION))
        assertEquals(R.string.setting_framing_fit, label(d, SettingsChoices.Field.FRAMING))
        assertEquals(R.string.setting_quality_balanced, label(d, SettingsChoices.Field.QUALITY))
        assertEquals(R.string.setting_fps_same, label(d, SettingsChoices.Field.FRAME_RATE))
    }

    @Test
    fun positionsMapToTheRightValues() {
        val s = StreamSettings()
        assertEquals(CameraFacing.FRONT, SettingsChoices.withChoice(s, SettingsChoices.Field.CAMERA, 1).camera)
        assertEquals(RotationSetting.DEG_270, SettingsChoices.withChoice(s, SettingsChoices.Field.ROTATION, 4).rotation)
        assertEquals(RotationSetting.DEG_0, SettingsChoices.withChoice(s, SettingsChoices.Field.ROTATION, 1).rotation)
        assertEquals(Framing.FILL, SettingsChoices.withChoice(s, SettingsChoices.Field.FRAMING, 1).framing)
        assertEquals(QualityPreset.SAVER, SettingsChoices.withChoice(s, SettingsChoices.Field.QUALITY, 0).quality)
        assertEquals(QualityPreset.BEST, SettingsChoices.withChoice(s, SettingsChoices.Field.QUALITY, 2).quality)
        assertEquals(null, SettingsChoices.withChoice(s.copy(frameRate = 24), SettingsChoices.Field.FRAME_RATE, 0).frameRate)
        assertEquals(15, SettingsChoices.withChoice(s, SettingsChoices.Field.FRAME_RATE, 1).frameRate)
        assertEquals(30, SettingsChoices.withChoice(s, SettingsChoices.Field.FRAME_RATE, 3).frameRate)
    }

    @Test
    fun aChoiceChangesOnlyItsOwnSetting() {
        val s = StreamSettings(flip = true, zoom = 0.4f, startOnOpenChoice = false, frameRate = 24)
        val changed = SettingsChoices.withChoice(s, SettingsChoices.Field.QUALITY, 2)
        assertEquals(s.copy(quality = QualityPreset.BEST), changed)
    }

    @Test
    fun outOfRangePositionsChangeNothing() {
        val s = StreamSettings(camera = CameraFacing.FRONT)
        for (field in fields) {
            assertSame(s, SettingsChoices.withChoice(s, field, -1)) // AdapterView.INVALID_POSITION
            assertSame(s, SettingsChoices.withChoice(s, field, SettingsChoices.labels(field).size))
        }
    }

    @Test
    fun zoomSliderMapping() {
        assertEquals(0, SettingsChoices.zoomToProgress(0f))
        assertEquals(SettingsChoices.ZOOM_STEPS, SettingsChoices.zoomToProgress(1f))
        assertEquals(50, SettingsChoices.zoomToProgress(0.5f))
        assertEquals(0, SettingsChoices.zoomToProgress(Float.NaN))
        assertEquals(SettingsChoices.ZOOM_STEPS, SettingsChoices.zoomToProgress(7f))
        assertEquals(0f, SettingsChoices.progressToZoom(-3), 0f)
        assertEquals(1f, SettingsChoices.progressToZoom(500), 0f)
        for (p in 0..SettingsChoices.ZOOM_STEPS) assertEquals(p, SettingsChoices.zoomToProgress(SettingsChoices.progressToZoom(p)))
    }

    private fun label(settings: StreamSettings, field: SettingsChoices.Field): Int =
        SettingsChoices.labels(field)[SettingsChoices.position(settings, field)]
}
