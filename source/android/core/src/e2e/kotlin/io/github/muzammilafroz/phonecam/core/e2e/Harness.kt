package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.protocol.Json
import io.github.muzammilafroz.phonecam.core.protocol.JsonValue
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import org.junit.Assume
import java.io.BufferedReader
import java.io.File
import java.io.IOException
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.io.Writer
import java.nio.charset.StandardCharsets
import java.util.Collections
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** What `{"cmd":"state"}` reports about the laptop's phone connection. */
data class LaptopState(
    val running: Boolean,
    /** The laptop's `is_streaming()`: a good frame less than 2 s ago and not paused. */
    val streaming: Boolean,
    val connected: Boolean,
    val paused: Boolean,
    /** Good frames in the current phone session. */
    val frames: Int,
    /** Bad frames (acked `bad_frame`) in the current phone session. */
    val dropped: Int,
    val deviceId: String?,
    val cameraLabel: String?,
)

/**
 * One running `source/tests/android_server_harness.py`: the REAL PhoneCam phone server
 * (pairing, WebSocket, peer filter, frame decoder) on a loopback address over TLS, driven with
 * JSON lines on stdin/stdout (see the harness's docstring).
 *
 * The pairing code is read from the harness but NEVER printed (not even in failure messages:
 * [describe] redacts it). The harness log (no codes or tokens by phone_server's rule) goes to
 * a file under build/e2e/logs and its tail is attached to start failures.
 */
