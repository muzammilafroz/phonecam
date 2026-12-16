package io.github.muzammilafroz.phonecam.core.net

import java.net.Inet4Address
import java.net.InetAddress

/**
 * An IPv4 address. Only [parse] (strict dotted quad) and the int/byte constructors create one,
 * so a value of this type can never be a hostname or an IPv6 address: code that connects to an
 * [Ipv4] never does a DNS lookup.
 *
 * Addresses are not secret, but they are personal-ish (a user's network): never put them in
 * diagnostics.
 */
class Ipv4 private constructor(
    /** The address as a 32-bit big-endian int (`10.0.0.1` = `0x0A000001`). */
    val bits: Int,
) : Comparable<Ipv4> {

    /** The four bytes, most significant first (for `InetAddress.getByAddress`). */
    fun toBytes(): ByteArray = byteArrayOf(
        (bits ushr 24).toByte(), (bits ushr 16).toByte(), (bits ushr 8).toByte(), bits.toByte(),
    )

    /** An `InetAddress` for this address, created without any DNS lookup. */
    fun toInetAddress(): InetAddress = InetAddress.getByAddress(toBytes())

    /** The unsigned value (0..2^32-1), handy for arithmetic and sorting. */
    val unsigned: Long get() = bits.toLong() and 0xFFFF_FFFFL

    /** 10/8, 172.16/12, 192.168/16 (RFC 1918) or 100.64/10 (carrier-grade NAT, RFC 6598). */
    val isPrivate: Boolean
        get() = PRIVATE_RANGES.any { it.contains(this) }

    /** 127/8. */
    val isLoopback: Boolean get() = LOOPBACK.contains(this)

    /** 169.254/16. */
    val isLinkLocal: Boolean get() = LINK_LOCAL.contains(this)

    /** 224/4. */
    val isMulticast: Boolean get() = MULTICAST.contains(this)

    /** 240/4, including the limited broadcast address 255.255.255.255. */
    val isReserved: Boolean get() = RESERVED.contains(this)

    /** 0/8 ("this network"; 0.0.0.0 means "any address"). */
    val isUnspecified: Boolean get() = THIS_NETWORK.contains(this)

    /** The address [delta] steps away (wraps around at the ends of the address space). */
    operator fun plus(delta: Int): Ipv4 = Ipv4(bits + delta)

    override fun compareTo(other: Ipv4): Int = unsigned.compareTo(other.unsigned)
    override fun equals(other: Any?): Boolean = other is Ipv4 && other.bits == bits
    override fun hashCode(): Int = bits

    /** Dotted quad, e.g. `192.168.43.5`. */
    override fun toString(): String =
        "${(bits ushr 24) and 0xFF}.${(bits ushr 16) and 0xFF}.${(bits ushr 8) and 0xFF}.${bits and 0xFF}"

    companion object {
        /**
         * Strict dotted-quad parsing: exactly four decimal parts 0..255, ASCII digits only, no
         * leading zeros (except "0" itself), no whitespace, no signs. Returns null for anything
         * else, including hostnames, IPv6 (bracketed or not) and shorthand like "10.1".
         */
        @JvmStatic
        fun parse(text: String): Ipv4? {
            if (text.length < 7 || text.length > 15) return null
            var bits = 0
            var part = 0
            var digits = 0
            var parts = 0
            var firstDigitZero = false
            for (i in 0..text.length) {
                val c = if (i == text.length) '.' else text[i]
                if (c == '.') {
                    if (digits == 0) return null
                    if (firstDigitZero && digits > 1) return null
                    bits = (bits shl 8) or part
                    parts++
                    if (parts > 4) return null
                    part = 0
                    digits = 0
                } else if (c in '0'..'9') {
                    if (digits == 0) firstDigitZero = c == '0'
                    digits++
                    if (digits > 3) return null
                    part = part * 10 + (c - '0')
                    if (part > 255) return null
                } else {
                    return null
                }
            }
            return if (parts == 4) Ipv4(bits) else null
        }

        /** The address with these 32 bits. */
        @JvmStatic
        fun ofBits(bits: Int): Ipv4 = Ipv4(bits)

        /** An address from 4 bytes (null for any other length). */
        @JvmStatic
        fun ofBytes(bytes: ByteArray): Ipv4? {
            if (bytes.size != 4) return null
            return Ipv4(
                ((bytes[0].toInt() and 0xFF) shl 24) or ((bytes[1].toInt() and 0xFF) shl 16) or
                    ((bytes[2].toInt() and 0xFF) shl 8) or (bytes[3].toInt() and 0xFF),
            )
        }

        /** The IPv4 address of [address], or null if it isn't IPv4. */
        @JvmStatic
        fun of(address: InetAddress): Ipv4? = if (address is Inet4Address) ofBytes(address.address) else null

        private fun net(text: String, prefix: Int) = Subnet.of(parse(text)!!, prefix)

        private val PRIVATE_RANGES = listOf(
            net("10.0.0.0", 8), net("172.16.0.0", 12), net("192.168.0.0", 16), net("100.64.0.0", 10),
        )
        private val LOOPBACK = net("127.0.0.0", 8)
        private val LINK_LOCAL = net("169.254.0.0", 16)
        private val MULTICAST = net("224.0.0.0", 4)
        private val RESERVED = net("240.0.0.0", 4)
        private val THIS_NETWORK = net("0.0.0.0", 8)
    }
}

/**
 * An IPv4 subnet in CIDR form. [network] always has the host bits cleared.
 */
class Subnet private constructor(val network: Ipv4, val prefixLength: Int) {
    /** The netmask as bits (`/24` = `0xFFFFFF00`). */
    val maskBits: Int = maskOf(prefixLength)

    fun contains(address: Ipv4): Boolean = (address.bits and maskBits) == network.bits

    /** Number of addresses in the subnet, network and broadcast included. */
    val size: Long get() = 1L shl (32 - prefixLength)

    /** The broadcast address (all host bits set). */
    val broadcast: Ipv4 get() = Ipv4.ofBits(network.bits or maskBits.inv())

    /**
     * True if [address] is the network or broadcast address of this subnet. /31 and /32 have
     * neither (RFC 3021), so this is always false for them.
     */
    fun isNetworkOrBroadcast(address: Ipv4): Boolean =
        prefixLength <= 30 && (address == network || address == broadcast)

    override fun equals(other: Any?): Boolean =
        other is Subnet && other.network == network && other.prefixLength == prefixLength

    override fun hashCode(): Int = network.hashCode() * 31 + prefixLength
    override fun toString(): String = "$network/$prefixLength"

    companion object {
        /** The subnet of [address] with [prefixLength] bits (host bits of [address] are cleared). */
        @JvmStatic
        fun of(address: Ipv4, prefixLength: Int): Subnet {
            require(prefixLength in 0..32) { "prefix length must be 0..32" }
            return Subnet(Ipv4.ofBits(address.bits and maskOf(prefixLength)), prefixLength)
        }

        private fun maskOf(prefixLength: Int): Int =
            if (prefixLength == 0) 0 else (-1 shl (32 - prefixLength))
    }
}
