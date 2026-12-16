package io.github.muzammilafroz.phonecam.core.pairing

import io.github.muzammilafroz.phonecam.core.net.AddressCheck
import io.github.muzammilafroz.phonecam.core.net.AddressPolicy
import io.github.muzammilafroz.phonecam.core.net.AddressRefusal
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.LocalInterface
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import java.nio.charset.StandardCharsets

/**
 * A validated pairing link `phonecam://pair?h=<ipv4>&p=<port>&c=<code>&f=<fingerprint>`
 * (brief 5.3). Only [PairLink.parse] creates one.
 *
 * [code] is the laptop's single-use pairing secret: [toString] leaves it out, and the app must
 * never log the link itself.
 *
 * @property interfaceName the allowed local interface whose subnet contains [host] (the
 *   hotspot or Wi-Fi interface); null only when a test policy allowed the host without one.
 */
class PairLink private constructor(
    val host: Ipv4,
    val port: Int,
    val code: String,
    val fingerprint: Fingerprint,
    val iface: LocalInterface?,
) {
    val interfaceName: String? get() = iface?.name

    /** Without the pairing code (a secret). */
    override fun toString(): String = "PairLink(host=$host, port=$port, code=<hidden>, fingerprint=${fingerprint.short()})"

    /** Why a link was refused. The app turns each into a plain-English message. */
    enum class Error {
        /** Not `phonecam://pair?…`, too long, bad characters or bad percent-encoding. */
        MALFORMED,

        /** One of h, p, c, f is missing. */
        MISSING_PARAMETER,

        /** One of h, p, c, f appears more than once. */
        DUPLICATE_PARAMETER,

        /** h is not a dotted-quad IPv4 address (a host name, IPv6, …). */
        HOST_NOT_IPV4,

        /**
         * h is not a private address inside the subnet of an allowed interface. The app shows
         * "Connect the laptop to this phone's hotspot first, then scan the code again."
         */
        NOT_ON_HOTSPOT,

        /** p is not a decimal number 1..65535 (no sign, no leading zeros). */
        BAD_PORT,

        /** c doesn't match `[A-Za-z0-9_-]{8,128}`. */
        BAD_CODE,

        /** f is not 43 base64url characters or 64 hex digits (with or without colons) of 32 bytes. */
        BAD_FINGERPRINT,
    }

    /** The result of [parse]. */
    sealed interface Result {
        data class Valid(val link: PairLink) : Result

        /** [addressRefusal] says why the address policy refused h (with [Error.NOT_ON_HOTSPOT]). */
        data class Rejected(val error: Error, val addressRefusal: AddressRefusal? = null) : Result
    }

    companion object {
        const val MAX_LINK_CHARS = 2048
        private val CODE_RE = Regex("[A-Za-z0-9_-]{8,128}")
        private val PORT_RE = Regex("[1-9][0-9]{0,4}")
        private val KNOWN = setOf("h", "p", "c", "f")

        /**
         * Parses and validates [link] (treat it as hostile: it may come from any web page).
         *
         * Accepted: scheme `phonecam` and host `pair` in any letter case, an empty path or "/",
         * query parameters percent-decoded (a `+` stays a `+`), each of h/p/c/f exactly once
         * (unknown parameters are ignored), a fragment is ignored. The host must pass
         * [policy] for the phone's current [interfaces].
         */
        @JvmStatic
        fun parse(link: String, policy: AddressPolicy, interfaces: List<LocalInterface>): Result {
            fun reject(error: Error, refusal: AddressRefusal? = null) = Result.Rejected(error, refusal)

            if (link.length > MAX_LINK_CHARS) return reject(Error.MALFORMED)
            if (link.any { it <= ' ' || it.code >= 0x7F }) return reject(Error.MALFORMED)
            val schemeEnd = link.indexOf("://")
            if (schemeEnd < 0 || !link.substring(0, schemeEnd).equals("phonecam", ignoreCase = true)) {
                return reject(Error.MALFORMED)
            }
            var rest = link.substring(schemeEnd + 3)
            val hash = rest.indexOf('#')
            if (hash >= 0) rest = rest.substring(0, hash)
            val question = rest.indexOf('?')
            val target = if (question >= 0) rest.substring(0, question) else rest
            if (!target.equals("pair", ignoreCase = true) && !target.equals("pair/", ignoreCase = true)) {
                return reject(Error.MALFORMED)
            }
            if (question < 0) return reject(Error.MISSING_PARAMETER)

            val values = HashMap<String, String>()
            for (part in rest.substring(question + 1).split('&')) {
                if (part.isEmpty()) continue
                val eq = part.indexOf('=')
                val key = percentDecode(if (eq >= 0) part.substring(0, eq) else part) ?: return reject(Error.MALFORMED)
                val value = percentDecode(if (eq >= 0) part.substring(eq + 1) else "") ?: return reject(Error.MALFORMED)
                if (key !in KNOWN) continue
                if (values.containsKey(key)) return reject(Error.DUPLICATE_PARAMETER)
                values[key] = value
            }
            val h = values["h"]
            val p = values["p"]
            val c = values["c"]
            val f = values["f"]
            if (h == null || p == null || c == null || f == null) return reject(Error.MISSING_PARAMETER)

            // Check every field's format first; the address policy last, so "connect to the
            // hotspot" is only shown for an otherwise good link.
            val host = Ipv4.parse(h) ?: return reject(Error.HOST_NOT_IPV4)
            if (!PORT_RE.matches(p) || p.toInt() > 65535) return reject(Error.BAD_PORT)
            if (!CODE_RE.matches(c)) return reject(Error.BAD_CODE)
            val fingerprint = Fingerprint.parse(f) ?: return reject(Error.BAD_FINGERPRINT)
            return when (val check = policy.check(host, interfaces)) {
                is AddressCheck.Refused -> reject(Error.NOT_ON_HOTSPOT, check.reason)
                is AddressCheck.Allowed -> Result.Valid(PairLink(host, p.toInt(), c, fingerprint, check.iface))
            }
        }

        /** Percent-decoding to strict UTF-8; null for a bad escape or invalid UTF-8. */
        private fun percentDecode(text: String): String? {
            if (text.indexOf('%') < 0) return text
            val bytes = ByteArrayOutputStream(text.length)
            var i = 0
            while (i < text.length) {
                val ch = text[i]
                if (ch == '%') {
                    if (i + 2 >= text.length) return null
                    val hi = Character.digit(text[i + 1], 16)
                    val lo = Character.digit(text[i + 2], 16)
                    if (hi < 0 || lo < 0) return null
                    bytes.write((hi shl 4) or lo)
                    i += 3
                } else {
                    bytes.write(ch.code) // ASCII only (checked by the caller)
                    i++
                }
            }
            return try {
                StandardCharsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(bytes.toByteArray()))
                    .toString()
            } catch (_: CharacterCodingException) {
                null
            }
        }
    }
}

/** What confirming a pairing link would do (brief 5.3, "v1 keeps exactly one paired laptop"). */
enum class PairingPlan {
    /** Nothing paired yet: redeem the code. */
    NEW_PAIRING,

    /**
     * The link's fingerprint is the stored pin and a token is stored: DON'T redeem the code
     * (that would add a duplicate under the laptop's "Paired phones"); just save the new host
     * and port and show "Already paired with <laptop>".
     */
    ALREADY_PAIRED,

    /**
     * A different laptop (fingerprint) than the paired one: the confirmation adds "This
     * replaces your current laptop <name>"; on confirm stop the stream, release the camera,
     * redeem, then replace token, host, port and pin.
     */
    REPLACES_CURRENT_LAPTOP,
    ;

    companion object {
        @JvmStatic
        fun of(link: PairLink, storedPin: Fingerprint?, hasStoredToken: Boolean): PairingPlan = when {
            !hasStoredToken -> NEW_PAIRING
            storedPin != null && storedPin.matches(link.fingerprint) -> ALREADY_PAIRED
            else -> REPLACES_CURRENT_LAPTOP
        }
    }
}
