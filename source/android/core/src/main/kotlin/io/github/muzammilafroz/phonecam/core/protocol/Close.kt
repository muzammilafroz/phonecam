package io.github.muzammilafroz.phonecam.core.protocol

/** WebSocket close codes used by the laptop (DESIGN.md "WebSocket protocol"). */
object CloseCodes {
    const val NORMAL = 1000
    const val GOING_AWAY = 1001
    const val TOO_BIG = 1009
    const val BAD_HELLO = 4400
    const val UNAUTHORIZED = 4401
    const val REVOKED = 4403
    const val TIMEOUT = 4408
    const val REPLACED = 4409
    const val BUSY = 4423
}

/** Why a connection ended without a close frame from the laptop (or never opened). */
enum class CloseFailure {
    /** TCP/TLS/HTTP-level trouble: refused, reset, no route, DNS (never used), etc. */
    NETWORK,

    /** The TLS handshake failed because the laptop's certificate is not the pinned one. */
    CERTIFICATE_MISMATCH,

    /** The WebSocket didn't open in time. */
    CONNECT_TIMEOUT,

    /** The laptop didn't answer `hello` with `welcome` within 10 s. */
    WELCOME_TIMEOUT,

    /** Nothing at all arrived from the laptop for 15 s after `welcome`: a dead connection. */
    SILENCE,

    /** The laptop answered the upgrade with an HTTP error (see [CloseInfo.httpStatus], e.g. 403). */
    HTTP_REFUSED,
}

/**
 * How one connection ended (brief 4.3). Reported once per connection [generation].
 *
 * @property code the WebSocket close code the laptop sent, or null if there was no close frame
 *   (network failure, timeout, refused upgrade).
 * @property reason the close reason text from the laptop (short, never secret), or null.
 * @property sawRevoked / [sawReplaced] / [sawBye] whether `{"type":"revoked"}` / `replaced` /
 *   `bye` arrived on this connection before it ended (they count even if the close frame was
 *   lost).
 * @property sawErrorCode the code of the last `{"type":"error"}` message, if any.
 * @property failure why it ended without a close frame, or null if the laptop closed it.
 * @property httpStatus the HTTP status of a refused upgrade (with [CloseFailure.HTTP_REFUSED]).
 * @property wasWelcomed whether `welcome` had arrived (the connection was fully up).
 */
data class CloseInfo(
    val generation: Long,
    val code: Int?,
    val reason: String? = null,
    val sawRevoked: Boolean = false,
    val sawReplaced: Boolean = false,
    val sawBye: Boolean = false,
    val sawErrorCode: String? = null,
    val failure: CloseFailure? = null,
    val httpStatus: Int? = null,
    val wasWelcomed: Boolean = false,
)

/** What the app does after a connection ended: the table in brief 4.3. */
enum class CloseAction {
    /** 4401/4403, `revoked`, error `unauthorized`: release the camera, forget the pairing, stop. */
    FORGET_PAIRING,

    /** 4409 or `replaced`: release the camera and stop; no automatic retry. */
    REPLACED,

    /** 4423 or error `busy`: release the camera, no automatic retry; stop after 30 minutes. */
    BUSY,

    /** 1001 or `bye`: the laptop app quit; retry every 10 s. */
    LAPTOP_QUIT,

    /** 4408/4400/1009 (or error `timeout`/`bad_hello`): a bug or network trouble; log, retry with backoff. */
    PROTOCOL_PROBLEM,

    /** The laptop's certificate isn't the pinned one: never accept it silently. */
    CERTIFICATE_CHANGED,

    /** Anything else, including network failures: retry with backoff 1, 2, 4, 8, then 10 s. */
    RETRY,
    ;

    companion object {
        /** The action for [info]. A pure function; the order of the checks is the precedence. */
        @JvmStatic
        fun of(info: CloseInfo): CloseAction {
            val code = info.code
            val error = info.sawErrorCode
            return when {
                info.failure == CloseFailure.CERTIFICATE_MISMATCH -> CERTIFICATE_CHANGED
                code == CloseCodes.UNAUTHORIZED || code == CloseCodes.REVOKED || info.sawRevoked ||
                    error == "unauthorized" -> FORGET_PAIRING
                code == CloseCodes.REPLACED || info.sawReplaced -> REPLACED
                code == CloseCodes.BUSY || error == "busy" -> BUSY
                code == CloseCodes.GOING_AWAY || info.sawBye -> LAPTOP_QUIT
                code == CloseCodes.TIMEOUT || code == CloseCodes.BAD_HELLO || code == CloseCodes.TOO_BIG ||
                    error == "timeout" || error == "bad_hello" -> PROTOCOL_PROBLEM
                else -> RETRY
            }
        }
    }
}
