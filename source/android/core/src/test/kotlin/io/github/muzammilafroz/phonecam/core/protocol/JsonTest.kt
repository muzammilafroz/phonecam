package io.github.muzammilafroz.phonecam.core.protocol

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class JsonTest {
    @Test fun writesObjects() {
        val text = Json.obj {
            put("s", "x")
            put("n", 42L)
            put("i", -7)
            put("b", true)
            put("f", false)
            put("nul", null as String?)
            putNull("z")
            putObject("o") { put("k", "v") }
        }
        assertEquals("""{"s":"x","n":42,"i":-7,"b":true,"f":false,"nul":null,"z":null,"o":{"k":"v"}}""", text)
        assertEquals("{}", Json.obj { })
    }

    @Test fun escapesStrings() {
        assertEquals("\"a\\\"b\\\\c\"", Json.quote("a\"b\\c"))
        assertEquals("\"\\n\\r\\t\\b\\f\"", Json.quote("\n\r\t\b\u000C"))
        assertEquals("\"\\u0000\\u001f\\u007f\"", Json.quote("\u0000\u001F\u007F"))
        assertEquals("\"\\u2028\\u2029\"", Json.quote("\u2028\u2029"))
        assertEquals("\"/\"", Json.quote("/"))
        assertEquals("\"\u00e9\uD83D\uDE00\"", Json.quote("\u00e9\uD83D\uDE00")) // valid pairs stay as they are
        assertEquals("\"\\ud800x\"", Json.quote("\uD800x")) // lone high surrogate
        assertEquals("\"x\\udc00\"", Json.quote("x\uDC00")) // lone low surrogate
        assertEquals("\"\\udc00\\ud800\"", Json.quote("\uDC00\uD800")) // reversed pair = two lone surrogates
    }

    @Test fun spacesAndOtherSeparatorsAreNotEscaped() {
        // Only U+2028/U+2029 (line/paragraph separators) are escaped, never ordinary or other spaces.
        assertEquals("\"a b\u00a0c\u3000d\"", Json.quote("a b\u00a0c\u3000d"))
        assertEquals("\"\\u2028 \\u2029\"", Json.quote("\u2028 \u2029"))
    }

    @Test fun escapedOutputParsesBack() {
        val nasty = "q\"b\\s\u0000\u001F\n\u2028\u2029\uD83D\uDE00\u00e9</script>"
        val parsed = Json.parseObject(Json.obj { put("v", nasty) })
        assertEquals(nasty, parsed!!.string("v"))
    }

    @Test fun parsesValues() {
        val obj = Json.parseObject("""  {"a":"x","n":-1.5e2,"t":true,"f":false,"z":null,"o":{"k":[1,2,{}]},"e":[]}  """)
        assertNotNull(obj)
        obj!!
        assertEquals("x", obj.string("a"))
        assertEquals(-150.0, obj.number("n")!!.value, 0.0)
        assertEquals(true, obj.boolean("t"))
        assertEquals(false, obj.boolean("f"))
        assertEquals(JsonValue.Null, obj["z"])
        assertTrue(obj["o"] is JsonValue.Obj)
        assertNull(obj.string("missing"))
        assertNull(obj.string("n")) // wrong type
    }

    @Test fun parsesEscapes() {
        val obj = Json.parseObject("""{"s":"\"\\\/\b\f\n\r\t\u00e9\ud83d\ude00\u2028"}""")
        assertEquals("\"\\/\b\u000C\n\r\t\u00e9\uD83D\uDE00\u2028", obj!!.string("s"))
    }

    @Test fun unicodeEscapesTakeAsciiHexDigitsOnly() {
        assertEquals("\u00e9\u00E9", Json.parseObject("""{"s":"\u00e9\u00E9"}""")!!.string("s"))
        // Fullwidth digits (U+FF10..) and Arabic-Indic digits are digits to Character.digit, not to JSON.
        assertNull(Json.parse("\"\\u\uFF10\uFF10e9\""))
        assertNull(Json.parse("\"\\u00\u0660\u0661\""))
    }

    @Test fun duplicateKeysLastWins() {
        assertEquals("2", Json.parseObject("""{"a":"1","a":"2"}""")!!.string("a"))
    }

    @Test fun numbers() {
        assertEquals(1280L, (Json.parse("1280") as JsonValue.Num).asLongExact())
        assertEquals(1280, (Json.parse("1280.0") as JsonValue.Num).asIntExact())
        assertNull((Json.parse("12.5") as JsonValue.Num).asLongExact())
        assertNull((Json.parse("1e300") as JsonValue.Num).asLongExact())
        assertNull((Json.parse("3000000000") as JsonValue.Num).asIntExact())
        assertEquals(0L, (Json.parse("-0") as JsonValue.Num).asLongExact())
    }

    @Test fun refusesMalformedInput() {
        val bad = listOf(
            "", " ", "{", "}", "{\"a\"}", "{\"a\":}", "{\"a\":1,}", "[1,]", "{'a':1}", "{a:1}", "{\"a\":1}x",
            "{\"a\":01}", "{\"a\":1.}", "{\"a\":.5}", "{\"a\":1e}", "{\"a\":+1}", "{\"a\":NaN}", "{\"a\":Infinity}",
            "{\"a\":\"x\ny\"}", "{\"a\":\"\\x\"}", "{\"a\":\"\\u12\"}", "{\"a\":\"\\u12g4\"}", "{\"a\":tru}", "nul",
            "{\"a\":\"unterminated}", "{\"a\":1 \"b\":2}", "/*c*/{}", "{\"a\":1e999}", "\"abc", "[", "-",
        )
        for (b in bad) assertNull("should refuse: $b", Json.parse(b))
        assertNull(Json.parseObject("[1,2]")) // valid JSON, not an object
        assertNull(Json.parseObject("\"x\""))
    }

    @Test fun limitsDepthAndSize() {
        val deep = "[".repeat(Json.MAX_DEPTH + 2) + "]".repeat(Json.MAX_DEPTH + 2)
        assertNull(Json.parse(deep))
        val ok = "[".repeat(Json.MAX_DEPTH) + "]".repeat(Json.MAX_DEPTH)
        assertNotNull(Json.parse(ok))
        val huge = "{\"a\":\"" + "x".repeat(Json.MAX_INPUT_CHARS) + "\"}"
        assertNull(Json.parse(huge))
        assertNull(Json.parse("[".repeat(100_000))) // never a stack overflow
    }
}
