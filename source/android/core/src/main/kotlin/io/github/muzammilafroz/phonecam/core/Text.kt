package io.github.muzammilafroz.phonecam.core

/** Small text helpers shared by the protocol, pairing and diagnostics code. */
object Text {
    /**
     * [text] with control characters removed, every run of whitespace turned into one space,
     * and trimmed. Format characters (such as right-to-left marks) are dropped too, so a name
     * can't reorder the text around it in a notification.
     */
    fun clean(text: String): String {
        val out = StringBuilder(text.length)
        var pendingSpace = false
        var i = 0
        while (i < text.length) {
            val cp = text.codePointAt(i)
            i += Character.charCount(cp)
            when {
                Character.isWhitespace(cp) || Character.isSpaceChar(cp) -> pendingSpace = out.isNotEmpty()
                Character.isISOControl(cp) -> Unit
                Character.getType(cp) == Character.FORMAT.toInt() -> Unit
                // A lone surrogate is not a character: drop it.
                Character.getType(cp) == Character.SURROGATE.toInt() -> Unit
                else -> {
                    if (pendingSpace) out.append(' ')
                    pendingSpace = false
                    out.appendCodePoint(cp)
                }
            }
        }
        return out.toString()
    }

    /** The first [maxCodePoints] code points of [text]; never splits a surrogate pair. */
    fun cutCodePoints(text: String, maxCodePoints: Int): String {
        require(maxCodePoints >= 0)
        if (text.length <= maxCodePoints) return text
        var count = 0
        var i = 0
        while (i < text.length) {
            if (count == maxCodePoints) return text.substring(0, i)
            i += Character.charCount(text.codePointAt(i))
            count++
        }
        return text
    }

    /** [text] with everything outside printable ASCII replaced by '?' (for HTTP headers). */
    fun asciiPrintable(text: String): String {
        val out = StringBuilder(text.length)
        var i = 0
        while (i < text.length) {
            val cp = text.codePointAt(i)
            i += Character.charCount(cp)
            when {
                cp in 0x20..0x7e -> out.append(cp.toChar())
                Character.isISOControl(cp) -> Unit
                else -> out.append('?')
            }
        }
        return out.toString()
    }
}
