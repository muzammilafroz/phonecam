package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.ui.CameraPermissionRules.Verdict
import org.junit.Assert.assertEquals
import org.junit.Test

class CameraPermissionRulesTest {
    private fun verdict(before: Boolean, after: Boolean, unclear: Boolean = false, forGood: Boolean = false) =
        CameraPermissionRules.afterDenial(before, after, unclear, forGood)

    @Test
    fun aFirstDenialAsksAgainNextTime() {
        assertEquals(Verdict.ASK_AGAIN, verdict(before = false, after = true))
    }

    @Test
    fun aDismissedFirstPromptIsNotForGood() {
        // Back or a tap outside: "denied", and nothing changed.
        assertEquals(Verdict.UNCLEAR, verdict(before = false, after = false))
    }

    @Test
    fun aSecondDenialIsForGood() {
        // Android 11+ stops asking after the second denial; older versions after "Don't ask again".
        assertEquals(Verdict.FOR_GOOD, verdict(before = true, after = false))
    }

    @Test
    fun aDismissedSecondPromptStillAsksAgain() {
        assertEquals(Verdict.ASK_AGAIN, verdict(before = true, after = true))
    }

    @Test
    fun noPromptTwiceInARowIsForGood() {
        // Android answers by itself once it won't ask any more: the second unclear answer decides.
        assertEquals(Verdict.FOR_GOOD, verdict(before = false, after = false, unclear = true))
        assertEquals(Verdict.FOR_GOOD, verdict(before = false, after = false, forGood = true))
    }

    @Test
    fun aNewRationaleClearsAnEarlierVerdict() {
        assertEquals(Verdict.ASK_AGAIN, verdict(before = false, after = true, unclear = true, forGood = true))
    }
}
