package io.github.muzammilafroz.phonecam.net

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import io.github.muzammilafroz.phonecam.core.net.AddressCheck
import io.github.muzammilafroz.phonecam.core.net.AddressPolicy
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.LocalInterface
import java.net.Inet4Address
import java.net.NetworkInterface
import java.net.SocketException
import javax.net.SocketFactory

/**
 * The Android side of the address policy (brief 5.4): the phone's interfaces as core
 * [LocalInterface]s, the Wi-Fi network's socket factory, and a "networks changed" signal.
 *
 * - Interfaces and their IPv4 addresses come from `java.net.NetworkInterface`. The phone's own
 *   hotspot interface only shows up there: it is not a `ConnectivityManager` network.
 * - `isCellularOrVpn` / `isWifi` come from `ConnectivityManager`: the interface named in the
 *   `LinkProperties` of a network with TRANSPORT_CELLULAR or TRANSPORT_VPN, or TRANSPORT_WIFI
 *   (the phone as a Wi-Fi client). The networks are tracked with a network callback (the
 *   non-deprecated replacement for `getAllNetworks`), seeded with the active network so the
 *   very first check already knows the usual mobile-data network. The core policy also refuses
 *   modem and tunnel interfaces by name, as a second line of defence.
 *
 * [interfaces] and [socketFactoryFor] may be called from any thread (discovery runs in the
 * background). [start] and [stop] run on the main thread; [start]'s callback runs there too.
 * Never log what this class returns: addresses describe the user's network.
 */
class LocalNetworks(context: Context) {
    private val cm: ConnectivityManager? = context.getSystemService(ConnectivityManager::class.java)
    private val main = Handler(Looper.getMainLooper())
    private val lock = Any()
    private val networks = HashMap<Network, Info>() // guarded by lock

    private var callback: ConnectivityManager.NetworkCallback? = null
    private var onChanged: (() -> Unit)? = null
    private var lastSignature: String? = null
    private var startedAt = 0L
    private val notifyChanged = Runnable { checkChanged() }

    private enum class Kind { CELLULAR_OR_VPN, WIFI, OTHER }

    /** What we know about one network: its kind and its interface (with IPv4 addresses for change detection). */
    private data class Info(val kind: Kind, val interfaceName: String?, val ipv4: List<String>)

    /**
     * The phone's interfaces now: one [LocalInterface] per IPv4 address of every interface,
     * flagged from the tracked `ConnectivityManager` networks.
     */
    fun interfaces(): List<LocalInterface> {
        val known = snapshot()
        val cellularOrVpn = known.filter { it.kind == Kind.CELLULAR_OR_VPN }.mapNotNull { it.interfaceName }.toSet()
        val wifi = known.filter { it.kind == Kind.WIFI }.mapNotNull { it.interfaceName }.toSet()
        val out = ArrayList<LocalInterface>()
        val all = try {
            NetworkInterface.getNetworkInterfaces()?.toList().orEmpty()
        } catch (_: SocketException) {
            emptyList()
        }
        for (ni in all) {
            val name = ni.name ?: continue
            val up = try {
                ni.isUp
            } catch (_: SocketException) {
                false
            }
            val loopback = try {
                ni.isLoopback
            } catch (_: SocketException) {
                false
            }
            for (ia in ni.interfaceAddresses.orEmpty()) {
                val address = ia?.address as? Inet4Address ?: continue
                val ipv4 = Ipv4.of(address) ?: continue
                val prefix = ia.networkPrefixLength.toInt()
                if (prefix !in 0..32) continue // some devices report nonsense; skip it
                out += LocalInterface(
                    name = name,
                    address = ipv4,
                    prefixLength = prefix,
                    isUp = up,
                    isLoopback = loopback,
                    isCellularOrVpn = name in cellularOrVpn,
                    // An interface that is (also) a mobile/VPN network is never treated as Wi-Fi.
                    isWifi = name in wifi && name !in cellularOrVpn,
                )
            }
        }
        return out
    }

    /**
     * The socket factory for reaching hosts on [iface]: the Wi-Fi `Network`'s factory for a
     * Wi-Fi client interface (same-Wi-Fi mode: the default network may be mobile data), null
     * (= the default factory) for everything else, including the phone's own hotspot.
     */
    fun socketFactoryFor(iface: LocalInterface): SocketFactory? {
        if (!iface.isWifi) return null
        val network = synchronized(lock) {
            networks.entries.firstOrNull { it.value.kind == Kind.WIFI && it.value.interfaceName == iface.name }?.key
        }
        return network?.socketFactory
    }

