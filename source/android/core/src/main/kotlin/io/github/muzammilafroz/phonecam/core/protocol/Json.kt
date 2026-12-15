package io.github.muzammilafroz.phonecam.core.protocol

/**
 * A parsed JSON value. The reader is strict (RFC 8259): no comments, no trailing commas, no
 * NaN/Infinity, no single quotes, no leading zeros, no raw control characters in strings.
 */
sealed interface JsonValue {
    data class Str(val value: String) : JsonValue
    data class Num(val value: Double) : JsonValue {
        /** The value as a Long if it is a whole number within ±2^53 (exact in a double), else null. */
        fun asLongExact(): Long? {
            if (value.isNaN() || value.isInfinite() || value != Math.rint(value)) return null
            if (kotlin.math.abs(value) > MAX_SAFE_INTEGER) return null
            return value.toLong()
        }

        /** The value as an Int if it is a whole number that fits, else null. */
        fun asIntExact(): Int? = asLongExact()?.takeIf { it in Int.MIN_VALUE..Int.MAX_VALUE }?.toInt()
    }

    data class Bool(val value: Boolean) : JsonValue
    data object Null : JsonValue
    data class Obj(val members: Map<String, JsonValue>) : JsonValue {
        operator fun get(name: String): JsonValue? = members[name]

        /** The member [name] if it is a string, else null. */
        fun string(name: String): String? = (members[name] as? Str)?.value

        /** The member [name] if it is a number, else null. */
        fun number(name: String): Num? = members[name] as? Num

        /** The member [name] if it is a boolean, else null. */
        fun boolean(name: String): Boolean? = (members[name] as? Bool)?.value
    }

    data class Arr(val items: List<JsonValue>) : JsonValue

    companion object {
        const val MAX_SAFE_INTEGER = 9_007_199_254_740_992.0 // 2^53
    }
}

/**
 * The small JSON writer and reader PhoneCam needs (no JSON library, brief 5.1).
 *
 * Writing: [obj] builds one object (string, number, boolean and null members, plus nested
 * objects). Strings are escaped so the output is always valid JSON and ASCII-safe around the
 * characters that break JavaScript and logs: quotes, backslash, control characters, U+2028,
 * U+2029 and lone surrogates (escaped as `\uXXXX`, which Python's `json` accepts).
 *
 * Reading: [parse] returns null for anything malformed (never throws), with limits on size and
 * nesting depth so a hostile peer can't make it use much memory or stack.
 */
object Json {
    /** Inputs longer than this are refused by [parse]. */
    const val MAX_INPUT_CHARS = 64 * 1024

    /** Deeper nesting is refused by [parse]. */
    const val MAX_DEPTH = 16

    /** Builds a JSON object. */
    class ObjectWriter internal constructor(private val out: StringBuilder) {
        private var first = true

        private fun name(name: String) {
            if (!first) out.append(',')
            first = false
            quoteTo(out, name)
            out.append(':')
        }

        fun put(name: String, value: String?): ObjectWriter = apply {
            name(name)
            if (value == null) out.append("null") else quoteTo(out, value)
        }

        fun put(name: String, value: Long): ObjectWriter = apply {
            name(name)
            out.append(value)
        }

        fun put(name: String, value: Int): ObjectWriter = put(name, value.toLong())

        fun put(name: String, value: Boolean): ObjectWriter = apply {
            name(name)
            out.append(if (value) "true" else "false")
        }

        fun putNull(name: String): ObjectWriter = apply {
            name(name)
            out.append("null")
        }

        /** A nested object member. */
        fun putObject(name: String, block: ObjectWriter.() -> Unit): ObjectWriter = apply {
            name(name)
            out.append('{')
            ObjectWriter(out).block()
            out.append('}')
        }
    }

    /** `{...}` built by [block]. */
    fun obj(block: ObjectWriter.() -> Unit): String {
        val out = StringBuilder(64)
        out.append('{')
        ObjectWriter(out).block()
        out.append('}')
        return out.toString()
    }

