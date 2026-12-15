package io.github.muzammilafroz.phonecam.core.net

import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import java.io.IOException
import java.net.InetAddress
import java.net.Socket
import java.net.SocketException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import javax.net.SocketFactory

/**
 * Checks one address: is the pinned laptop listening there? (Injectable for tests.)
 *
 * Create every socket with the given `socketFactory`: during a scan it is the group's network
 * factory wrapped so that [ScanCancellation.cancel] closes the socket.
 */
fun interface Probe {
    fun probe(host: Ipv4, port: Int, pin: Fingerprint, timeoutMs: Int, socketFactory: SocketFactory?): Boolean

    companion object {
        /** TCP connect + pinned TLS handshake ([PinnedTls.probe]). */
        @JvmField
        val PINNED_TLS: Probe = Probe { host, port, pin, timeoutMs, factory -> PinnedTls.probe(host, port, pin, timeoutMs, factory) }
    }
}

/**
 * Cancels a running [Discovery.scan] / [Discovery.scanGroups] (thread-safe; cancelling twice is
 * harmless). Cancelling also closes the sockets of the probes still in flight, so no connection
 * attempt outlives the scan (Android 15+ refuses network use once the service has stopped).
 */
class ScanCancellation {
    private val cancelled = AtomicBoolean(false)
    private val sockets = HashSet<Socket>() // guarded by itself

    val isCancelled: Boolean get() = cancelled.get()

    fun cancel() {
        cancelled.set(true)
        val open = synchronized(sockets) { sockets.toList().also { sockets.clear() } }
        open.forEach { closeQuietly(it) }
    }

    /**
     * Remembers a probe's socket so [cancel] can close it. Returns false (and remembers
     * nothing) if the scan was already cancelled: the caller must not use the socket.
     */
    internal fun track(socket: Socket): Boolean = synchronized(sockets) {
        if (cancelled.get()) return false
        sockets.removeAll { it.isClosed } // finished probes; keeps the set at about `parallelism`
        sockets.add(socket)
        true
    }

    private fun closeQuietly(socket: Socket) {
        try {
            socket.close()
        } catch (_: IOException) {
        }
    }
}

/**
 * Hands [delegate]'s sockets to [cancellation] so cancelling the scan closes them. Probes only
 * ever see this wrapper; on Android [delegate] is the Wi-Fi `Network`'s factory or the default.
 */
private class TrackedSocketFactory(private val delegate: SocketFactory, private val cancellation: ScanCancellation) : SocketFactory() {
    private fun tracked(socket: Socket): Socket {
        if (!cancellation.track(socket)) {
            try {
                socket.close()
            } catch (_: IOException) {
            }
            throw SocketException("The scan was cancelled.")
        }
        return socket
    }

    override fun createSocket(): Socket = tracked(delegate.createSocket())
    override fun createSocket(host: String?, port: Int): Socket = tracked(delegate.createSocket(host, port))
    override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
        tracked(delegate.createSocket(host, port, localHost, localPort))
    override fun createSocket(host: InetAddress?, port: Int): Socket = tracked(delegate.createSocket(host, port))
    override fun createSocket(address: InetAddress?, port: Int, localAddress: InetAddress?, localPort: Int): Socket =
        tracked(delegate.createSocket(address, port, localAddress, localPort))
}

/**
 * The hosts to probe on one interface ([iface]). Probes for these hosts must use that
 * interface's network: on Android, the Wi-Fi `Network`'s socket factory for a Wi-Fi interface
 * (brief 5.4), the default factory for the hotspot.
 */
data class ScanGroup(val iface: LocalInterface, val hosts: List<Ipv4>)

/**
 * Where [Discovery.scanGroups] found the laptop: [host] on [iface] (save the interface's name
 * with the host, so the next scan starts there).
 */
data class ScanMatch(val host: Ipv4, val iface: LocalInterface)

/**
 * Finding the laptop again when its address changed (brief 5.4). The pinned certificate
 * identifies it, so no new pairing is needed.
 *
 * The app: [candidatesFor] gives one [ScanGroup] per interface to search, in order;
 * [scanGroups] probes them, each group through its own network's socket factory, and returns
 * the host and its interface. Tests (and the JVM end-to-end tests) may pass their own host list
 * straight to [scan] (e.g. 127.0.0.1–127.0.0.20).
 */
