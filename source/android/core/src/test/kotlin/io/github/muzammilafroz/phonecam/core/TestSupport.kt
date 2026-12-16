package io.github.muzammilafroz.phonecam.core

import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import mockwebserver3.MockWebServer
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import java.net.InetAddress

/** Throwaway certificates shaped like the laptop's (ECDSA P-256, SAN only localhost/127.0.0.1). */
object TestCerts {
    val laptop: HeldCertificate by lazy { laptopLike() }
    val other: HeldCertificate by lazy { laptopLike() }

    fun laptopLike(): HeldCertificate = HeldCertificate.Builder()
        .commonName("PhoneCam")
        .addSubjectAlternativeName("localhost")
        .addSubjectAlternativeName("127.0.0.1")
        .ecdsa256()
        .build()

    fun pinOf(cert: HeldCertificate): Fingerprint = Fingerprint.of(cert.certificate.encoded)

    fun serverCertificates(cert: HeldCertificate): HandshakeCertificates =
        HandshakeCertificates.Builder().heldCertificate(cert).build()

    /** An HTTPS MockWebServer presenting [cert], bound to [bindAddress]. */
    fun httpsServer(cert: HeldCertificate = laptop, bindAddress: String = "127.0.0.1"): MockWebServer {
        val server = MockWebServer()
        server.useHttps(serverCertificates(cert).sslSocketFactory())
        server.start(InetAddress.getByName(bindAddress), 0)
        return server
    }
}

fun ip(text: String): Ipv4 = Ipv4.parse(text) ?: error("bad test address $text")

/** Polls [condition] (pumping [scheduler] if given) until true or [timeoutMs] passes. */
fun waitUntil(timeoutMs: Long = 5_000, scheduler: ManualScheduler? = null, condition: () -> Boolean) {
    val deadline = System.nanoTime() + timeoutMs * 1_000_000
    while (true) {
        scheduler?.runPending()
        if (condition()) return
        if (System.nanoTime() > deadline) throw AssertionError("condition not met within $timeoutMs ms")
        Thread.sleep(5)
    }
}
