package io.github.muzammilafroz.phonecam.core.tls

import io.github.muzammilafroz.phonecam.core.net.Ipv4
import okhttp3.Authenticator
import okhttp3.ConnectionSpec
import okhttp3.CookieJar
import okhttp3.Dns
import okhttp3.EventListener
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.TlsVersion
import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.net.UnknownHostException
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.time.Duration
import javax.net.SocketFactory
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLEngine
import javax.net.ssl.SSLSession
import javax.net.ssl.SSLSocket
import javax.net.ssl.X509ExtendedTrustManager

/**
 * Thrown by [PinnedTrustManager] when the server's certificate is not the pinned one. Code
 * that catches TLS errors looks for it in the cause chain to tell "wrong laptop / the laptop's
 * certificate changed" apart from network trouble (see [isPinMismatch]).
 */
class PinMismatchException(message: String) : CertificateException(message)

/**
 * Trusts exactly one certificate: the one whose SHA-256 (of the leaf's DER bytes) equals the
 * pin. Validity dates, names and the rest of the chain are ignored on purpose: the laptop's
 * certificate is self-signed and names only `localhost`/`127.0.0.1`, never the hotspot IP.
 * No system CAs are involved at all.
 *
 * Extends [X509ExtendedTrustManager] so Android's TLS stack (Conscrypt) uses it as it is
 * instead of wrapping it with its own (hostname-checking) logic.
 */
class PinnedTrustManager(private val pin: Fingerprint) : X509ExtendedTrustManager() {

    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        if (chain == null || chain.isEmpty()) throw CertificateException("The server sent no certificate.")
        val leaf = chain[0].encoded
        if (!pin.matchesCertificate(leaf)) {
            throw PinMismatchException("The server's certificate is not the pinned PhoneCam certificate.")
        }
    }

    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?, socket: Socket?) =
        checkServerTrusted(chain, authType)

    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?, engine: SSLEngine?) =
        checkServerTrusted(chain, authType)

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?): Unit =
        throw CertificateException("PhoneCam never accepts client certificates.")

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?, socket: Socket?): Unit =
        checkClientTrusted(chain, authType)

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?, engine: SSLEngine?): Unit =
        checkClientTrusted(chain, authType)

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}

/**
 * Accepts a TLS session for ANY host name or IP address, but only if the session's peer
 * (leaf) certificate matches the pin. The trust manager already checked that during the
 * handshake; checking again here means a mistake elsewhere (a different trust manager, a
 * resumed session) can't let another certificate through. Any error means "no".
 */
class PinnedHostnameVerifier(private val pin: Fingerprint) : HostnameVerifier {
    override fun verify(hostname: String?, session: SSLSession?): Boolean = try {
        val certs = session?.peerCertificates
        val leaf = certs?.firstOrNull()
        leaf != null && pin.matchesCertificate(leaf.encoded)
    } catch (_: Exception) {
        false
    }
}

/**
 * Resolves only IPv4 literals, without DNS. PhoneCam never connects to host names: a name in
 * a URL would mean something went wrong (or someone is trying to make the phone look one up).
 */
object Ipv4OnlyDns : Dns {
    override fun lookup(hostname: String): List<InetAddress> {
        val ip = Ipv4.parse(hostname) ?: throw UnknownHostException("PhoneCam only connects to IPv4 addresses.")
        return listOf(ip.toInetAddress())
    }
}

/**
 * Wraps a socket factory so every socket has TCP_NODELAY (Nagle's algorithm off).
 *
 * Why: with Nagle on, the last small TCP segment of each JPEG waits for the laptop's delayed
 * ACK before it is sent: measured +35 ms per frame on Linux loopback, and Windows' delayed-ACK
 * timer is 200 ms, which would cap the frame rate and drag the adaptive quality down. Browsers
 * turn Nagle off too, which is why the web page never had this problem.
 */
class NoDelaySocketFactory(internal val delegate: SocketFactory) : SocketFactory() {
    private fun Socket.noDelay(): Socket = apply { tcpNoDelay = true }

    override fun createSocket(): Socket = delegate.createSocket().noDelay()
    override fun createSocket(host: String?, port: Int): Socket = delegate.createSocket(host, port).noDelay()
    override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
        delegate.createSocket(host, port, localHost, localPort).noDelay()
    override fun createSocket(host: InetAddress?, port: Int): Socket = delegate.createSocket(host, port).noDelay()
    override fun createSocket(address: InetAddress?, port: Int, localAddress: InetAddress?, localPort: Int): Socket =
        delegate.createSocket(address, port, localAddress, localPort).noDelay()
}

/** True if [error] (or one of its causes) is a [PinMismatchException]. */
fun isPinMismatch(error: Throwable?): Boolean {
    var e = error
    var depth = 0
    while (e != null && depth < 16) {
        if (e is PinMismatchException) return true
        // Suppressed exceptions: OkHttp may attach the original failure of an earlier route.
        if (e.suppressed.any { it is PinMismatchException || it.cause is PinMismatchException }) return true
        e = e.cause
        depth++
    }
    return false
}

/**
 * HTTPS/WebSocket clients and probes that trust exactly the pinned laptop certificate
 * (brief 5.8): TLS 1.3/1.2 only, no system CAs, no redirects, no proxy, no cache, no cookies,
 * IPv4 literals only, and TCP_NODELAY on every socket ([NoDelaySocketFactory]).
 */
object PinnedTls {
    const val DEFAULT_CONNECT_TIMEOUT_MS = 5_000L
    const val DEFAULT_READ_TIMEOUT_MS = 10_000L
    const val DEFAULT_WRITE_TIMEOUT_MS = 10_000L