object Discovery {
    const val DEFAULT_TIMEOUT_MS = 350
    const val DEFAULT_PARALLELISM = 32

    /**
     * The hosts to scan on [iface]: the /24 around the phone's own address, intersected with the
     * interface's subnet (so a small hotspot subnet like a /28 stays inside it), without the
     * phone's own address(es), the subnet's network and broadcast addresses, and anything
     * [policy] refuses. Empty if the policy doesn't allow the interface. If [nearHost] (the
     * last known laptop address) is given, the closest addresses come first.
     *
     * @param interfaces all of the phone's interfaces (for the "own address" check).
     */
    @JvmStatic
    @JvmOverloads
    fun candidates(
        iface: LocalInterface,
        policy: AddressPolicy,
        interfaces: List<LocalInterface> = listOf(iface),
        nearHost: Ipv4? = null,
    ): List<Ipv4> {
        if (!policy.allowsInterface(iface)) return emptyList()
        val own = interfaces.map { it.address }.toSet() + iface.address
        val subnet = iface.subnet
        val range = if (iface.prefixLength >= 24) subnet else Subnet.of(iface.address, 24)
        val all = if (interfaces.contains(iface)) interfaces else interfaces + iface
        val out = ArrayList<Ipv4>(256)
        val first = range.network.unsigned
        for (i in 0 until range.size) {
            val host = Ipv4.ofBits((first + i).toInt())
            if (host in own || subnet.isNetworkOrBroadcast(host)) continue
            if (policy.check(host, all) is AddressCheck.Allowed) out.add(host)
        }
        if (nearHost != null) {
            out.sortWith(compareBy<Ipv4>({ kotlin.math.abs(it.unsigned - nearHost.unsigned) }, { it.unsigned }))
        }
        return out
    }

    /**
     * What to scan when the saved address fails (brief 5.4), one [ScanGroup] per interface, in
     * order:
     *
     * 1. The interface where the laptop was last found ([lastInterfaceName]), unless it is now
     *    a Wi-Fi client interface and the pairing did not come from same-Wi-Fi mode (on phones
     *    whose hotspot and Wi-Fi share one name such as `wlan0`, the name alone would otherwise
     *    lead to scanning the home, office or café Wi-Fi). If no allowed interface qualifies,
     *    every allowed interface that is not a Wi-Fi client is used instead: the hotspot that
     *    came back under another name, or USB tethering. (A wired Ethernet LAN on the phone, rare,
     *    would qualify too: the app may mark it `isWifi` if it must be excluded.)
     * 2. Only if the pairing came from same-Wi-Fi mode ([pairedOnWifi]): the Wi-Fi interfaces.
     *
     * A host appears once (in its first group); empty groups are left out; at most [maxHosts]
     * hosts in all.
     */
    @JvmStatic
    @JvmOverloads
    fun candidatesFor(
        interfaces: List<LocalInterface>,
        policy: AddressPolicy,
        lastInterfaceName: String?,
        lastHost: Ipv4?,
        pairedOnWifi: Boolean,
        maxHosts: Int = 1024,
    ): List<ScanGroup> {
        val allowed = policy.allowedInterfaces(interfaces)
        val primary = allowed.filter { lastInterfaceName != null && it.name == lastInterfaceName && (!it.isWifi || pairedOnWifi) }
            .ifEmpty { allowed.filter { !it.isWifi } }
        val ordered = LinkedHashSet<LocalInterface>(primary)
        if (pairedOnWifi) ordered.addAll(allowed.filter { it.isWifi })
        val seen = HashSet<Ipv4>()
        val groups = ArrayList<ScanGroup>()
        for (iface in ordered) {
            if (seen.size >= maxHosts) break
            val hosts = ArrayList<Ipv4>()
            for (host in candidates(iface, policy, interfaces, lastHost)) {
                if (seen.size >= maxHosts) break
                if (seen.add(host)) hosts.add(host)
            }
            if (hosts.isNotEmpty()) groups.add(ScanGroup(iface, hosts))
        }
        return groups
    }

