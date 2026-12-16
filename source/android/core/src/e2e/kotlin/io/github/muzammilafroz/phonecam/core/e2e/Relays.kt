package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.stream.PhoneCamClient
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import okio.ByteString
import java.io.FilterInputStream
import java.io.FilterOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import javax.net.SocketFactory

/**
 * A recording WebSocket relay in front of the real laptop server, to see what the phone's
 * client really puts on the wire: its `hello` (the laptop ignores `hello.client`, so it can't
 * tell us) and how many frames it has out before an ack. The phone's [PhoneCamClient] connects
 * to the relay (its own throwaway certificate, pinned by the test); the relay opens the
 * matching connection to the harness and forwards every message both ways unchanged, so the
 * real server answers exactly what the client produced. [holdAcks] keeps the laptop's acks
 * back (in order) until [releaseAcks].
 *
 * Holds the token in memory only while relaying; never prints anything.
 */
class RecordingRelay(private val harness: Harness) : AutoCloseable {
    private val cert: HeldCertificate = HeldCertificate.Builder()
        .commonName("PhoneCam e2e relay")
        .addSubjectAlternativeName("localhost")
        .addSubjectAlternativeName("127.0.0.1")
        .ecdsa256()
        .build()
    val pin: Fingerprint = Fingerprint.of(cert.certificate.encoded)
    private val server = MockWebServer()
    private val upstreamClient: OkHttpClient = PinnedTls.client(harness.pin)

    /** Text messages from the phone, in order (the first one is `hello`). */
    val phoneTexts = LinkedBlockingQueue<String>()
    val phoneBinaryCount = AtomicLong()
    @Volatile private var upstream: WebSocket? = null
    private val upstreamReady = CountDownLatch(1)
    @Volatile private var phone: WebSocket? = null
    private val ackLock = Any()
    private var holding = false
    private val heldAcks = ArrayDeque<String>()

    /** Laptop acks held back so far (they are real: the laptop decoded those frames). */
    val heldAckCount: Int get() = synchronized(ackLock) { heldAcks.size }

    /** From now on keep the laptop's acks back instead of passing them to the phone. */
    fun holdAcks() = synchronized(ackLock) { holding = true }

    /** Passes on [n] held acks (all if null), oldest first; with null, stops holding. */
    fun releaseAcks(n: Int? = null) {
        val out = synchronized(ackLock) {
            if (n == null) holding = false
            val count = minOf(n ?: heldAcks.size, heldAcks.size)
            List(count) { heldAcks.removeFirst() }
        }
        out.forEach { phone?.send(it) }
    }

    private fun fromLaptop(text: String) {
        val held = synchronized(ackLock) {
            (holding && text.contains("\"ack\"")).also { if (it) heldAcks.addLast(text) }
        }
        if (!held) phone?.send(text)
    }

    init {
        server.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        server.enqueue(MockResponse.Builder().webSocketUpgrade(PhoneSide()).build())
        server.start(InetAddress.getByName("127.0.0.1"), 0)
    }

    val port: Int get() = server.port

    /** The phone's upgrade request (headers: Origin, User-Agent, Host). */
    fun takeUpgradeRequest(): RecordedRequest =
        server.takeRequest(5, TimeUnit.SECONDS) ?: throw AssertionError("no upgrade request reached the relay")

    private inner class PhoneSide : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            phone = webSocket
            val request = Request.Builder()
                .url("https://${harness.host}:${harness.port}/ws")
                .header("Origin", PhoneCamClient.originFor(harness.host, harness.port))
                .build()
            upstream = upstreamClient.newWebSocket(request, LaptopSide(webSocket) { fromLaptop(it) })
            upstreamReady.countDown()
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            phoneTexts.add(text)
            up()?.send(text)
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            phoneBinaryCount.incrementAndGet()
            up()?.send(bytes)
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(1000, null)
            up()?.close(1000, null)
        }

        private fun up(): WebSocket? {
            upstreamReady.await(5, TimeUnit.SECONDS)
            return upstream
        }
    }

    private class LaptopSide(private val phone: WebSocket, private val onText: (String) -> Unit) : WebSocketListener() {
        override fun onMessage(webSocket: WebSocket, text: String) = onText(text)

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(1000, null)
            phone.close(code, reason)
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            phone.cancel()
        }
    }

    override fun close() {
        upstream?.cancel()
        server.close()
        upstreamClient.dispatcher.executorService.shutdown()
        upstreamClient.connectionPool.evictAll()
    }
}

/**
 * Sockets the test can watch and hold: counts the (encrypted) bytes that arrive, and can hold
 * every write while [holdWrites] is set. Used to keep an OLD connection open at the laptop
 * (its close frame can't leave the phone) so that the laptop's 4409 really reaches a stale
 * connection of the client.
 */
class TapSocketFactory : SocketFactory() {
    private val gate = ReentrantLock()
    private val released = gate.newCondition()
    @Volatile private var holding = false
    val bytesRead = AtomicLong()

    fun holdWrites() {
        holding = true
    }

    fun releaseWrites() {
        gate.withLock {
            holding = false
            released.signalAll()
        }
    }

    override fun createSocket(): Socket = TapSocket()
    override fun createSocket(host: String?, port: Int): Socket = TapSocket().apply { connect(InetSocketAddress(host, port)) }
    override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
        TapSocket().apply { bind(InetSocketAddress(localHost, localPort)); connect(InetSocketAddress(host, port)) }
    override fun createSocket(host: InetAddress?, port: Int): Socket = TapSocket().apply { connect(InetSocketAddress(host, port)) }
    override fun createSocket(address: InetAddress?, port: Int, localAddress: InetAddress?, localPort: Int): Socket =
        TapSocket().apply { bind(InetSocketAddress(localAddress, localPort)); connect(InetSocketAddress(address, port)) }

    private inner class TapSocket : Socket() {
        private var input: InputStream? = null
        private var output: OutputStream? = null

        @Synchronized
        override fun getInputStream(): InputStream = input ?: object : FilterInputStream(super@TapSocket.getInputStream()) {
            override fun read(): Int = super.read().also { if (it >= 0) bytesRead.incrementAndGet() }
            override fun read(b: ByteArray, off: Int, len: Int): Int = super.read(b, off, len).also { if (it > 0) bytesRead.addAndGet(it.toLong()) }
        }.also { input = it }

        @Synchronized
        override fun getOutputStream(): OutputStream = output ?: object : FilterOutputStream(super@TapSocket.getOutputStream()) {
            override fun write(b: Int) {
                waitWhileHeld()
                out.write(b)
            }

            override fun write(b: ByteArray, off: Int, len: Int) {
                waitWhileHeld()
                out.write(b, off, len)
            }

            private fun waitWhileHeld() {
                gate.withLock {
                    while (holding && !isClosed) {
                        try {
                            released.await(20, TimeUnit.MILLISECONDS)
                        } catch (e: InterruptedException) {
                            Thread.currentThread().interrupt()
                            throw IOException("interrupted while held", e)
                        }
                    }
                }
            }
        }.also { output = it }
    }
}