    /** [value] as a JSON string literal, quotes included. */
    fun quote(value: String): String = StringBuilder(value.length + 2).also { quoteTo(it, value) }.toString()

    private const val HEX = "0123456789abcdef"

    private fun appendUnicodeEscape(out: StringBuilder, c: Char) {
        val v = c.code
        out.append("\\u").append(HEX[(v shr 12) and 0xF]).append(HEX[(v shr 8) and 0xF])
            .append(HEX[(v shr 4) and 0xF]).append(HEX[v and 0xF])
    }

    private fun quoteTo(out: StringBuilder, value: String) {
        out.append('"')
        var i = 0
        while (i < value.length) {
            val c = value[i]
            when {
                c == '"' -> out.append("\\\"")
                c == '\\' -> out.append("\\\\")
                c == '\n' -> out.append("\\n")
                c == '\r' -> out.append("\\r")
                c == '\t' -> out.append("\\t")
                c == '\b' -> out.append("\\b")
                c == '\u000C' -> out.append("\\f")
                // Written as escapes on purpose: the literal characters are invisible in editors.
                c < ' ' || c == '\u007F' || c == '\u2028' || c == '\u2029' -> appendUnicodeEscape(out, c)
                Character.isHighSurrogate(c) -> {
                    if (i + 1 < value.length && Character.isLowSurrogate(value[i + 1])) {
                        out.append(c).append(value[i + 1])
                        i++
                    } else {
                        appendUnicodeEscape(out, c) // lone high surrogate
                    }
                }
                Character.isLowSurrogate(c) -> appendUnicodeEscape(out, c) // lone low surrogate
                else -> out.append(c)
            }
            i++
        }
        out.append('"')
    }

    /** Parses one JSON value (any type), or returns null if [text] is not valid JSON. */
    fun parse(text: String): JsonValue? {
        if (text.length > MAX_INPUT_CHARS) return null
        return try {
            val reader = Reader(text)
            reader.skipWhitespace()
            val value = reader.readValue(0)
            reader.skipWhitespace()
            if (reader.atEnd()) value else null
        } catch (_: MalformedJson) {
            null
        }
    }

    /** Parses [text] and returns it if it is a JSON object, else null. */
    fun parseObject(text: String): JsonValue.Obj? = parse(text) as? JsonValue.Obj

    private class MalformedJson : Exception() {
        // No stack trace needed: it is only control flow for "invalid input".
        override fun fillInStackTrace(): Throwable = this
    }

    private class Reader(private val s: String) {
        private var pos = 0

        fun atEnd() = pos >= s.length

        private fun fail(): Nothing = throw MalformedJson()

        /**
         * One hex digit of a `\uXXXX` escape: ASCII 0-9, a-f, A-F only (RFC 8259).
         * `Character.digit` would also accept fullwidth and other Unicode digits.
         */
        private fun hexDigit(c: Char): Int = when (c) {
            in '0'..'9' -> c - '0'
            in 'a'..'f' -> c - 'a' + 10
            in 'A'..'F' -> c - 'A' + 10
            else -> fail()
        }

        fun skipWhitespace() {
            while (pos < s.length) {
                when (s[pos]) {
                    ' ', '\t', '\n', '\r' -> pos++
                    else -> return
                }
            }
        }

        fun readValue(depth: Int): JsonValue {
            if (depth > MAX_DEPTH) fail()
            if (pos >= s.length) fail()
            return when (val c = s[pos]) {
                '{' -> readObject(depth)
                '[' -> readArray(depth)
                '"' -> JsonValue.Str(readString())
                't' -> literal("true", JsonValue.Bool(true))
                'f' -> literal("false", JsonValue.Bool(false))
                'n' -> literal("null", JsonValue.Null)
                else -> if (c == '-' || c in '0'..'9') readNumber() else fail()
            }
        }

