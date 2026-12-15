package io.github.muzammilafroz.phonecam.storage

import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import androidx.annotation.RequiresApi
import java.io.IOException
import java.nio.charset.StandardCharsets
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.util.Base64
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Encrypts the device token at rest (brief 5.2). Never logs or returns it anywhere else. */
interface TokenCipher {
    /** [token] encrypted as a storable string, or null if the keystore failed. */
    fun encrypt(token: String): String?

    /**
     * The token in [blob] (from [encrypt]); [Decrypted.Unreadable] if it can never be read
     * again (the key is gone or was invalidated, the data came from another device or install,
     * or it is corrupted: the caller deletes the pairing and asks the user to pair again);
     * [Decrypted.TryLater] if the keystore failed in a way that may pass (it must NOT forget the
     * pairing then).
     */
    fun decrypt(blob: String): Decrypted

    /** Deletes the key (after forgetting the pairing). */
    fun deleteKey()
}

/** The result of [TokenCipher.decrypt]. */
sealed interface Decrypted {
    /** The token. Never log it ([toString] hides it). */
    class Token(val value: String) : Decrypted {
        override fun toString(): String = "Token(<hidden>)"
    }

    /** It can never be decrypted again: forget the pairing, "Pair again". */
    data object Unreadable : Decrypted

    /** The keystore failed, maybe only for now (busy, restarting): keep the pairing, try again later. */
    data object TryLater : Decrypted
}

/**
 * Which keystore failures mean "this token is gone for good". Pure Kotlin (unit-tested); the
 * Android-only exception types are passed in as predicates.
 *
 * Only clear signs count as permanent: an authentication-tag mismatch (the data was encrypted
 * with another key: restored or copied from elsewhere, or corrupted) and an invalidated key.
 * Everything else (a `ProviderException`, a `KeyStoreException`, an `InvalidKeyException` or an
 * `IllegalBlockSizeException` wrapping a keystore error, …) may be the keystore daemon being busy
 * or restarting, and deleting the pairing for that would make the user pair again for nothing.
 * Anything marked transient anywhere in the cause chain is never permanent.
 */
object TokenErrors {
    private const val MAX_DEPTH = 10

    fun isPermanent(
        error: Throwable,
        isTransient: (Throwable) -> Boolean = { false },
        isInvalidatedKey: (Throwable) -> Boolean = { false },
    ): Boolean {
        val chain = generateSequence(error) { it.cause }.take(MAX_DEPTH).toList()
        if (chain.any(isTransient)) return false
        return chain.any { it is AEADBadTagException || isInvalidatedKey(it) }
    }
}

/**
 * The stored form of an encrypted token: base64 of `version (1 byte) | IV (12 bytes) |
 * ciphertext with the GCM tag`. Pure Kotlin: unit-tested on the JVM.
 */
object TokenBlob {
    const val VERSION: Byte = 1
    const val IV_BYTES = 12
    const val TAG_BITS = 128
    private const val TAG_BYTES = TAG_BITS / 8

    fun pack(iv: ByteArray, ciphertext: ByteArray): String {
        require(iv.size == IV_BYTES) { "GCM IV must be $IV_BYTES bytes" }
        val out = ByteArray(1 + iv.size + ciphertext.size)
        out[0] = VERSION
        iv.copyInto(out, 1)
        ciphertext.copyInto(out, 1 + iv.size)
        return Base64.getEncoder().encodeToString(out)
    }

    /** (iv, ciphertext), or null if [blob] isn't a blob of this version. */
    fun unpack(blob: String): Pair<ByteArray, ByteArray>? {
        val bytes = try {
            Base64.getDecoder().decode(blob)
        } catch (_: IllegalArgumentException) {
            return null
        }
        // At least the version, the IV and a GCM tag (an empty token is never stored).
        if (bytes.size < 1 + IV_BYTES + TAG_BYTES + 1 || bytes[0] != VERSION) return null
        return bytes.copyOfRange(1, 1 + IV_BYTES) to bytes.copyOfRange(1 + IV_BYTES, bytes.size)
    }
}

/**
 * [TokenCipher] with an AES-256-GCM key in the Android Keystore (non-exportable; it never
 * leaves the secure hardware or the keystore daemon).
 *
 * Deliberately WITHOUT `setUserAuthenticationRequired` and WITHOUT `setUnlockedDeviceRequired`:
 * the service must decrypt the token to reconnect while the screen is locked (brief 5.2). The
 * keystore generates a fresh random 12-byte IV for every encryption (randomized encryption is
 * required by default, so a caller-chosen IV is impossible); it is stored with the ciphertext.
 */
class KeystoreTokenCipher(private val alias: String = KEY_ALIAS) : TokenCipher {

    override fun encrypt(token: String): String? = try {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key(create = true))
        val ciphertext = cipher.doFinal(token.toByteArray(StandardCharsets.UTF_8))
        val iv = cipher.iv
        if (iv == null || iv.size != TokenBlob.IV_BYTES) null else TokenBlob.pack(iv, ciphertext)
    } catch (_: GeneralSecurityException) {
        null
    } catch (_: RuntimeException) {
        // Keystore failures surface as ProviderException / IllegalStateException on some devices.
        null
    } catch (_: IOException) {
        null // KeyStore.load
    }

    override fun decrypt(blob: String): Decrypted {
        // A blob that isn't ours, or no key at all (data restored or copied from elsewhere):
        // it can never be read.
        val (iv, ciphertext) = TokenBlob.unpack(blob) ?: return Decrypted.Unreadable
        return try {
            val key = key(create = false) ?: return Decrypted.Unreadable
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(TokenBlob.TAG_BITS, iv))
            val token = String(cipher.doFinal(ciphertext), StandardCharsets.UTF_8)
            if (token.isEmpty()) Decrypted.Unreadable else Decrypted.Token(token)
        } catch (e: GeneralSecurityException) {
            verdict(e)
        } catch (e: RuntimeException) {
            verdict(e) // ProviderException / IllegalStateException from the keystore
        } catch (e: IOException) {
            verdict(e) // KeyStore.load
        }
    }

    private fun verdict(e: Throwable): Decrypted {
        val permanent = TokenErrors.isPermanent(
            e,
            isTransient = { Build.VERSION.SDK_INT >= 33 && isTransientKeystoreError(it) },
            isInvalidatedKey = { it is KeyPermanentlyInvalidatedException },
        )
        return if (permanent) Decrypted.Unreadable else Decrypted.TryLater
    }

    /** Android 13+ says whether a keystore error is worth retrying. */
    @RequiresApi(33)
    private fun isTransientKeystoreError(t: Throwable): Boolean =
        t is android.security.KeyStoreException && t.isTransientFailure

    override fun deleteKey() {
        try {
            keyStore().deleteEntry(alias)
        } catch (_: GeneralSecurityException) {
        } catch (_: RuntimeException) {
        } catch (_: java.io.IOException) {
        }
    }

    private fun keyStore(): KeyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }

    private fun key(create: Boolean): SecretKey? {
        (keyStore().getKey(alias, null) as? SecretKey)?.let { return it }
        if (!create) return null
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        generator.init(
            KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build(),
        )
        return generator.generateKey()
    }

    companion object {
        const val KEY_ALIAS = "phonecam_device_token"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
    }
}
