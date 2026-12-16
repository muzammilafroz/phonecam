package io.github.muzammilafroz.phonecam.core.net

import io.github.muzammilafroz.phonecam.core.ip
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AddressPolicyTest {
    private val hotspot = LocalInterface("wlan1", ip("192.168.43.1"), 24)
    private val wifi = LocalInterface("wlan0", ip("10.42.0.17"), 24, isWifi = true)
    private val cellular = LocalInterface("rmnet_data0", ip("100.64.12.34"), 30, isCellularOrVpn = true)
    private val loopback = LocalInterface("lo", ip("127.0.0.1"), 8, isLoopback = true)
    private val all = listOf(hotspot, wifi, cellular, loopback)
    private val production = ProductionAddressPolicy()

    private fun refusal(policy: AddressPolicy, host: String, ifaces: List<LocalInterface> = all): AddressRefusal? =
        (policy.check(ip(host), ifaces) as? AddressCheck.Refused)?.reason

    @Test fun productionAllowsHostsOnHotspotAndWifi() {
        assertEquals(AddressCheck.Allowed(ip("192.168.43.5"), hotspot), production.check(ip("192.168.43.5"), all))
        assertEquals(AddressCheck.Allowed(ip("10.42.0.99"), wifi), production.check(ip("10.42.0.99"), all))
    }

    @Test fun productionRefusesLoopbackPublicAndSpecialAddresses() {
        assertEquals(AddressRefusal.LOOPBACK, refusal(production, "127.0.0.1"))
        assertEquals(AddressRefusal.LOOPBACK, refusal(production, "127.0.0.2"))
        assertEquals(AddressRefusal.PUBLIC, refusal(production, "198.51.100.7"))
        assertEquals(AddressRefusal.PUBLIC, refusal(production, "203.0.113.10"))
        assertEquals(AddressRefusal.LINK_LOCAL, refusal(production, "169.254.1.2"))
        assertEquals(AddressRefusal.MULTICAST, refusal(production, "224.0.0.251"))
        assertEquals(AddressRefusal.BROADCAST_OR_RESERVED, refusal(production, "255.255.255.255"))
        assertEquals(AddressRefusal.BROADCAST_OR_RESERVED, refusal(production, "192.168.43.255"))
        assertEquals(AddressRefusal.BROADCAST_OR_RESERVED, refusal(production, "192.168.43.0"))
        assertEquals(AddressRefusal.UNSPECIFIED, refusal(production, "0.0.0.0"))
        assertEquals(AddressRefusal.OWN_ADDRESS, refusal(production, "192.168.43.1"))
    }

    @Test fun productionRefusesHostsOutsideAllowedSubnets() {
        assertEquals(AddressRefusal.NOT_ON_ALLOWED_INTERFACE, refusal(production, "192.168.44.5"))
        assertEquals(AddressRefusal.NOT_ON_ALLOWED_INTERFACE, refusal(production, "172.16.0.5"))
        assertEquals(AddressRefusal.NOT_ON_ALLOWED_INTERFACE, refusal(production, "192.168.43.5", emptyList()))
    }

    @Test fun productionRefusesCellularAndVpnByFlag() {
        // 100.64.12.33 is next to the phone's carrier address: never contact it.
        assertEquals(AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(production, "100.64.12.33"))
        val vpn = LocalInterface("vpn0", ip("10.8.0.2"), 24, isCellularOrVpn = true)
        assertFalse(production.allowsInterface(vpn))
        assertEquals(AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(production, "10.8.0.1", listOf(vpn)))
        // Outside every subnet: simply not on an allowed interface.
        assertEquals(AddressRefusal.NOT_ON_ALLOWED_INTERFACE, refusal(production, "10.9.0.1", listOf(vpn)))
    }

    @Test fun productionRefusesCellularAndVpnByName() {
        val modemNames = listOf(
            "rmnet0", "rmnet_data1", "RMNET_IPA0", "r_rmnet_data0", "ccmni0", "pdp0", "ppp0", "tun0", "clat4",
            "v4-rmnet_data0", "V4-wlan0", "seth_lte0", "sipa_eth0", "wwan0", "ipsec1", "wg0",
        )
        for (name in modemNames) {
            val iface = LocalInterface(name, ip("10.20.30.40"), 24) // not flagged: the name alone must exclude it
            assertFalse(name, production.allowsInterface(iface))
            assertTrue(name, ProductionAddressPolicy.isCarrierOrVpn(iface))
            assertEquals(name, AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(production, "10.20.30.41", listOf(iface)))
        }
        for (name in listOf("wlan0", "wlan1", "ap0", "swlan0", "softap0", "rndis0", "eth0", "ncm0", "usb0")) {
            assertTrue(name, production.allowsInterface(LocalInterface(name, ip("10.20.30.40"), 24)))
        }
    }

    @Test fun aWiderAllowedSubnetNeverReachesIntoTheCarrierNetwork() {
        // A Wi-Fi with a /8 also "contains" the carrier's 10.200.0.0/24, but the phone routes
        // that /24 to the mobile network (more specific route): refuse it.
        val wideWifi = LocalInterface("wlan0", ip("10.1.2.3"), 8, isWifi = true)
        val carrier = LocalInterface("rmnet_data0", ip("10.200.0.9"), 24, isCellularOrVpn = true)
        val unflaggedModem = LocalInterface("r_rmnet_data1", ip("10.201.0.9"), 24)
        val ifaces = listOf(wideWifi, carrier, unflaggedModem)
        assertEquals(AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(production, "10.200.0.10", ifaces))
        assertEquals(AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(production, "10.201.0.10", ifaces))
        assertEquals(AddressCheck.Allowed(ip("10.1.2.50"), wideWifi), production.check(ip("10.1.2.50"), ifaces))
    }

    @Test fun productionRefusesInterfacesWithAnImplausiblyShortPrefix() {
        // No private range is wider than /8: a /0../7 "subnet" would contain nearly every private host.
        for (prefix in 0..7) {
            val iface = LocalInterface("wlan0", ip("10.42.0.17"), prefix)
            assertFalse("/$prefix", production.allowsInterface(iface))
            assertEquals("/$prefix", AddressRefusal.NOT_ON_ALLOWED_INTERFACE, refusal(production, "100.64.0.5", listOf(iface)))
        }
        assertTrue(production.allowsInterface(LocalInterface("wlan0", ip("10.42.0.17"), 8)))
    }

    @Test fun productionRefusesInterfacesThatAreDownLoopbackOrPublic() {
        assertFalse(production.allowsInterface(hotspot.copy(isUp = false)))
        assertFalse(production.allowsInterface(loopback))
        assertFalse(production.allowsInterface(LocalInterface("eth0", ip("203.0.113.5"), 24)))
        assertFalse(production.allowsInterface(LocalInterface("eth0", ip("169.254.3.3"), 16)))
        assertEquals(listOf(hotspot, wifi), production.allowedInterfaces(all))
    }

    @Test fun testPolicyAddsLoopbackAndExtraHosts() {
        val test = TestAddressPolicy(extraHosts = setOf(ip("10.0.2.2")))
        assertTrue(test.check(ip("127.0.0.1"), emptyList()) is AddressCheck.Allowed)
        assertTrue(test.check(ip("127.0.0.20"), all) is AddressCheck.Allowed)
        assertTrue(test.check(ip("10.0.2.2"), emptyList()) is AddressCheck.Allowed)
        assertTrue(test.allowsInterface(loopback))
        // Everything production allows is still allowed, and the rest still refused.
        assertEquals(AddressCheck.Allowed(ip("192.168.43.5"), hotspot), test.check(ip("192.168.43.5"), all))
        assertEquals(AddressRefusal.PUBLIC, refusal(test, "198.51.100.7"))
        assertEquals(AddressRefusal.CARRIER_OR_VPN_NETWORK, refusal(test, "100.64.12.33"))
        assertFalse(test.allowsInterface(cellular))
    }

    @Test fun testPolicyWithoutLoopback() {
        val strict = TestAddressPolicy(allowLoopback = false)
        assertEquals(AddressRefusal.LOOPBACK, refusal(strict, "127.0.0.1"))
        assertFalse(strict.allowsInterface(loopback))
    }

    @Test fun localInterfaceSubnet() {
        assertEquals(Subnet.of(ip("192.168.43.0"), 24), hotspot.subnet)
    }
}
