package io.github.muzammilafroz.phonecam.core.net

/**
 * One IPv4 address of one of the phone's network interfaces, as the app sees it.
 *
 * The app fills these from `NetworkInterface` plus `ConnectivityManager`: [isCellularOrVpn] is
 * true for every interface named in the `LinkProperties` of a `Network` with
 * `TRANSPORT_CELLULAR` or `TRANSPORT_VPN`; [isWifi] is true for the interface of a
 * `TRANSPORT_WIFI` network (the phone as a Wi-Fi CLIENT). The phone's own hotspot interface is
 * not a Wi-Fi client network, so it has `isWifi = false`. An interface with several IPv4
 * addresses gives one [LocalInterface] per address.
 */
data class LocalInterface(
    val name: String,
    val address: Ipv4,
    val prefixLength: Int,
    val isUp: Boolean = true,
    val isLoopback: Boolean = false,
    val isCellularOrVpn: Boolean = false,
    val isWifi: Boolean = false,
) {
    init {
        require(prefixLength in 0..32) { "prefix length must be 0..32" }
    }

    /** The subnet this address is on. */
    val subnet: Subnet get() = Subnet.of(address, prefixLength)
}

/** Why an address was refused. */
enum class AddressRefusal {
    /** 0.0.0.0/8. */
    UNSPECIFIED,

    /** 127/8 (only the test policy allows it). */
    LOOPBACK,

    /** 169.254/16. */
    LINK_LOCAL,

    /** 224/4. */
    MULTICAST,

    /** 240/4 (including 255.255.255.255) or the network/broadcast address of a subnet. */
    BROADCAST_OR_RESERVED,

    /** Not in 10/8, 172.16/12, 192.168/16 or 100.64/10. */
    PUBLIC,

    /** One of the phone's own addresses. */
    OWN_ADDRESS,

    /** Private, but not inside the subnet of an allowed interface (hotspot or Wi-Fi). */
    NOT_ON_ALLOWED_INTERFACE,

    /**
     * Inside the subnet of a mobile-data or VPN interface. Refused even if a (wider) allowed
     * interface's subnet also contains it: the phone routes it by the more specific route,
     * i.e. to the carrier network or into the VPN.
     */
    CARRIER_OR_VPN_NETWORK,
}

/** The result of [AddressPolicy.check]. */
sealed interface AddressCheck {
    /**
     * The address may be contacted. [iface] is the allowed interface whose subnet contains it;
     * null only when a test policy allowed it without an interface (loopback, extra hosts).
     */
    data class Allowed(val host: Ipv4, val iface: LocalInterface?) : AddressCheck

    data class Refused(val reason: AddressRefusal) : AddressCheck
}

/**
 * Decides which interfaces the app may use and which hosts it may contact (brief 5.3, 5.4).
 * Injectable: production code uses [ProductionAddressPolicy]; the JVM tests use
 * `TestAddressPolicy` (in core's test fixtures, never in the shipped library) so they can talk
 * to 127.0.0.x.
 */
interface AddressPolicy {
    /** True if [iface] may be used to reach the laptop. */
    fun allowsInterface(iface: LocalInterface): Boolean

    /** May [host] be contacted, given the phone's current [interfaces]? */
    fun check(host: Ipv4, interfaces: List<LocalInterface>): AddressCheck

    /** The interfaces of [interfaces] that this policy allows. */
    fun allowedInterfaces(interfaces: List<LocalInterface>): List<LocalInterface> =
        interfaces.filter { allowsInterface(it) }
}

/**
 * The production policy: only private IPv4 hosts inside the subnet of an allowed interface.
 *
 * Allowed interfaces are up, not loopback, have a private IPv4 address and a prefix of at least
 * /[MIN_PREFIX_LENGTH], are not cellular or VPN, and have no name that mobile-data, modem or
 * tunnel interfaces use ([EXCLUDED_NAME_PREFIXES], or `rmnet` anywhere in the name). The phone's
 * carrier address is often in 10/8 or 100.64/10: scanning around it would probe other customers
 * of the mobile network, so those interfaces are never used, even if `ConnectivityManager`
 * didn't flag them (defence in depth: the app's flags are the first line).
 *
 * A host inside the subnet of a refused carrier-like interface is refused too, even when a
 * wider allowed subnet also contains it ([AddressRefusal.CARRIER_OR_VPN_NETWORK]).
 */
open class ProductionAddressPolicy : AddressPolicy {
    override fun allowsInterface(iface: LocalInterface): Boolean {
        if (!iface.isUp || iface.isLoopback) return false
        if (isCarrierOrVpn(iface)) return false
        // No private network is wider than 10/8; a shorter prefix is a misconfiguration and
        // would make "inside the subnet" match almost any private address.
        if (iface.prefixLength < MIN_PREFIX_LENGTH) return false
        return iface.address.isPrivate
    }

    override fun check(host: Ipv4, interfaces: List<LocalInterface>): AddressCheck {
        val refusal = when {
            host.isUnspecified -> AddressRefusal.UNSPECIFIED
            host.isLoopback -> AddressRefusal.LOOPBACK
            host.isLinkLocal -> AddressRefusal.LINK_LOCAL
            host.isMulticast -> AddressRefusal.MULTICAST
            host.isReserved -> AddressRefusal.BROADCAST_OR_RESERVED
            !host.isPrivate -> AddressRefusal.PUBLIC
            interfaces.any { it.address == host } -> AddressRefusal.OWN_ADDRESS
            interfaces.any { isCarrierOrVpn(it) && it.subnet.contains(host) } -> AddressRefusal.CARRIER_OR_VPN_NETWORK
            else -> null
        }
        if (refusal != null) return AddressCheck.Refused(refusal)
        val iface = allowedInterfaces(interfaces).firstOrNull { it.subnet.contains(host) }
            ?: return AddressCheck.Refused(AddressRefusal.NOT_ON_ALLOWED_INTERFACE)
        if (iface.subnet.isNetworkOrBroadcast(host)) {
            return AddressCheck.Refused(AddressRefusal.BROADCAST_OR_RESERVED)
        }
        return AddressCheck.Allowed(host, iface)
    }

    companion object {
        /** The shortest prefix an allowed interface may have (10/8 is the widest private range). */
        const val MIN_PREFIX_LENGTH = 8

        /**
         * Interface name prefixes (lowercase) that are always refused: Qualcomm/MediaTek/Unisoc
         * modems (`rmnet`, `ccmni`, `seth_`, `sipa`), USB/PCIe modems (`wwan`), PPP/PDP
         * contexts, tunnels and VPNs (`tun`, `ipsec`, `wg`), and 464XLAT (`clat`, `v4-`).
         */
        @JvmField
        val EXCLUDED_NAME_PREFIXES: List<String> =
            listOf("rmnet", "ccmni", "pdp", "ppp", "tun", "clat", "v4-", "seth_", "sipa", "wwan", "ipsec", "wg")

        /** Name parts (lowercase) refused anywhere in the name, e.g. `r_rmnet_data0`. */
        @JvmField
        val EXCLUDED_NAME_PARTS: List<String> = listOf("rmnet")

        /** True for an interface of the mobile network or a VPN: by the app's flag or by its name. */
        @JvmStatic
        fun isCarrierOrVpn(iface: LocalInterface): Boolean {
            if (iface.isCellularOrVpn) return true
            val name = iface.name.lowercase(java.util.Locale.ROOT)
            return EXCLUDED_NAME_PREFIXES.any { name.startsWith(it) } || EXCLUDED_NAME_PARTS.any { it in name }
        }
    }
}