class Harness private constructor(
    private val process: Process,
    private val stdin: Writer,
    private val events: LinkedBlockingQueue<JsonValue.Obj>,
    val logFile: File,
    ready: JsonValue.Obj,
) : AutoCloseable {
    val host: Ipv4 = Ipv4.parse(ready.string("host") ?: "") ?: error("ready: bad host")
    val port: Int = ready.number("port")?.asIntExact() ?: error("ready: no port")
    val pin: Fingerprint = Fingerprint.parse(ready.string("fp") ?: "") ?: error("ready: bad fp")
    val laptop: String = ready.string("laptop") ?: ""

    /** The current pairing code. Secret-ish: never print it. */
    @Volatile var code: String = ready.string("code") ?: error("ready: no code")
        private set

    @Volatile var running = true
        private set

    init {
        // The colon-hex form must describe the same certificate (the laptop panel shows it).
        val hex = Fingerprint.parse(ready.string("fp_hex") ?: "")
        check(hex != null && hex.matches(pin)) { "ready: fp and fp_hex disagree" }
    }

    /** `new_code` (optional lifetime in seconds): the old code stops working. Returns the code. */
    fun newCode(ttlS: Number? = null): String {
        send(Json.obj {
            put("cmd", "new_code")
            if (ttlS != null) put("ttl", ttlS.toLong())
        })
        val ev = await("code")
        code = ev.string("code") ?: error("code event without a code")
        return code
    }

    /** `revoke`: the device's sessions get `revoked` + 4403 before this returns. */
    fun revoke(deviceId: String): Boolean {
        send(Json.obj { put("cmd", "revoke"); put("device_id", deviceId) })
        return await("revoked").boolean("removed") == true
    }

    /** The paired devices' ids. */
    fun deviceIds(): List<String> {
        send(Json.obj { put("cmd", "devices") })
        val list = await("devices")["devices"] as? JsonValue.Arr ?: error("devices: no list")
        return list.items.mapNotNull { (it as? JsonValue.Obj)?.string("id") }
    }

    fun state(): LaptopState {
        send(Json.obj { put("cmd", "state") })
        val s = await("state")
        return LaptopState(
            running = s.boolean("running") == true,
            streaming = s.boolean("streaming") == true,
            connected = s.boolean("connected") == true,
            paused = s.boolean("paused") == true,
            frames = s.number("frames")?.asIntExact() ?: -1,
            dropped = s.number("dropped")?.asIntExact() ?: -1,
            deviceId = s.string("device_id"),
            cameraLabel = s.string("camera_label"),
        )
    }

    /** Polls [state] until [condition] holds (real time; the 2 s streaming window is real). */
    fun awaitState(what: String, timeoutMs: Long = 8_000, condition: (LaptopState) -> Boolean): LaptopState {
        val deadline = System.nanoTime() + timeoutMs * 1_000_000
        var last: LaptopState
        while (true) {
            last = state()
            if (condition(last)) return last
            if (System.nanoTime() > deadline) throw AssertionError("laptop state never became '$what' within $timeoutMs ms; last: $last")
            Thread.sleep(40)
        }
    }

    /**
     * True once the server's log (INFO level; never codes, tokens or frames) contains [text].
     * Used where only the server can tell what happened, e.g. a session takeover.
     */
    fun logContains(text: String): Boolean = try {
        logFile.readText().contains(text)
    } catch (_: IOException) {
        false
    }

    /** `quit`: the laptop app shuts down like the real one (phones get `bye` + 1001). */
    fun quit() {
        send(Json.obj { put("cmd", "quit") })
        await("stopped")
        running = false
    }

    /** `restart`: same address, port, certificate and paired phones; a new code. */
    fun restart() {
        val wasRunning = running
        send(Json.obj { put("cmd", "restart") })
        if (wasRunning) await("stopped")
        val ready = await("ready")
        check(ready.number("port")?.asIntExact() == port) { "restart: the port changed" }
        check(Fingerprint.parse(ready.string("fp") ?: "")?.matches(pin) == true) { "restart: the certificate changed" }
        code = ready.string("code") ?: error("ready: no code")
        running = true
    }

    /** Ends the harness: `exit`, then SIGTERM, then SIGKILL. Never throws. */
    override fun close() {
        live.remove(this)
        try {
            stdin.write("{\"cmd\":\"exit\"}\n")
            stdin.flush()
            stdin.close()
        } catch (_: IOException) {
        }
        try {
            if (!process.waitFor(5, TimeUnit.SECONDS)) {
                process.destroy()
                if (!process.waitFor(3, TimeUnit.SECONDS)) process.destroyForcibly().waitFor(3, TimeUnit.SECONDS)
            }
        } catch (_: InterruptedException) {
            process.destroyForcibly()
            Thread.currentThread().interrupt()
        }
    }

    private fun send(line: String) {
        try {
            stdin.write(line)
            stdin.write("\n")
            stdin.flush()
        } catch (e: IOException) {
            throw AssertionError("the harness is gone (exit code ${exitCodeOrNull()}); log: ${logFile.path}", e)
        }
    }

    private fun exitCodeOrNull(): Int? = if (process.isAlive) null else process.exitValue()

    private fun await(event: String, timeoutMs: Long = 15_000): JsonValue.Obj =
        awaitEvent(events, event, timeoutMs) { "harness (exit code ${exitCodeOrNull()}, log ${logFile.path})" }

    companion object {
        private val live: MutableSet<Harness> = Collections.synchronizedSet(LinkedHashSet())
        private var counter = 0

        init {
            // A test JVM that dies early must not leave servers running.
            Runtime.getRuntime().addShutdownHook(Thread {
                synchronized(live) { live.toList() }.forEach { it.process.destroyForcibly() }
            })
        }

        /** Set by build.gradle.kts; the defaults make the tests runnable from an IDE too. */
        val python: String get() = System.getProperty("phonecam.e2e.python") ?: System.getenv("PHONECAM_PYTHON") ?: "python3"
        private val script: File
            get() = File(System.getProperty("phonecam.e2e.harness") ?: "../../tests/android_server_harness.py").absoluteFile
        val workDir: File get() = File(System.getProperty("phonecam.e2e.workDir") ?: "build/e2e").absoluteFile

        /** build/e2e/logs, emptied once per test run (so it holds only this run's logs). */
        private val logsDir: File by lazy { File(workDir, "logs").apply { deleteRecursively(); mkdirs() } }

        /**
         * Starts a harness on [host] ([port] 0 = a free port) and waits for its `ready` line.
         * Fails with a clear message if it can't start, unless PHONECAM_SKIP_E2E=1 (then the
         * test is skipped).
         */
        fun start(name: String, host: String = "127.0.0.1", port: Int = 0): Harness {
            Assume.assumeFalse("PHONECAM_SKIP_E2E=1: end-to-end tests skipped", System.getenv("PHONECAM_SKIP_E2E") == "1")
            val logs = logsDir
            val n = synchronized(this) { ++counter }
            val log = File(logs, "${name.replace(Regex("[^A-Za-z0-9_.-]"), "_")}-$n-$host.log")
            log.delete()
            val cmd = listOf(python, script.path, "--host", host, "--port", port.toString(), "--log-file", log.path, "--verbose")
            val process = try {
                ProcessBuilder(cmd)
                    // The harness logs to --log-file; anything else on stderr (a traceback) goes
                    // there too. Never leave stderr on an unread pipe: it would block the harness.
                    .redirectError(ProcessBuilder.Redirect.appendTo(log))
                    .start()
            } catch (e: IOException) {
                throw AssertionError(startHelp("could not run '$python'", log), e)
            }
            val events = LinkedBlockingQueue<JsonValue.Obj>()
            val reader = Thread({
                try {
                    BufferedReader(InputStreamReader(process.inputStream, StandardCharsets.UTF_8)).use { r ->
                        while (true) {
                            val line = r.readLine() ?: break
                            val obj = Json.parseObject(line) ?: JsonValue.Obj(mapOf("event" to JsonValue.Str("unparsable")))
                            events.add(obj)
                        }
                    }
                } catch (_: IOException) {
                } finally {
                    events.add(EOF)
                }
            }, "harness-stdout-$n")
            reader.isDaemon = true
            reader.start()
            val stdin = OutputStreamWriter(process.outputStream, StandardCharsets.UTF_8)
            // Until the Harness exists and is in [live] (where close() and the shutdown hook
            // find it), this is the only owner of the process: whatever goes wrong here
            // (no ready line, a ready line the constructor rejects, an interrupt), kill it.
            try {
                val ready = try {
                    awaitEvent(events, "ready", 30_000) { "harness" }
                } catch (e: AssertionError) {
                    throw AssertionError(startHelp("the server harness did not start (${e.message})", log), e)
                }
                val harness = try {
                    Harness(process, stdin, events, log, ready)
                } catch (e: RuntimeException) {
                    // error()/check() in the constructor: the message names the field, never its value.
                    throw AssertionError(startHelp("bad ready line: ${e.message}", log), e)
                }
                live.add(harness)
                return harness
            } catch (t: Throwable) {
                process.destroyForcibly()
                throw t
            }
        }

        private fun startHelp(problem: String, log: File): String {
            val tail = try {
                log.readLines().takeLast(25).joinToString("\n    ")
            } catch (_: IOException) {
                "(no log)"
            }
            return "End-to-end tests: $problem.\n" +
                "  Python: $python (set PHONECAM_PYTHON to a Python with the laptop app's requirements:\n" +
                "  pip install -r source/requirements.txt), or set PHONECAM_SKIP_E2E=1 to skip these tests.\n" +
                "  Harness: ${script.path}\n  Log ${log.path}:\n    $tail"
        }

        private val EOF = JsonValue.Obj(mapOf("event" to JsonValue.Str("<eof>")))

        /** The next event named [event]; an `error` event or the end of output fails. */
        private fun awaitEvent(events: LinkedBlockingQueue<JsonValue.Obj>, event: String, timeoutMs: Long, who: () -> String): JsonValue.Obj {
            val deadline = System.nanoTime() + timeoutMs * 1_000_000
            while (true) {
                val left = (deadline - System.nanoTime()) / 1_000_000
                if (left <= 0) throw AssertionError("no '$event' event from the ${who()} within $timeoutMs ms")
                val ev = events.poll(left, TimeUnit.MILLISECONDS) ?: continue
                when (ev.string("event")) {
                    event -> return ev
                    "<eof>" -> {
                        events.add(ev) // every later wait fails at once too
                        throw AssertionError("the ${who()} ended while waiting for '$event'")
                    }
                    "error" -> throw AssertionError("the ${who()} answered an error while waiting for '$event': ${describe(ev)}")
                    else -> throw AssertionError("unexpected event from the ${who()} while waiting for '$event': ${describe(ev)}")
                }
            }
        }

        /** An event for a failure message, without the pairing code. */
        fun describe(ev: JsonValue.Obj): String =
            ev.members.entries.joinToString(", ", "{", "}") { (k, v) ->
                val shown = when {
                    k == "code" -> "<hidden>"
                    v is JsonValue.Str -> v.value
                    v is JsonValue.Num -> v.value.toString()
                    v is JsonValue.Bool -> v.value.toString()
                    else -> v.toString()
                }
                "$k=$shown"
            }
    }
}
