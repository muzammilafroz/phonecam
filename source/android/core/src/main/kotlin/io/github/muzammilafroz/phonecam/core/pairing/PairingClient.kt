package io.github.muzammilafroz.phonecam.core.pairing

import io.github.muzammilafroz.phonecam.core.Text
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.UnreachableKind
import io.github.muzammilafroz.phonecam.core.protocol.ClientMessages
import io.github.muzammilafroz.phonecam.core.protocol.Json
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import io.github.muzammilafroz.phonecam.core.tls.isPinMismatch
import okhttp3.HttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import java.io.IOException
import java.nio.charset.StandardCharsets
import javax.net.SocketFactory

/** The outcome of [PairingClient.pair] (brief 4.2). */
sealed interface PairResult {
    /**
     * 200: paired. [token] is the device's 256-bit secret: store it encrypted, send it only in
     * `hello`, never log it ([toString] hides it).
     */
    data class Success(val token: String, val deviceId: String, val deviceName: String, val laptop: String) : PairResult {
        override fun toString(): String =
            "Success(token=<hidden>, deviceId=$deviceId, deviceName=$deviceName, laptop=$laptop)"
    }

    /** 401: the code is wrong, used or expired. */
    data object InvalidCode : PairResult

    /** 429: too many wrong codes from this phone; wait [retryAfterS] seconds. */
    data class RateLimited(val retryAfterS: Int) : PairResult

    /**
     * 403. [byOrigin] is true when the body was the JSON `{"error":"forbidden"}` (an Origin
     * problem, which this client never causes); otherwise it is the laptop's peer filter, whose
     * plain-text explanation is [text] (cleaned, at most 500 characters). The app shows "The
     * laptop refused this phone. Make sure the laptop is connected to this phone's hotspot."
     */
    data class Refused(val text: String, val byOrigin: Boolean) : PairResult

    /** 400: the laptop didn't accept the request (should never happen). */
    data object BadRequest : PairResult

    /** 500: the laptop couldn't save the pairing. */
    data object ServerError : PairResult

    /** The laptop's certificate is not the one in the pairing link: nothing was sent. */
    data object CertificateMismatch : PairResult

    /** No connection (or it broke) before an answer arrived. */
    data class Unreachable(val kind: UnreachableKind) : PairResult

    /** Any other HTTP status, or a 200 without the expected fields. */
    data class Unexpected(val status: Int) : PairResult
}

/**
 * Redeems a pairing code: `POST https://<host>:<port>/api/pair` over TLS pinned to the
 * fingerprint from the pairing link. JSON body `{"code","name"}` (≤ 2 KiB), no `Origin`
 * header, no redirects, no retries on a new connection (the code is single use).
 *
 * [pair] blocks: call it on a background thread, while the activity is visible or the
 * foreground service runs (Android 15+ refuses network use outside those).
 *
 * @param baseClient optional client to derive from (shares its connection pool; its timeouts
 *   are kept, which tests use for short timeouts). Security settings always come from
 *   [PinnedTls.client].
 */
class PairingClient @JvmOverloads constructor(private val baseClient: OkHttpClient? = null) {

    @JvmOverloads
    fun pair(
        host: Ipv4,
        port: Int,
        code: String,
        deviceName: String,
        pin: Fingerprint,
        socketFactory: SocketFactory? = null,
        userAgent: String? = null,
    ): PairResult {
        require(port in 1..65535) { "port must be 1..65535" }
        val body = ClientMessages.pairRequest(code, deviceName).toByteArray(StandardCharsets.UTF_8)
        if (body.size > MAX_BODY_BYTES) return PairResult.BadRequest
        val url = HttpUrl.Builder().scheme("https").host(host.toString()).port(port).addPathSegments("api/pair").build()
        val request = Request.Builder()
            .url(url)
            .post(body.toRequestBody(JSON))
            // HTTP header values must be printable ASCII (OkHttp throws otherwise, e.g. for "é").
            .apply { if (userAgent != null) header("User-Agent", Text.asciiPrintable(userAgent)) }
            .build()
        val client = PinnedTls.client(pin, socketFactory, baseClient)
        return try {
            client.newCall(request).execute().use { mapResponse(it) }
        } catch (e: IOException) {
            if (isPinMismatch(e)) PairResult.CertificateMismatch else PairResult.Unreachable(UnreachableKind.of(e))
        } catch (e: RuntimeException) {
            // Never crash the pairing thread on an unexpected library error; report it like a
            // connection that broke (the message names no secret).
            if (isPinMismatch(e)) PairResult.CertificateMismatch else PairResult.Unreachable(UnreachableKind.OTHER)
        }
    }

    private fun mapResponse(response: Response): PairResult {
        val text = readLimited(response)
        return when (response.code) {
            200 -> parseSuccess(text) ?: PairResult.Unexpected(200)
            401 -> PairResult.InvalidCode
            429 -> PairResult.RateLimited(retryAfter(text, response.header("Retry-After")))
            403 -> {
                // Never assume JSON on 403: the peer filter answers in plain text.
                val obj = text?.let { Json.parseObject(it) }
                val byOrigin = obj?.string("error") == "forbidden"
                PairResult.Refused(Text.cutCodePoints(Text.clean(text ?: ""), MAX_REFUSED_TEXT), byOrigin)
            }
            400 -> PairResult.BadRequest
            500 -> PairResult.ServerError
            else -> PairResult.Unexpected(response.code)
        }
    }

    private fun parseSuccess(text: String?): PairResult.Success? {
        val obj = text?.let { Json.parseObject(it) } ?: return null
        val token = obj.string("token") ?: return null
        // The laptop accepts tokens of 1..512 characters in hello.
        if (token.isEmpty() || token.length > 512) return null
        return PairResult.Success(
            token = token,
            deviceId = Text.cutCodePoints(Text.clean(obj.string("device_id") ?: ""), 100),
            deviceName = Text.cutCodePoints(Text.clean(obj.string("device_name") ?: ""), 80),
            laptop = Text.cutCodePoints(Text.clean(obj.string("laptop") ?: ""), 80),
        )
    }

    private fun retryAfter(text: String?, header: String?): Int {
        val fromBody = text?.let { Json.parseObject(it) }?.number("retry_after")?.asLongExact()
        val fromHeader = header?.trim()?.toLongOrNull()
        val seconds = fromBody ?: fromHeader ?: DEFAULT_RETRY_AFTER_S.toLong()
        return seconds.coerceIn(1L, MAX_RETRY_AFTER_S.toLong()).toInt()
    }

    /** The body as UTF-8 text, at most [MAX_RESPONSE_BYTES] (null if unreadable). */
    private fun readLimited(response: Response): String? = try {
        val source = response.body.source()
        source.request(MAX_RESPONSE_BYTES + 1L)
        val n = minOf(source.buffer.size, MAX_RESPONSE_BYTES.toLong())
        source.buffer.readString(n, StandardCharsets.UTF_8)
    } catch (_: IOException) {
        null
    }

    companion object {
        /** The laptop refuses bodies over 2 KiB. */
        const val MAX_BODY_BYTES = 2 * 1024
        const val MAX_RESPONSE_BYTES = 16 * 1024
        const val MAX_REFUSED_TEXT = 500
        const val DEFAULT_RETRY_AFTER_S = 60
        const val MAX_RETRY_AFTER_S = 3600
        private val JSON = "application/json".toMediaType()
    }
}