    /** How long [probe] waits for the TLS handshake once the TCP connection is open. */
    const val PROBE_HANDSHAKE_TIMEOUT_MS = 2_000

    /**
     * After the phone sends a WebSocket close frame, the laptop has this long to answer before
     * the socket is cancelled (OkHttp's default is 60 s): nothing lingers once the service stops.
     */
    const val WEBSOCKET_CLOSE_TIMEOUT_MS = 2_000L

    private val TLS_SPEC: ConnectionSpec = ConnectionSpec.Builder(ConnectionSpec.MODERN_TLS)
        .tlsVersions(TlsVersion.TLS_1_3, TlsVersion.TLS_1_2)
        .build()

    /** An `SSLContext` whose only trust decision is [PinnedTrustManager] for [pin]. */
    @JvmStatic
    fun sslContext(pin: Fingerprint): SSLContext {
        val context = SSLContext.getInstance("TLS")
        context.init(null, arrayOf(PinnedTrustManager(pin)), null)
        return context
    }

    /**
     * An OkHttpClient for the laptop with certificate [pin].
     *
     * @param socketFactory sockets for a specific network (on Android: the Wi-Fi `Network`'s
     *   socket factory); null = the default factory (the hotspot interface is reached that way),
     *   never [base]'s factory (which might be bound to another network).
     * @param base an existing client to derive from (shares its dispatcher and connection pool;
     *   its timeouts are kept, everything security-related is replaced). Its interceptors,
     *   network interceptors, event listener and authenticators are dropped: none of them may
     *   see (or log, or resend) the pairing request, whose body holds the single-use code, or
     *   the `hello` with the token. Null = defaults.
     */
    @JvmStatic
    @JvmOverloads
    fun client(pin: Fingerprint, socketFactory: SocketFactory? = null, base: OkHttpClient? = null): OkHttpClient {
        val trustManager = PinnedTrustManager(pin)
        val context = SSLContext.getInstance("TLS")
        context.init(null, arrayOf(trustManager), null)
        val builder = base?.newBuilder() ?: OkHttpClient.Builder()
            .connectTimeout(Duration.ofMillis(DEFAULT_CONNECT_TIMEOUT_MS))
            .readTimeout(Duration.ofMillis(DEFAULT_READ_TIMEOUT_MS))
            .writeTimeout(Duration.ofMillis(DEFAULT_WRITE_TIMEOUT_MS))
        builder.interceptors().clear()
        builder.networkInterceptors().clear()
        builder
            .eventListener(EventListener.NONE)
            .authenticator(Authenticator.NONE)
            .proxyAuthenticator(Authenticator.NONE)
            .webSocketCloseTimeout(Duration.ofMillis(WEBSOCKET_CLOSE_TIMEOUT_MS))
            .sslSocketFactory(context.socketFactory, trustManager)
            .hostnameVerifier(PinnedHostnameVerifier(pin))
            .connectionSpecs(listOf(TLS_SPEC))          // no CLEARTEXT
            .protocols(listOf(Protocol.HTTP_1_1))       // the laptop's aiohttp speaks HTTP/1.1
            .followRedirects(false)
            .followSslRedirects(false)
            .cache(null)
            .cookieJar(CookieJar.NO_COOKIES)
            .proxy(Proxy.NO_PROXY)                       // a Wi-Fi proxy must never see our traffic
            .dns(Ipv4OnlyDns)
            // A pairing code is single use: never resend a request on a new connection.
            .retryOnConnectionFailure(false)
        val sockets = socketFactory ?: SocketFactory.getDefault()
        builder.socketFactory(if (sockets is NoDelaySocketFactory) sockets else NoDelaySocketFactory(sockets))
        return builder.build()
    }

    /**
     * Discovery probe: is the PhoneCam laptop with certificate [pin] listening on
     * [host]:[port]? Opens a TCP connection (at most [timeoutMs]), then does a TLS handshake
     * with the pinned trust manager (at most [PROBE_HANDSHAKE_TIMEOUT_MS] or [timeoutMs],
     * whichever is longer). True only if the handshake succeeds with the pinned certificate.
     * Sends no HTTP request. Never throws.
     */
    @JvmStatic
    @JvmOverloads
    fun probe(host: Ipv4, port: Int, pin: Fingerprint, timeoutMs: Int, socketFactory: SocketFactory? = null): Boolean {
        if (port !in 1..65535) return false
        val factory = socketFactory ?: SocketFactory.getDefault()
        var raw: Socket? = null
        var tls: SSLSocket? = null
        return try {
            raw = factory.createSocket()
            raw.connect(InetSocketAddress(host.toInetAddress(), port), timeoutMs.coerceAtLeast(1))
            raw.soTimeout = maxOf(timeoutMs, PROBE_HANDSHAKE_TIMEOUT_MS)
            tls = sslContext(pin).socketFactory.createSocket(raw, host.toString(), port, true) as SSLSocket
            val wanted = arrayOf("TLSv1.3", "TLSv1.2")
            tls.enabledProtocols = wanted.filter { it in tls.supportedProtocols }.toTypedArray()
            tls.startHandshake()
            PinnedHostnameVerifier(pin).verify(host.toString(), tls.session)
        } catch (_: IOException) {
            false
        } catch (_: RuntimeException) {
            false
        } finally {
            try {
                tls?.close() ?: raw?.close()
            } catch (_: IOException) {
            }
        }
    }
}
