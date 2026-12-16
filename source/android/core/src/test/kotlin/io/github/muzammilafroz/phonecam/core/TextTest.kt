package io.github.muzammilafroz.phonecam.core

import org.junit.Assert.assertEquals
import org.junit.Test

class TextTest {
    @Test fun cleanDropsControlAndFormatCharsAndCollapsesWhitespace() {
        assertEquals("a b c", Text.clean("  a\t\n b\u0000\u0007   c  "))
        assertEquals("ab", Text.clean("a‎b")) // left-to-right mark (format char)
        assertEquals("x y", Text.clean("x y")) // no-break space counts as a space
        assertEquals("ab", Text.clean("a\uD800b")) // lone surrogate dropped
        assertEquals("😀 ok", Text.clean("😀  ok"))
        assertEquals("", Text.clean(" \u0001 "))
    }

    @Test fun cutCodePointsNeverSplitsSurrogatePairs() {
        val emoji = "😀"
        assertEquals("ab", Text.cutCodePoints("abc", 2))
        assertEquals("a$emoji", Text.cutCodePoints("a${emoji}b", 2))
        assertEquals("a", Text.cutCodePoints("a$emoji", 1))
        assertEquals("abc", Text.cutCodePoints("abc", 10))
        assertEquals("", Text.cutCodePoints("abc", 0))
    }

    @Test fun asciiPrintableReplacesNonAscii() {
        assertEquals("Caf? ?", Text.asciiPrintable("Café 😀"))
        assertEquals("ab", Text.asciiPrintable("a\u0001b"))
    }
}
