package io.github.muzammilafroz.phonecam.storage

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.InvalidKeyException
import java.security.KeyStoreException
import java.security.ProviderException
import java.security.UnrecoverableKeyException
import javax.crypto.AEADBadTagException
import javax.crypto.IllegalBlockSizeException

class TokenErrorsTest {
    /** Stand-ins for the Android-only types (KeyPermanentlyInvalidatedException, android.security.KeyStoreException). */
    private class Invalidated : InvalidKeyException("invalidated")
    private class Transient : Exception("busy")

    private fun permanent(e: Throwable) = TokenErrors.isPermanent(e, isTransient = { it is Transient }, isInvalidatedKey = { it is Invalidated })

    @Test
    fun dataFromAnotherKeyOrAnInvalidatedKeyIsForGood() {
        assertTrue(permanent(AEADBadTagException()))
        assertTrue(permanent(Invalidated()))
        // Wrapped, as the keystore does.
        assertTrue(permanent(ProviderException("failed", AEADBadTagException())))
        assertTrue(permanent(IllegalBlockSizeException().apply { initCause(Invalidated()) }))
    }

    @Test
    fun keystoreTroubleMayPassSoThePairingIsKept() {
        assertFalse(permanent(ProviderException("Keystore operation failed")))
        assertFalse(permanent(KeyStoreException("busy")))
        assertFalse(permanent(UnrecoverableKeyException("couldn't load")))
        assertFalse(permanent(InvalidKeyException("Keystore operation failed")))
        assertFalse(permanent(IllegalBlockSizeException()))
        assertFalse(permanent(IllegalStateException()))
    }

    @Test
    fun aTransientMarkAnywhereWins() {
        val wrapped = IllegalBlockSizeException().apply { initCause(ProviderException("x", Transient())) }
        assertFalse(permanent(wrapped))
        val both = ProviderException("x", AEADBadTagException().apply { initCause(Transient()) })
        assertFalse("never forget the pairing when the keystore says retry", permanent(both))
    }

    @Test
    fun defaultsTreatOnlyATagMismatchAsPermanent() {
        assertTrue(TokenErrors.isPermanent(AEADBadTagException()))
        assertFalse(TokenErrors.isPermanent(InvalidKeyException()))
    }

    @Test
    fun aCauseLoopEnds() {
        val a = Exception("a")
        val b = Exception("b", a)
        a.initCause(b)
        assertFalse(permanent(a))
    }
}
