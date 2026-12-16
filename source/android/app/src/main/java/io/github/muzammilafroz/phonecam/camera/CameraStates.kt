package io.github.muzammilafroz.phonecam.camera

import androidx.camera.core.CameraState
import io.github.muzammilafroz.phonecam.core.control.CameraCondition

/**
 * CameraX `CameraState` → core [CameraCondition] (brief 3.5 as corrected by context.md, and the
 * table in `CameraCondition`'s KDoc). A pure function of the state's type and error code, so it
 * is unit-tested on the JVM.
 */
object CameraStates {
    /**
     * The condition for a state of [type] with error [errorCode] (null = no error), or null for
     * states that carry no news (OPENING and CLOSING without an error). Errors decide first: a
     * CameraX error arrives together with whatever type the camera is in at the time.
     */
    fun conditionFor(type: CameraState.Type, errorCode: Int?): CameraCondition? {
        when (errorCode) {
            CameraState.ERROR_CAMERA_IN_USE, CameraState.ERROR_MAX_CAMERAS_IN_USE -> return CameraCondition.IN_USE_BY_OTHER_APP
            // A device error, not another app: "Camera paused, retrying…".
            CameraState.ERROR_OTHER_RECOVERABLE_ERROR -> return CameraCondition.RECOVERABLE_ERROR
            CameraState.ERROR_CAMERA_DISABLED -> return CameraCondition.DISABLED
            CameraState.ERROR_DO_NOT_DISTURB_MODE_ENABLED -> return CameraCondition.DO_NOT_DISTURB
            CameraState.ERROR_CAMERA_FATAL_ERROR, CameraState.ERROR_STREAM_CONFIG, CameraState.ERROR_CAMERA_REMOVED ->
                return CameraCondition.FATAL
            else -> Unit // no error, or one this version doesn't know: go by the type
        }
        return when (type) {
            CameraState.Type.OPEN -> CameraCondition.OPEN
            // PENDING_OPEN is a type, possibly without an error: another app (or the system)
            // holds the camera and CameraX will open it once it is free.
            CameraState.Type.PENDING_OPEN -> CameraCondition.IN_USE_BY_OTHER_APP
            CameraState.Type.CLOSED -> CameraCondition.CLOSED
            CameraState.Type.OPENING, CameraState.Type.CLOSING -> null
        }
    }

    /**
     * Drops the value a `LiveData` already held when observing began, so a new camera binding
     * only reports what happens to IT.
     *
     * Why: CameraX keeps ONE `cameraState` LiveData per camera for the whole process, and a
     * camera that ended in an error (Do Not Disturb, disabled, fatal) stays at "CLOSED + that
     * error" until it opens again. `observe()` hands that old value straight to the new
     * observer, before CameraX posts the new binding's OPENING; mapped, it would block or stop
     * the brand-new session. CameraX creates a new `CameraState` object for every change, so
     * the old value is recognised by identity and anything else is news.
     *
     * Not a rule like "ignore CLOSED + error until the camera was seen opening": `postValue`
     * folds quick changes together, so a real "OPENING, then CLOSED + error" can arrive as the
     * error alone, and must not be lost.
     *
     * Main thread only (like `LiveData` observers).
     */
    class StaleValueFilter<T : Any> {
        private var stale: T? = null

        /** Call right before `observe()`, with the `LiveData`'s current value. */
        fun arm(current: T?) {
            stale = current
        }

        /** True if [value] is news (not the value that was current when [arm] was called). */
        fun accept(value: T): Boolean {
            val old = stale
            if (old != null && value === old) return false
            stale = null // a newer value arrived: the old one can't come back
            return true
        }

        /** Forget the armed value (the observer was removed). */
        fun clear() {
            stale = null
        }
    }
}
