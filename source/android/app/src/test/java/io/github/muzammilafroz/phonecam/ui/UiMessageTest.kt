package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.net.UnreachableKind
import io.github.muzammilafroz.phonecam.core.pairing.PairLink
import io.github.muzammilafroz.phonecam.core.pairing.PairResult
import io.github.muzammilafroz.phonecam.ui.UiMessage.Kind
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class UiMessageTest {
    @Test
    fun pairingResultsUseTheBriefsMessages() {
        val success = PairResult.Success(token = "t".repeat(43), deviceId = "dev-1", deviceName = "Phone (app)", laptop = "Study laptop")
        assertEquals(UiMessage(Kind.PAIRED, "Study laptop"), UiMessage.forPairResult(success))
        assertEquals(Kind.CODE_EXPIRED, UiMessage.forPairResult(PairResult.InvalidCode).kind)
        assertEquals(UiMessage(Kind.RATE_LIMITED, number = 240), UiMessage.forPairResult(PairResult.RateLimited(240)))
        assertEquals(Kind.REFUSED, UiMessage.forPairResult(PairResult.Refused("Forbidden: not this hotspot's phone", byOrigin = false)).kind)
        assertEquals(Kind.REFUSED, UiMessage.forPairResult(PairResult.Refused("", byOrigin = true)).kind)
        assertEquals(Kind.WRONG_CERTIFICATE, UiMessage.forPairResult(PairResult.CertificateMismatch).kind)
        assertEquals(Kind.UNREACHABLE, UiMessage.forPairResult(PairResult.Unreachable(UnreachableKind.TIMEOUT)).kind)
        assertEquals(Kind.SERVER_ERROR, UiMessage.forPairResult(PairResult.ServerError).kind)
        assertEquals(Kind.UNEXPECTED, UiMessage.forPairResult(PairResult.BadRequest).kind)
        assertEquals(Kind.UNEXPECTED, UiMessage.forPairResult(PairResult.Unexpected(302)).kind)
    }

    @Test
    fun aBlankLaptopNameBecomesUnknown() {
        val success = PairResult.Success(token = "t".repeat(43), deviceId = "", deviceName = "", laptop = "  ")
        assertNull(UiMessage.forPairResult(success).text)
    }

    @Test
    fun theRefusedMessageNeverShowsTheLaptopsOwnText() {
        val message = UiMessage.forPairResult(PairResult.Refused("anything the server says", byOrigin = false))
        assertNull(message.text)
        assertEquals(R.string.msg_refused, message.kind.res)
    }

    @Test
    fun linkErrors() {
        assertEquals(Kind.LINK_NOT_ON_HOTSPOT, UiMessage.forLinkError(PairLink.Error.NOT_ON_HOTSPOT).kind)
        assertEquals(R.string.msg_link_not_on_hotspot, Kind.LINK_NOT_ON_HOTSPOT.res)
        for (error in PairLink.Error.entries.filter { it != PairLink.Error.NOT_ON_HOTSPOT }) {
            assertEquals(error.name, Kind.LINK_BROKEN, UiMessage.forLinkError(error).kind)
        }
    }

    @Test
    fun everyKindHasItsOwnText() {
        val ids = Kind.entries.map { it.res }
        assertEquals(ids.size, ids.toSet().size)
    }

    @Test
    fun onlyTheStoppedByThePhoneMessageOffersTheHelp() {
        val withHelp = Kind.entries.filter { it.action == UiMessage.Action.KEEP_RUNNING_HELP }
        assertEquals(listOf(Kind.STOPPED_BY_PHONE), withHelp)
    }

    @Test
    fun waitTimes() {
        assertEquals(Pair(1, false), UiMessage.waitTime(0))
        assertEquals(Pair(1, false), UiMessage.waitTime(1))
        assertEquals(Pair(59, false), UiMessage.waitTime(59))
        assertEquals(Pair(1, true), UiMessage.waitTime(60))
        assertEquals(Pair(2, true), UiMessage.waitTime(61))
        assertEquals(Pair(5, true), UiMessage.waitTime(300))
        assertEquals(Pair(60, true), UiMessage.waitTime(3600))
    }
}
