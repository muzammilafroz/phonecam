package io.github.muzammilafroz.phonecam.camera

/**
 * Rotation maths for the capture pipeline (brief 5.5 "Rotation"), as plain functions so they are
 * unit-tested on the JVM. Surface rotations are the `android.view.Surface.ROTATION_*` values
 * 0..3 (ROTATION_0 = 0, ROTATION_90 = 1, ROTATION_180 = 2, ROTATION_270 = 3).
 */
object Rotations {
    const val ROTATION_0 = 0
    const val ROTATION_90 = 1
    const val ROTATION_180 = 2
    const val ROTATION_270 = 3

    /**
     * Degrees of hysteresis around the 45° boundaries, so a phone held at about 45° doesn't
     * make the picture flip back and forth.
     */
    const val HYSTERESIS_DEGREES = 15

    /**
     * The target rotation for an `OrientationEventListener` angle (degrees the device is turned
     * clockwise from its natural orientation). `ORIENTATION_UNKNOWN` (-1, the phone lies flat)
     * or any other value outside 0..359 keeps [last]. The rotation only changes once the angle
     * is more than 45° + [HYSTERESIS_DEGREES] away from [last]'s own direction.
     *
     * A device turned 90° clockwise shows its UI rotated by ROTATION_270, hence the mapping
     * 0° → ROTATION_0, 90° → ROTATION_270, 180° → ROTATION_180, 270° → ROTATION_90
     * (CameraX's documented OrientationEventListener example).
     */
    fun surfaceRotationFor(orientationDegrees: Int, last: Int): Int {
        if (orientationDegrees !in 0..359) return last
        val lastCentre = centreOf(last)
        if (lastCentre != null && circularDistance(orientationDegrees, lastCentre) <= 45 + HYSTERESIS_DEGREES) return last
        return when (orientationDegrees) {
            in 45 until 135 -> ROTATION_270
            in 135 until 225 -> ROTATION_180
            in 225 until 315 -> ROTATION_90
            else -> ROTATION_0
        }
    }

    /**
     * Degrees to turn a camera frame clockwise before encoding. [imageRotationDegrees] is
     * CameraX's `ImageInfo.rotationDegrees`, relative to the analysis target rotation: in Auto
     * mode the target follows the device (so this alone makes the picture upright); in manual
     * mode the target is ROTATION_0, so the frame is first made upright for the phone's natural
     * orientation, then turned by the user's [manualDegrees] (0, 90, 180 or 270).
     */
    fun frameRotation(imageRotationDegrees: Int, manualDegrees: Int?): Int =
        YuvFrames.normalize(imageRotationDegrees + (manualDegrees ?: 0))

    private fun centreOf(rotation: Int): Int? = when (rotation) {
        ROTATION_0 -> 0
        ROTATION_270 -> 90
        ROTATION_180 -> 180
        ROTATION_90 -> 270
        else -> null
    }

    private fun circularDistance(a: Int, b: Int): Int {
        val d = Math.floorMod(a - b, 360)
        return if (d > 180) 360 - d else d
    }
}
