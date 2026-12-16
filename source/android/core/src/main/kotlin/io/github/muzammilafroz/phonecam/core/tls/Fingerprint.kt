package io.github.muzammilafroz.phonecam.core.tls

import java.security.MessageDigest
import java.util.Base64

/**
 * The SHA-256 fingerprint (32 bytes) of the laptop's TLS certificate (the DER bytes of the
 * leaf certificate). The phone pins it: only a server presenting exactly this certificate is
 * trusted.
 *
 * Not a secret, but the brief forbids it in diagnostics (users paste those into public
 * issues). [toString] shows only the [short] form ("AB:CD:EF:01…12:34:56:78"), which is what
 * the app may show the user next to the laptop name; never log [toColonHex] or
 * [toBase64Url].
 */
class Fingerprint private constructor(private val bytes: ByteArray) {

    /** A copy of the 32 bytes. */
    fun toBytes(): ByteArray = bytes.copyOf()

    /** Base64url without padding: 43 characters (the `f=` form of a pairing link). */
    fun toBase64Url(): String = Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)

    /** Uppercase hex pairs separated by colons ("AB:CD:…"), as the laptop panel shows it. */
    fun toColonHex(): String = bytes.joinToString(":") { hexPair(it) }

    /** First 4 and last 4 bytes: "AB:CD:EF:01…12:34:56:78" (for the "Paired laptop" card). */
    fun short(): String {
        val hex = bytes.map { hexPair(it) }
        return hex.take(4).joinToString(":") + "…" + hex.takeLast(4).joinToString(":")
    }

    /** Constant-time comparison (use this for every security decision). */
    fun matches(other: Fingerprint): Boolean = MessageDigest.isEqual(bytes, other.bytes)

    /** True if [der] (a certificate's DER bytes) has this fingerprint. Constant-time. */
    fun matchesCertificate(der: ByteArray): Boolean = MessageDigest.isEqual(bytes, sha256(der))

    override fun equals(other: Any?): Boolean = other is Fingerprint && matches(other)
    override fun hashCode(): Int = bytes.contentHashCode()

    /** The short form only (see the class comment). */
    override fun toString(): String = "Fingerprint(${short()})"

    companion object {
        const val SIZE_BYTES = 32
        private const val HEX_DIGITS = "0123456789ABCDEF"
        private val BASE64URL_43 = Regex("[A-Za-z0-9_-]{43}")
        private val HEX_64 = Regex("[0-9A-Fa-f]{64}")
        private val HEX_COLON = Regex("[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){31}")

        /**
         * Parses the three accepted forms, or returns null:
         * - base64url without padding: exactly 43 characters of `[A-Za-z0-9_-]` that decode to
         *   32 bytes (the canonical encoding only: no padding, no `+` or `/`);
         * - 64 hex digits (any case);
         * - 32 hex pairs separated by single colons (any case).
         */
        @JvmStatic
        fun parse(text: String): Fingerprint? {
            when {
                text.length == 43 && BASE64URL_43.matches(text) -> {
                    val decoded = try {
                        Base64.getUrlDecoder().decode(text)
                    } catch (_: IllegalArgumentException) {
                        return null
                    }
                    if (decoded.size != SIZE_BYTES) return null
                    val fp = Fingerprint(decoded)
                    // Reject non-canonical spellings (non-zero unused bits in the last char).
                    return if (fp.toBase64Url() == text) fp else null
                }
                text.length == 64 && HEX_64.matches(text) -> return Fingerprint(hexToBytes(text))
                text.length == 95 && HEX_COLON.matches(text) -> return Fingerprint(hexToBytes(text.replace(":", "")))
                else -> return null
            }
        }

        /** Wraps 32 raw bytes (copied). */
        @JvmStatic
        fun ofBytes(bytes: ByteArray): Fingerprint {
            require(bytes.size == SIZE_BYTES) { "a fingerprint has $SIZE_BYTES bytes" }
            return Fingerprint(bytes.copyOf())
        }

        /** The fingerprint of a certificate: SHA-256 of its DER bytes. */
        @JvmStatic
        fun of(der: ByteArray): Fingerprint = Fingerprint(sha256(der))

        private fun sha256(data: ByteArray): ByteArray = MessageDigest.getInstance("SHA-256").digest(data)

        // Not String.format: it may use the phone's locale.
        private fun hexPair(b: Byte): String {
            val v = b.toInt() and 0xFF
            return "${HEX_DIGITS[v ushr 4]}${HEX_DIGITS[v and 0x0F]}"
        }

        private fun hexToBytes(hex: String): ByteArray =
            ByteArray(hex.length / 2) { i -> hex.substring(2 * i, 2 * i + 2).toInt(16).toByte() }
    }
}