        private fun literal(word: String, value: JsonValue): JsonValue {
            if (!s.startsWith(word, pos)) fail()
            pos += word.length
            return value
        }

        private fun readObject(depth: Int): JsonValue.Obj {
            pos++ // '{'
            val members = LinkedHashMap<String, JsonValue>()
            skipWhitespace()
            if (pos < s.length && s[pos] == '}') {
                pos++
                return JsonValue.Obj(members)
            }
            while (true) {
                skipWhitespace()
                if (pos >= s.length || s[pos] != '"') fail()
                val name = readString()
                skipWhitespace()
                if (pos >= s.length || s[pos] != ':') fail()
                pos++
                skipWhitespace()
                // Duplicate names: the last one wins, as in Python's json module.
                members[name] = readValue(depth + 1)
                skipWhitespace()
                if (pos >= s.length) fail()
                when (s[pos]) {
                    ',' -> pos++
                    '}' -> {
                        pos++
                        return JsonValue.Obj(members)
                    }
                    else -> fail()
                }
            }
        }

        private fun readArray(depth: Int): JsonValue.Arr {
            pos++ // '['
            val items = ArrayList<JsonValue>()
            skipWhitespace()
            if (pos < s.length && s[pos] == ']') {
                pos++
                return JsonValue.Arr(items)
            }
            while (true) {
                skipWhitespace()
                items.add(readValue(depth + 1))
                skipWhitespace()
                if (pos >= s.length) fail()
                when (s[pos]) {
                    ',' -> pos++
                    ']' -> {
                        pos++
                        return JsonValue.Arr(items)
                    }
                    else -> fail()
                }
            }
        }

        private fun readString(): String {
            pos++ // opening quote
            val out = StringBuilder()
            while (true) {
                if (pos >= s.length) fail()
                val c = s[pos++]
                when {
                    c == '"' -> return out.toString()
                    c == '\\' -> {
                        if (pos >= s.length) fail()
                        when (s[pos++]) {
                            '"' -> out.append('"')
                            '\\' -> out.append('\\')
                            '/' -> out.append('/')
                            'b' -> out.append('\b')
                            'f' -> out.append('\u000C')
                            'n' -> out.append('\n')
                            'r' -> out.append('\r')
                            't' -> out.append('\t')
                            'u' -> {
                                if (pos + 4 > s.length) fail()
                                var v = 0
                                for (k in 0 until 4) {
                                    v = (v shl 4) or hexDigit(s[pos + k])
                                }
                                pos += 4
                                // UTF-16 code units: a surrogate pair written as two escapes
                                // becomes one character again by simply appending both.
                                out.append(v.toChar())
                            }
                            else -> fail()
                        }
                    }
                    c < ' ' -> fail() // raw control characters are not allowed in JSON strings
                    else -> out.append(c)
                }
            }
        }

        private fun readNumber(): JsonValue.Num {
            val start = pos
            if (s[pos] == '-') pos++
            if (pos >= s.length) fail()
            if (s[pos] == '0') {
                pos++
            } else if (s[pos] in '1'..'9') {
                while (pos < s.length && s[pos] in '0'..'9') pos++
            } else {
                fail()
            }
            if (pos < s.length && s[pos] == '.') {
                pos++
                val digitsStart = pos
                while (pos < s.length && s[pos] in '0'..'9') pos++
                if (pos == digitsStart) fail()
            }
            if (pos < s.length && (s[pos] == 'e' || s[pos] == 'E')) {
                pos++
                if (pos < s.length && (s[pos] == '+' || s[pos] == '-')) pos++
                val digitsStart = pos
                while (pos < s.length && s[pos] in '0'..'9') pos++
                if (pos == digitsStart) fail()
            }
            if (pos - start > 64) fail()
            val value = s.substring(start, pos).toDoubleOrNull() ?: fail()
            if (value.isInfinite() || value.isNaN()) fail()
            return JsonValue.Num(value)
        }
    }
}
