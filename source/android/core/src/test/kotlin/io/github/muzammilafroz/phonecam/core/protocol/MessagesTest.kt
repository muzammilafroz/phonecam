package io.github.muzammilafroz.phonecam.core.protocol

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MessagesTest {
    @Test fun helloMatchesTheProtocol() {
        val text = ClientMessages.hello("tok\"en", "Pixel 9 (app)", "PhoneCam-Android/1.0.0 (Android 16; Pixel 9)")
        assertEquals(
            """{"type":"hello","version":1,"token":"tok\"en","client":{"name":"Pixel 9 (app)","ua":"PhoneCam-Android/1.0.0 (Android 16; Pixel 9)"}}""",
            text,
        )
        val parsed = Json.parseObject(text)!!
        assertEquals("tok\"en", parsed.string("token"))
        assertEquals(1, parsed.number("version")!!.asIntExact())
        assertEquals("Pixel 9 (app)", (parsed["client"] as JsonValue.Obj).string("name"))
    }

    @Test fun stateMessages() {
        assertEquals("""{"type":"state","state":"live","camera":"Back camera"}""", ClientMessages.state(true, "Back camera"))
        assertEquals("""{"type":"state","state":"paused","camera":""}""", ClientMessages.state(false, ""))
        val long = ClientMessages.state(true, "x".repeat(200))
        assertEquals("x".repeat(80), Json.parseObject(long)!!.string("camera"))
        assertEquals("a b", Json.parseObject(ClientMessages.state(true, "a\n\u0000b"))!!.string("camera"))
    }

    @Test fun pingAndPairBody() {
        assertEquals("""{"type":"ping","t":123456789}""", ClientMessages.ping(123_456_789L))
        assertEquals("""{"code":"Abc_123-xyz","name":"Pixel 9 (app)"}""", ClientMessages.pairRequest("Abc_123-xyz", "Pixel 9 (app)"))
    }

    @Test fun parsesWelcome() {
        val m = ServerMessage.parse("""{"type":"welcome","laptop":"test-laptop","device_name":"Pixel (app)","width":1920,"height":1080,"fps":24,"max_in_flight":3}""")
        assertEquals(ServerMessage.Welcome("test-laptop", "Pixel (app)", VideoFormat(1920, 1080, 24, 3)), m)
    }

    @Test fun sanitisesWelcomeLikeAppJs() {
        fun fmt(json: String) = (ServerMessage.parse(json) as ServerMessage.Welcome).format
        assertEquals(VideoFormat.DEFAULT, fmt("""{"type":"welcome"}"""))
        assertEquals(VideoFormat(1280, 720, 30, 2), fmt("""{"type":"welcome","width":0,"height":720,"fps":30}"""))
        // An invalid height drops BOTH sides to the default (keeps the aspect ratio sane).
        assertEquals(VideoFormat(1280, 720, 15, 2), fmt("""{"type":"welcome","width":1920,"height":5000,"fps":15}"""))
        assertEquals(VideoFormat(640, 480, 30, 2), fmt("""{"type":"welcome","width":640,"height":480,"fps":0,"max_in_flight":17}"""))
        assertEquals(VideoFormat(640, 480, 30, 2), fmt("""{"type":"welcome","width":640,"height":480,"fps":61,"max_in_flight":0}"""))
        assertEquals(VideoFormat(1280, 720, 30, 2), fmt("""{"type":"welcome","width":"1920","height":true,"fps":"30","max_in_flight":null}"""))
        assertEquals(VideoFormat(1280, 720, 30, 16), fmt("""{"type":"welcome","width":12.5,"height":720,"fps":30.5,"max_in_flight":16}"""))
        assertEquals(VideoFormat(4096, 16, 60, 1), fmt("""{"type":"welcome","width":4096,"height":16,"fps":60,"max_in_flight":1}"""))
        assertEquals(VideoFormat(1280, 720, 1, 2), fmt("""{"type":"welcome","width":15,"height":720,"fps":1}"""))
    }

    @Test fun welcomeNamesAreCleaned() {
        val m = ServerMessage.parse("""{"type":"welcome","laptop":"  my\u0000\nlaptop  ","device_name":${Json.quote("y".repeat(100))}}""") as ServerMessage.Welcome
        assertEquals("my laptop", m.laptop)
        assertEquals(80, m.deviceName.length)
        assertEquals("", (ServerMessage.parse("""{"type":"welcome","laptop":5}""") as ServerMessage.Welcome).laptop)
    }

    @Test fun parsesOtherMessages() {
        assertEquals(ServerMessage.Ack(true, null), ServerMessage.parse("""{"type":"ack","ok":true}"""))
        assertEquals(ServerMessage.Ack(false, "bad_frame"), ServerMessage.parse("""{"type":"ack","ok":false,"reason":"bad_frame"}"""))
        assertEquals(ServerMessage.Ack(false, null), ServerMessage.parse("""{"type":"ack","ok":"yes"}"""))
        assertEquals(ServerMessage.Pong(123.0), ServerMessage.parse("""{"type":"pong","t":123}"""))
        assertEquals(ServerMessage.Pong(null), ServerMessage.parse("""{"type":"pong","t":null}"""))
        assertEquals(ServerMessage.Error("busy"), ServerMessage.parse("""{"type":"error","code":"busy"}"""))
        assertEquals(ServerMessage.Error(""), ServerMessage.parse("""{"type":"error"}"""))
        assertEquals(ServerMessage.Revoked, ServerMessage.parse("""{"type":"revoked"}"""))
        assertEquals(ServerMessage.Replaced, ServerMessage.parse("""{"type":"replaced"}"""))
        assertEquals(ServerMessage.Bye, ServerMessage.parse("""{"type":"bye"}"""))
    }

    @Test fun unknownAndMalformedAreIgnored() {
        for (t in listOf("", "x", "{", "[]", "null", "{\"type\":\"future\"}", "{\"type\":5}", "{}", "{\"type\":\"welcome\"", "\u0000")) {
            assertEquals(t, ServerMessage.Unknown, ServerMessage.parse(t))
        }
    }

    @Test fun formatConstants() {
        assertTrue(VideoFormat.DEFAULT.maxInFlight in VideoFormat.MIN_IN_FLIGHT..VideoFormat.MAX_IN_FLIGHT)
        assertFalse(ClientMessages.hello("t", "n", "u").contains("\n"))
    }
}