    /** The socket factory for [host] under [policy] (see [socketFactoryFor]); null if refused. */
    fun socketFactoryForHost(host: Ipv4, policy: AddressPolicy, interfaces: List<LocalInterface> = interfaces()): SocketFactory? {
        val check = policy.check(host, interfaces)
        val iface = (check as? AddressCheck.Allowed)?.iface ?: return null
        return socketFactoryFor(iface)
    }

    /**
     * Starts tracking networks. [changed] runs on the main thread, at most about every 0.5 s,
     * when a network relevant to the laptop appeared, disappeared or changed its interface or
     * IPv4 addresses (not for signal-strength updates). Main thread only.
     */
    fun start(changed: () -> Unit) {
        val manager = cm ?: return
        if (callback != null) return
        onChanged = changed
        seedActiveNetwork(manager)
        // The default request only matches networks with INTERNET and without VPN: widen it, so
        // VPNs (refused) and Wi-Fi networks without internet (same-Wi-Fi mode) are seen too.
        val request = NetworkRequest.Builder()
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        val cb = object : ConnectivityManager.NetworkCallback() {
            override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                update(network) { old -> (old ?: Info(Kind.OTHER, null, emptyList())).copy(kind = kindOf(caps)) }
            }

            override fun onLinkPropertiesChanged(network: Network, lp: LinkProperties) {
                update(network) { old -> (old ?: Info(Kind.OTHER, null, emptyList())).copy(interfaceName = lp.interfaceName, ipv4 = ipv4Of(lp)) }
            }

            override fun onLost(network: Network) {
                synchronized(lock) { networks.remove(network) }
                scheduleCheck()
            }
        }
        startedAt = SystemClock.uptimeMillis()
        try {
            manager.registerNetworkCallback(request, cb, main)
            callback = cb
        } catch (_: RuntimeException) {
            // Too many callbacks (SecurityException/RuntimeException): fall back to the seed only.
        }
        lastSignature = signature()
    }

    /** Stops tracking (main thread). Safe to call twice. */
    fun stop() {
        main.removeCallbacks(notifyChanged)
        onChanged = null
        val cb = callback ?: return
        callback = null
        try {
            cm?.unregisterNetworkCallback(cb)
        } catch (_: RuntimeException) {
        }
    }

    private fun seedActiveNetwork(manager: ConnectivityManager) {
        try {
            val network = manager.activeNetwork ?: return
            val caps = manager.getNetworkCapabilities(network) ?: return
            val lp = manager.getLinkProperties(network)
            synchronized(lock) { networks[network] = Info(kindOf(caps), lp?.interfaceName, lp?.let { ipv4Of(it) }.orEmpty()) }
        } catch (_: RuntimeException) {
        }
    }

    private fun update(network: Network, change: (Info?) -> Info) {
        synchronized(lock) { networks[network] = change(networks[network]) }
        scheduleCheck()
    }

    private fun scheduleCheck() {
        main.removeCallbacks(notifyChanged)
        main.postDelayed(notifyChanged, CHANGE_DEBOUNCE_MS)
    }

    private fun checkChanged() {
        val now = signature()
        if (SystemClock.uptimeMillis() - startedAt < SETTLE_MS) {
            // Right after registering, the callback reports every network that already exists:
            // that is the starting point, not a change (it would start a needless scan).
            lastSignature = now
            return
        }
        if (now == lastSignature) return
        lastSignature = now
        onChanged?.invoke()
    }

    private fun snapshot(): List<Info> = synchronized(lock) { networks.values.toList() }

    private fun signature(): String =
        snapshot().map { "${it.kind}|${it.interfaceName}|${it.ipv4.sorted()}" }.sorted().joinToString(";")

    private fun kindOf(caps: NetworkCapabilities): Kind = when {
        // A VPN may also list its underlying transport (e.g. Wi-Fi): VPN decides.
        caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) -> Kind.CELLULAR_OR_VPN
        caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> Kind.CELLULAR_OR_VPN
        caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> Kind.WIFI
        else -> Kind.OTHER
    }

    private fun ipv4Of(lp: LinkProperties): List<String> =
        lp.linkAddresses.mapNotNull { (it.address as? Inet4Address)?.hostAddress }

    private companion object {
        const val CHANGE_DEBOUNCE_MS = 500L

        /** Callbacks within this time after [start] describe the networks that already exist. */
        const val SETTLE_MS = 1_500L
    }
}
