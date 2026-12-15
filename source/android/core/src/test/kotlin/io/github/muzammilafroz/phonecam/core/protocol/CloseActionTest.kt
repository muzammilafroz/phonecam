package io.github.muzammilafroz.phonecam.core.protocol

import org.junit.Assert.assertEquals
import org.junit.Test

class CloseActionTest {
    private fun action(code: Int? = null, revoked: Boolean = false, replaced: Boolean = false, bye: Boolean = false,
                       error: String? = null, failure: CloseFailure? = null) =
        CloseAction.of(CloseInfo(generation = 1, code = code, sawRevoked = revoked, sawReplaced = replaced, sawBye = bye,
            sawErrorCode = error, failure = failure))

    @Test fun forgetPairing() {
        assertEquals(CloseAction.FORGET_PAIRING, action(code = 4401))
        assertEquals(CloseAction.FORGET_PAIRING, action(code = 4403))
        assertEquals(CloseAction.FORGET_PAIRING, action(revoked = true))
        assertEquals(CloseAction.FORGET_PAIRING, action(error = "unauthorized"))
        // The message counts even when the close frame was lost.
        assertEquals(CloseAction.FORGET_PAIRING, action(revoked = true, failure = CloseFailure.NETWORK))
        assertEquals(CloseAction.FORGET_PAIRING, action(code = 1006, error = "unauthorized"))
    }

    @Test fun replaced() {
        assertEquals(CloseAction.REPLACED, action(code = 4409))
        assertEquals(CloseAction.REPLACED, action(replaced = true))
        assertEquals(CloseAction.REPLACED, action(replaced = true, failure = CloseFailure.SILENCE))
    }

    @Test fun busy() {
        assertEquals(CloseAction.BUSY, action(code = 4423))
        assertEquals(CloseAction.BUSY, action(error = "busy"))
        assertEquals(CloseAction.BUSY, action(error = "busy", failure = CloseFailure.NETWORK))
    }

    @Test fun laptopQuit() {
        assertEquals(CloseAction.LAPTOP_QUIT, action(code = 1001))
        assertEquals(CloseAction.LAPTOP_QUIT, action(bye = true))
        assertEquals(CloseAction.LAPTOP_QUIT, action(bye = true, failure = CloseFailure.NETWORK))
    }

    @Test fun protocolProblems() {
        assertEquals(CloseAction.PROTOCOL_PROBLEM, action(code = 4408))
        assertEquals(CloseAction.PROTOCOL_PROBLEM, action(code = 4400))
        assertEquals(CloseAction.PROTOCOL_PROBLEM, action(code = 1009))
        assertEquals(CloseAction.PROTOCOL_PROBLEM, action(error = "timeout"))
        assertEquals(CloseAction.PROTOCOL_PROBLEM, action(error = "bad_hello"))
    }

    @Test fun certificateMismatch() {
        assertEquals(CloseAction.CERTIFICATE_CHANGED, action(failure = CloseFailure.CERTIFICATE_MISMATCH))
    }

    @Test fun everythingElseRetries() {
        for (code in listOf(1000, 1002, 1006, 1011, 4000, 4404, 4999)) assertEquals("$code", CloseAction.RETRY, action(code = code))
        for (f in listOf(CloseFailure.NETWORK, CloseFailure.CONNECT_TIMEOUT, CloseFailure.WELCOME_TIMEOUT, CloseFailure.SILENCE, CloseFailure.HTTP_REFUSED)) {
            assertEquals("$f", CloseAction.RETRY, action(failure = f))
        }
        assertEquals(CloseAction.RETRY, action())
        assertEquals(CloseAction.RETRY, action(error = "something_new"))
    }

    @Test fun precedence() {
        // Revoked wins over everything that may arrive with it.
        assertEquals(CloseAction.FORGET_PAIRING, action(code = 4409, revoked = true))
        assertEquals(CloseAction.REPLACED, action(code = 1001, replaced = true))
        assertEquals(CloseAction.BUSY, action(code = 1001, error = "busy"))
        assertEquals(CloseAction.LAPTOP_QUIT, action(code = 4408, bye = true))
    }
}