    /**
     * Probes the hosts of [groups] (in order) on [port] and returns the first host whose
     * certificate matches [pin], with its group's interface (null if none, or when cancelled).
     * The probes of a group use [socketFactoryFor] of the group's interface (null = the default
     * factory): on Android, the Wi-Fi `Network`'s socket factory for Wi-Fi interfaces.
     *
     * At most [parallelism] probes run at once (each probe is one connection), each with a
     * connect timeout of [timeoutMs]. Only the given hosts are ever contacted.
     *
     * Blocks the calling thread: run it in the background, while the foreground service runs,
     * and [ScanCancellation.cancel] it before the service stops (that also closes the sockets of
     * probes still in flight). Returns as soon as a match is found or [cancel] is set.
     */
    @JvmStatic
    @JvmOverloads
    fun scanGroups(
        groups: List<ScanGroup>,
        port: Int,
        pin: Fingerprint,
        timeoutMs: Int = DEFAULT_TIMEOUT_MS,
        parallelism: Int = DEFAULT_PARALLELISM,
        socketFactoryFor: (LocalInterface) -> SocketFactory? = { null },
        probe: Probe = Probe.PINNED_TLS,
        cancel: ScanCancellation = ScanCancellation(),
    ): ScanMatch? {
        val tasks = ArrayList<Task>()
        for (group in groups) {
            val factory = socketFactoryFor(group.iface)
            group.hosts.mapTo(tasks) { Task(it, group.iface, factory) }
        }
        val found = run(tasks, port, pin, timeoutMs, parallelism, probe, cancel) ?: return null
        return ScanMatch(found.host, found.iface!!)
    }

    /**
     * Probes a plain list of [candidates] on [port], all through [socketFactory] (null = the
     * default), and returns the first host whose certificate matches [pin] (null if none, or
     * when cancelled). Same rules as [scanGroups]; used by tests with their own lists.
     */
    @JvmStatic
    @JvmOverloads
    fun scan(
        candidates: List<Ipv4>,
        port: Int,
        pin: Fingerprint,
        timeoutMs: Int = DEFAULT_TIMEOUT_MS,
        parallelism: Int = DEFAULT_PARALLELISM,
        socketFactory: SocketFactory? = null,
        probe: Probe = Probe.PINNED_TLS,
        cancel: ScanCancellation = ScanCancellation(),
    ): Ipv4? = run(candidates.map { Task(it, null, socketFactory) }, port, pin, timeoutMs, parallelism, probe, cancel)?.host

    private class Task(val host: Ipv4, val iface: LocalInterface?, val factory: SocketFactory?)

    private fun run(
        tasks: List<Task>,
        port: Int,
        pin: Fingerprint,
        timeoutMs: Int,
        parallelism: Int,
        probe: Probe,
        cancel: ScanCancellation,
    ): Task? {
        require(parallelism >= 1) { "parallelism must be at least 1" }
        if (tasks.isEmpty() || cancel.isCancelled) return null
        // One tracking wrapper per distinct factory: cancelling closes every probe's socket.
        val wrappers = HashMap<SocketFactory?, SocketFactory>()
        val factories = tasks.map { t -> wrappers.getOrPut(t.factory) { TrackedSocketFactory(t.factory ?: SocketFactory.getDefault(), cancel) } }
        val next = AtomicInteger(0)
        val found = AtomicReference<Task?>(null)
        val workers = minOf(parallelism, tasks.size)
        val finished = CountDownLatch(workers)
        val wake = CountDownLatch(1) // released on a match (or when every worker is done)
        repeat(workers) { n ->
            val t = Thread({
                try {
                    while (!cancel.isCancelled && found.get() == null) {
                        val i = next.getAndIncrement()
                        if (i >= tasks.size) break
                        val task = tasks[i]
                        val ok = try {
                            probe.probe(task.host, port, pin, timeoutMs, factories[i])
                        } catch (_: Exception) {
                            false
                        }
                        if (ok && !cancel.isCancelled && found.compareAndSet(null, task)) wake.countDown()
                    }
                } finally {
                    finished.countDown()
                    if (finished.count == 0L) wake.countDown()
                }
            }, "PhoneCam-scan-$n")
            t.isDaemon = true
            t.start()
        }
        // Wait for a match, the end of the scan, or cancellation (checked every 50 ms).
        while (!wake.await(50, TimeUnit.MILLISECONDS)) {
            if (cancel.isCancelled) return null
        }
        return if (cancel.isCancelled) null else found.get()
    }
}
