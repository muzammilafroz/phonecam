package io.github.muzammilafroz.phonecam.ui

import android.app.ApplicationExitInfo
import io.github.muzammilafroz.phonecam.ui.ExitRules.ExitRecord
import io.github.muzammilafroz.phonecam.ui.ExitRules.Notice
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class ExitRulesTest {
    private val updatedAt = 1_700_000_000_000L
    private val lowMemory = 3 // ApplicationExitInfo.REASON_LOW_MEMORY

    private fun classify(sdk: Int, exit: ExitRecord?, flag: Boolean = true, running: Boolean = false) =
        ExitRules.classify(sdk, flag, running, exit, updatedAt)

    @Test
    fun theConstantsAreAndroidsOwn() {
        assertEquals(ApplicationExitInfo.REASON_USER_REQUESTED, ExitRules.REASON_USER_REQUESTED)
        assertEquals(ApplicationExitInfo.REASON_PACKAGE_UPDATED, ExitRules.REASON_PACKAGE_UPDATED)
    }

    @Test
    fun nothingToSayWithoutACutShortSession() {
        val userStop = ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt + 1)
        assertEquals(Notice.NONE, classify(34, userStop, flag = false))
        assertEquals(Notice.NONE, classify(34, userStop, running = true))
        assertEquals(Notice.NONE, classify(26, null, flag = false))
    }

    @Test
    fun beforeAndroid11OnlyTheFlagIsKnown() {
        assertEquals(Notice.BY_PHONE, classify(26, null))
        assertEquals(Notice.BY_PHONE, classify(29, null))
        // Even a record (impossible there) is ignored below API 30.
        assertEquals(Notice.BY_PHONE, classify(29, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt + 1)))
    }

    @Test
    fun theUsersOwnStopIsNamed() {
        assertEquals(Notice.BY_USER, classify(30, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt + 5_000)))
        assertEquals(Notice.BY_USER, classify(33, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt + 1)))
        assertEquals(Notice.BY_USER, classify(34, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt + 1)))
        assertEquals(Notice.BY_USER, classify(36, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt - 99_000)))
    }

    @Test
    fun onAndroid11To13AnUpdatesKillIsNotTheUsersStop() {
        // Records no newer than lastUpdateTime are ignored on API 30-33 (context.md).
        assertEquals(Notice.BY_UPDATE, classify(30, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt)))
        assertEquals(Notice.BY_UPDATE, classify(33, ExitRecord(ExitRules.REASON_USER_REQUESTED, updatedAt - 10)))
    }

    @Test
    fun android14ReportsUpdatesItself() {
        assertEquals(Notice.BY_UPDATE, classify(34, ExitRecord(ExitRules.REASON_PACKAGE_UPDATED, updatedAt)))
        // Before API 34 that reason number doesn't exist: just "stopped by the phone".
        assertEquals(Notice.BY_PHONE, classify(33, ExitRecord(ExitRules.REASON_PACKAGE_UPDATED, updatedAt + 1)))
    }

    @Test
    fun everythingElseIsThePhone() {
        assertEquals(Notice.BY_PHONE, classify(31, ExitRecord(lowMemory, updatedAt + 1)))
        assertEquals(Notice.BY_PHONE, classify(35, ExitRecord(lowMemory, updatedAt + 1)))
        assertEquals(Notice.BY_PHONE, classify(35, null))
    }

    @Test
    fun messagesAndTheKeepRunningHelp() {
        assertNull(ExitRules.message(Notice.NONE))
        val byPhone = ExitRules.message(Notice.BY_PHONE)!!
        assertEquals(UiMessage.Kind.STOPPED_BY_PHONE, byPhone.kind)
        assertEquals(UiMessage.Action.KEEP_RUNNING_HELP, byPhone.kind.action)
        assertEquals(UiMessage.Kind.STOPPED_BY_USER, ExitRules.message(Notice.BY_USER)!!.kind)
        assertEquals(UiMessage.Kind.STOPPED_BY_UPDATE, ExitRules.message(Notice.BY_UPDATE)!!.kind)
    }
}
