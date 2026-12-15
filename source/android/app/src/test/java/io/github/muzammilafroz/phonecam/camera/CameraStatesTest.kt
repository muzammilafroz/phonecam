package io.github.muzammilafroz.phonecam.camera

import androidx.camera.core.CameraState
import androidx.camera.core.CameraState.Type
import io.github.muzammilafroz.phonecam.core.control.CameraCondition
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CameraStatesTest {
    @Test
    fun typesWithoutErrors() {
        assertEquals(CameraCondition.OPEN, CameraStates.conditionFor(Type.OPEN, null))
        assertEquals(CameraCondition.CLOSED, CameraStates.conditionFor(Type.CLOSED, null))
        assertEquals("PENDING_OPEN may come without an error", CameraCondition.IN_USE_BY_OTHER_APP, CameraStates.conditionFor(Type.PENDING_OPEN, null))
        assertNull(CameraStates.conditionFor(Type.OPENING, null))
        assertNull(CameraStates.conditionFor(Type.CLOSING, null))
    }

    @Test
    fun anotherAppHasTheCamera() {
        for (type in Type.entries) {
            assertEquals(CameraCondition.IN_USE_BY_OTHER_APP, CameraStates.conditionFor(type, CameraState.ERROR_CAMERA_IN_USE))
            assertEquals(CameraCondition.IN_USE_BY_OTHER_APP, CameraStates.conditionFor(type, CameraState.ERROR_MAX_CAMERAS_IN_USE))
        }
    }

    @Test
    fun recoverableDeviceErrorIsNotAnotherApp() {
        assertEquals(CameraCondition.RECOVERABLE_ERROR, CameraStates.conditionFor(Type.OPENING, CameraState.ERROR_OTHER_RECOVERABLE_ERROR))
    }

    @Test
    fun blockedStatesNeedTheUser() {
        assertEquals(CameraCondition.DISABLED, CameraStates.conditionFor(Type.CLOSED, CameraState.ERROR_CAMERA_DISABLED))
        assertEquals(CameraCondition.DO_NOT_DISTURB, CameraStates.conditionFor(Type.CLOSED, CameraState.ERROR_DO_NOT_DISTURB_MODE_ENABLED))
    }

    @Test
    fun fatalErrorsStopTheStream() {
        for (code in listOf(CameraState.ERROR_CAMERA_FATAL_ERROR, CameraState.ERROR_STREAM_CONFIG, CameraState.ERROR_CAMERA_REMOVED)) {
            assertEquals(CameraCondition.FATAL, CameraStates.conditionFor(Type.CLOSED, code))
            assertEquals("errors decide before the type", CameraCondition.FATAL, CameraStates.conditionFor(Type.OPEN, code))
        }
    }

    @Test
    fun unknownErrorCodesFallBackToTheType() {
        assertEquals(CameraCondition.OPEN, CameraStates.conditionFor(Type.OPEN, 12345))
    }

    /** Feeds [states] through a filter armed with [current], mapping the ones it lets through. */
    private fun conditionsAfterBind(current: CameraState?, vararg states: CameraState): List<CameraCondition?> {
        val filter = CameraStates.StaleValueFilter<CameraState>()
        filter.arm(current)
        return states.filter { filter.accept(it) }.map { CameraStates.conditionFor(it.type, it.error?.code) }
    }

    private fun closedWith(code: Int) = CameraState.create(Type.CLOSED, CameraState.StateError.create(code))

    @Test
    fun anEarlierBindingsDoNotDisturbErrorIsIgnoredRightAfterBind() {
        // CameraX keeps "CLOSED + Do Not Disturb" from the last binding; observe() hands it over at once.
        val stale = closedWith(CameraState.ERROR_DO_NOT_DISTURB_MODE_ENABLED)
        val opening = CameraState.create(Type.OPENING)
        val open = CameraState.create(Type.OPEN)
        assertEquals(listOf(null, CameraCondition.OPEN), conditionsAfterBind(stale, stale, opening, open))
    }

    @Test
    fun theNewBindingsOwnErrorStillCounts() {
        val stale = closedWith(CameraState.ERROR_DO_NOT_DISTURB_MODE_ENABLED)
        val opening = CameraState.create(Type.OPENING)
        val again = closedWith(CameraState.ERROR_DO_NOT_DISTURB_MODE_ENABLED) // a new object: news
        assertEquals(listOf(null, CameraCondition.DO_NOT_DISTURB), conditionsAfterBind(stale, stale, opening, again))
        // postValue may fold OPENING into the error: the error alone must still get through.
        assertEquals(listOf(CameraCondition.DO_NOT_DISTURB), conditionsAfterBind(stale, stale, again))
        assertEquals(listOf(CameraCondition.DISABLED), conditionsAfterBind(stale, closedWith(CameraState.ERROR_CAMERA_DISABLED)))
    }

    @Test
    fun aFilterWithNothingArmedLetsEverythingThrough() {
        val filter = CameraStates.StaleValueFilter<Any>()
        val a = Any()
        filter.arm(null)
        assertTrue(filter.accept(a))
        assertTrue(filter.accept(a))
        filter.arm(a)
        filter.clear()
        assertTrue(filter.accept(a))
        filter.arm(a)
        assertFalse(filter.accept(a))
        assertTrue(filter.accept(Any()))
        assertTrue("once newer news arrived, nothing is dropped any more", filter.accept(a))
    }
}
