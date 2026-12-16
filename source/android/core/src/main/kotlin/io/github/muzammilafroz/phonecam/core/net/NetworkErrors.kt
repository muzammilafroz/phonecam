package io.github.muzammilafroz.phonecam.core.net

import java.io.InterruptedIOException
import java.net.ConnectException
import java.net.NoRouteToHostException
import java.net.PortUnreachableException
import java.net.SocketTimeoutException

/** A rough classification of a failed connection, for messages and diagnostics. */
enum class UnreachableKind {
    /** Nothing answered in time (the laptop is off the network, or a firewall drops packets). */
    TIMEOUT,

    /** The laptop is there but nothing listens on the port (PhoneCam not running, other port). */
    REFUSED,

    /** No route to the address (wrong network, hotspot off). */
    NO_ROUTE,

    /** Anything else (connection reset, TLS error that isn't a pin mismatch, …). */
    OTHER,
    ;

    companion object {
        /** Classifies [error] by looking at it and its causes. */
        @JvmStatic
        fun of(error: Throwable?): UnreachableKind {
            var e = error
            var depth = 0
            while (e != null && depth < 16) {
                when (e) {
                    is SocketTimeoutException -> return TIMEOUT
                    is NoRouteToHostException -> return NO_ROUTE
                    is PortUnreachableException -> return REFUSED
                    is ConnectException -> {
                        val m = e.message.orEmpty().lowercase()
                        return when {
                            "refused" in m -> REFUSED
                            "timed out" in m || "etimedout" in m -> TIMEOUT
                            "unreachable" in m || "no route" in m -> NO_ROUTE
                            else -> e.cause?.let { of(it) } ?: OTHER
                        }
                    }
                    // OkHttp reports call/connect timeouts as InterruptedIOException("timeout").
                    is InterruptedIOException -> if (e.message?.contains("timeout", ignoreCase = true) == true) return TIMEOUT
                }
                e = e.cause
                depth++
            }
            return OTHER
        }
    }
}
