package io.github.muzammilafroz.phonecam.storage

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.Base64

class TokenBlobTest {
    private val iv = ByteArray(TokenBlob.IV_BYTES) { (it + 1).toByte() }
    private val ciphertext = ByteArray(40) { (it * 3).toByte() } // includes the 16-byte GCM tag

    @Test
    fun packAndUnpack() {
        val (outIv, outCiphertext) = TokenBlob.unpack(TokenBlob.pack(iv, ciphertext))!!
        assertArrayEquals(iv, outIv)
        assertArrayEquals(ciphertext, outCiphertext)
    }

    @Test(expected = IllegalArgumentException::class)
    fun ivMustBeTwelveBytes() {
        TokenBlob.pack(ByteArray(16), ciphertext)
    }

    @Test
    fun rejectsAnythingElse() {
        assertNull("not base64", TokenBlob.unpack("%%%"))
        assertNull("empty", TokenBlob.unpack(""))
        val short = Base64.getEncoder().encodeToString(byteArrayOf(TokenBlob.VERSION) + iv + ByteArray(16))
        assertNull("no room for any ciphertext besides the tag", TokenBlob.unpack(short))
        val wrongVersion = Base64.getEncoder().encodeToString(byteArrayOf(9) + iv + ciphertext)
        assertNull(TokenBlob.unpack(wrongVersion))
        assertNotNull(TokenBlob.unpack(Base64.getEncoder().encodeToString(byteArrayOf(TokenBlob.VERSION) + iv + ByteArray(17))))
    }
}
