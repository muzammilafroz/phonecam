package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.ui.AutoStartRules.Opened
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AutoStartRulesTest {
    private fun armed(
        opened: Opened = Opened.PLAIN,
        restored: Boolean = false,
        fromHistory: Boolean = false,
        userLeft: Boolean = false,
        openedOtherScreen: Boolean = false,
    ) = AutoStartRules.armedAtCreate(opened, restored, fromHistory, userLeft, openedOtherScreen)

    @Test
    fun aLaunchFromTheLauncherStarts() {
        assertTrue(armed())
    }

    @Test
    fun aFreshPairingLinkOrAlertNeverStarts() {
        assertFalse(armed(opened = Opened.LINK))
        assertFalse(armed(opened = Opened.ALERT))
    }

    @Test
    fun aFreshActivityFromRecentsStarts() {
        // Recents re-delivers the task's first intent: a link or an alert there is a replay.
        assertTrue(armed(fromHistory = true))
        assertTrue(armed(opened = Opened.LINK, fromHistory = true))
        assertTrue(armed(opened = Opened.ALERT, fromHistory = true))
    }

    @Test
    fun aRotationNeverStarts() {
        // A configuration change saves userLeft = false.
        assertFalse(armed(restored = true))
        assertFalse(armed(opened = Opened.LINK, restored = true))
    }

    @Test
    fun comingBackAfterThePhoneKilledPhoneCamStarts() {
        assertTrue(armed(restored = true, userLeft = true))
        assertTrue(armed(restored = true, fromHistory = true, userLeft = true))
    }

    @Test
    fun comingBackAfterAKillStartsAlsoWhenALinkOrAlertFirstOpenedTheTask() {
        // Owner decision 7: the task first opened by Chrome's pairing link (or an alert tap)
        // gets that intent back when Android recreates the activity in a new process.
        for (opened in listOf(Opened.LINK, Opened.ALERT)) {
            assertTrue(armed(opened = opened, restored = true, userLeft = true))
            assertTrue(armed(opened = opened, restored = true, fromHistory = true, userLeft = true))
        }
    }

    @Test
    fun comingBackFromASettingsPagePhoneCamOpenedNeverStarts() {
        assertFalse(armed(restored = true, userLeft = true, openedOtherScreen = true))
        assertFalse(armed(opened = Opened.LINK, restored = true, userLeft = true, openedOtherScreen = true))
        assertFalse(armed(restored = true, openedOtherScreen = true))
    }
}
