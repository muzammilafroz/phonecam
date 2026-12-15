package io.github.muzammilafroz.phonecam.camera

import io.github.muzammilafroz.phonecam.camera.Rotations.ROTATION_0
import io.github.muzammilafroz.phonecam.camera.Rotations.ROTATION_180
import io.github.muzammilafroz.phonecam.camera.Rotations.ROTATION_270
import io.github.muzammilafroz.phonecam.camera.Rotations.ROTATION_90
import org.junit.Assert.assertEquals
import org.junit.Test

class RotationsTest {
    @Test
    fun surfaceRotationValuesMatchAndroid() {
        // android.view.Surface.ROTATION_0..270 are 0..3.
        assertEquals(listOf(0, 1, 2, 3), listOf(ROTATION_0, ROTATION_90, ROTATION_180, ROTATION_270))
    }

    @Test
    fun deviceAngleMapsToTheTargetRotation() {
        assertEquals(ROTATION_0, Rotations.surfaceRotationFor(0, ROTATION_0))
        assertEquals(ROTATION_270, Rotations.surfaceRotationFor(90, ROTATION_0))
        assertEquals(ROTATION_180, Rotations.surfaceRotationFor(180, ROTATION_0))
        assertEquals(ROTATION_90, Rotations.surfaceRotationFor(270, ROTATION_0))
        assertEquals(ROTATION_0, Rotations.surfaceRotationFor(350, ROTATION_90))
    }

    @Test
    fun flatPhoneKeepsTheLastRotation() {
        assertEquals(ROTATION_270, Rotations.surfaceRotationFor(-1, ROTATION_270)) // ORIENTATION_UNKNOWN
        assertEquals(ROTATION_90, Rotations.surfaceRotationFor(360, ROTATION_90))
    }

    @Test
    fun hysteresisAroundTheBoundaries() {
        assertEquals("50° is still upright", ROTATION_0, Rotations.surfaceRotationFor(50, ROTATION_0))
        assertEquals("60° is still upright", ROTATION_0, Rotations.surfaceRotationFor(60, ROTATION_0))
        assertEquals("61° turns", ROTATION_270, Rotations.surfaceRotationFor(61, ROTATION_0))
        assertEquals("on the way back, 40° stays turned", ROTATION_270, Rotations.surfaceRotationFor(40, ROTATION_270))
        assertEquals("29° is upright again", ROTATION_0, Rotations.surfaceRotationFor(29, ROTATION_270))
        assertEquals("wraps around 0°", ROTATION_0, Rotations.surfaceRotationFor(305, ROTATION_0))
    }

    @Test
    fun frameRotationAddsTheManualTurn() {
        assertEquals(90, Rotations.frameRotation(90, null))
        assertEquals(0, Rotations.frameRotation(270, 90))
        assertEquals(180, Rotations.frameRotation(90, 90))
        assertEquals(270, Rotations.frameRotation(0, 270))
    }
}
