package io.github.muzammilafroz.phonecam.core.protocol

import io.github.muzammilafroz.phonecam.core.PROTOCOL_VERSION
import io.github.muzammilafroz.phonecam.core.Text

/**
 * The picture format the laptop asked for in `welcome`: frame size, frames per second, and how
 * many frames may be unacknowledged at once.
 */
data class VideoFormat(val width: Int, val height: Int, val fps: Int, val maxInFlight: Int) {
    companion object {
        /** Used until the laptop says otherwise (and when its values are unusable). */
        @JvmField
        val DEFAULT = VideoFormat(width = 1280, height = 720, fps = 30, maxInFlight = 2)

        const val MIN_SIDE = 16
        const val MAX_SIDE = 4096
        const val MIN_FPS = 1
        const val MAX_FPS = 60
        const val MIN_IN_FLIGHT = 1
        const val MAX_IN_FLIGHT = 16
    }
}

/**
 * Builders for every text message the phone sends (brief 4.2, 4.3). All of them produce one
 * JSON object with correctly escaped strings.
 */
object ClientMessages {
    /** The laptop cuts camera labels at 80 characters; cutting here keeps messages small. */
    const val MAX_CAMERA_LABEL = 80

    /** Longest client name / user agent sent in `hello` (the laptop ignores `client`). */
    const val MAX_CLIENT_FIELD = 300

    /**
     * `{"type":"hello","version":1,"token":…,"client":{"name":…,"ua":…}}`. Contains the
     * device token: never log the result.
     */
    fun hello(token: String, clientName: String, userAgent: String): String = Json.obj {
        put("type", "hello")
        put("version", PROTOCOL_VERSION)
        put("token", token)
        putObject("client") {
            put("name", Text.cutCodePoints(clientName, MAX_CLIENT_FIELD))
            put("ua", Text.cutCodePoints(userAgent, MAX_CLIENT_FIELD))
        }
    }

    /** `{"type":"state","state":"live"|"paused","camera":<label, at most 80 characters>}`. */
    fun state(live: Boolean, cameraLabel: String): String = Json.obj {
        put("type", "state")
        put("state", if (live) "live" else "paused")
        put("camera", Text.cutCodePoints(Text.clean(cameraLabel), MAX_CAMERA_LABEL))
    }

    /** `{"type":"ping","t":<t>}`; the laptop echoes `t` in its pong. */
    fun ping(t: Long): String = Json.obj {
        put("type", "ping")
        put("t", t)
    }

    /** The `POST /api/pair` body `{"code":…,"name":…}`. Contains the pairing code: never log it. */
    fun pairRequest(code: String, deviceName: String): String = Json.obj {
        put("code", code)
        put("name", deviceName)
    }
}

/** A message from the laptop (brief 4.3). Unknown or malformed messages become [Unknown]. */
sealed interface ServerMessage {
    /**
     * `welcome`: the laptop accepted our token. [laptop] and [deviceName] are cleaned (no
     * control characters, at most 80 characters, possibly empty). [format] is sanitised like
     * `app.js` `sanitizeVideo`.
     */
    data class Welcome(val laptop: String, val deviceName: String, val format: VideoFormat) : ServerMessage

    /** `ack`: one frame was handled; [ok] is false for a frame the laptop couldn't decode. */
    data class Ack(val ok: Boolean, val reason: String?) : ServerMessage

    /** `pong` with the echoed `t` (null if the laptop sent no usable number). */
    data class Pong(val t: Double?) : ServerMessage

    /** `error` with its code (`timeout`, `bad_hello`, `unauthorized`, `busy`, or a new one). */
    data class Error(val code: String) : ServerMessage

    /** `revoked`: this phone was removed in the laptop's panel. */
    data object Revoked : ServerMessage

    /** `replaced`: a newer session of this pairing (or another phone) took over. */
    data object Replaced : ServerMessage

    /** `bye`: the laptop app is quitting. */
    data object Bye : ServerMessage

    /** Anything else (new message types, malformed JSON): ignored. */
    data object Unknown : ServerMessage

    companion object {
        private const val MAX_NAME = 80
        private const val MAX_CODE = 64

        /** Parses one text message from the laptop. Never throws. */
        @JvmStatic
        fun parse(text: String): ServerMessage {
            val obj = Json.parseObject(text) ?: return Unknown
            return when (obj.string("type")) {
                "welcome" -> Welcome(
                    laptop = cleanName(obj.string("laptop")),
                    deviceName = cleanName(obj.string("device_name")),
                    format = sanitizeFormat(obj),
                )
                "ack" -> Ack(ok = obj.boolean("ok") == true, reason = obj.string("reason")?.let { cleanCode(it) })
                "pong" -> Pong(obj.number("t")?.value)
                "error" -> Error(cleanCode(obj.string("code") ?: ""))
                "revoked" -> Revoked
                "replaced" -> Replaced
                "bye" -> Bye
                else -> Unknown
            }
        }

        /**
         * Like `app.js` `sanitizeVideo`: width and height must both be whole numbers in
         * 16..4096 (otherwise both fall back to 1280×720 so the aspect ratio stays sane), fps a
         * whole number in 1..60 (else 30), max_in_flight a whole number in 1..16 (else 2).
         */
        @JvmStatic
        fun sanitizeFormat(obj: JsonValue.Obj): VideoFormat {
            val d = VideoFormat.DEFAULT
            val w = obj.number("width")?.asIntExact()?.takeIf { it in VideoFormat.MIN_SIDE..VideoFormat.MAX_SIDE }
            val h = obj.number("height")?.asIntExact()?.takeIf { it in VideoFormat.MIN_SIDE..VideoFormat.MAX_SIDE }
            val fps = obj.number("fps")?.asIntExact()?.takeIf { it in VideoFormat.MIN_FPS..VideoFormat.MAX_FPS }
            val inFlight = obj.number("max_in_flight")?.asIntExact()
                ?.takeIf { it in VideoFormat.MIN_IN_FLIGHT..VideoFormat.MAX_IN_FLIGHT }
            val (width, height) = if (w != null && h != null) w to h else d.width to d.height
            return VideoFormat(
                width = width,
                height = height,
                fps = fps ?: d.fps,
                maxInFlight = inFlight ?: d.maxInFlight,
            )
        }

        private fun cleanName(value: String?): String = Text.cutCodePoints(Text.clean(value ?: ""), MAX_NAME)

        private fun cleanCode(value: String): String = Text.cutCodePoints(Text.clean(value), MAX_CODE)
    }
}
