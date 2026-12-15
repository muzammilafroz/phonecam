package io.github.muzammilafroz.phonecam.core.net

/**
 * A policy for tests only: everything [ProductionAddressPolicy] allows, plus (if
 * [allowLoopback]) all of 127.0.0.0/8 and loopback interfaces, plus every host in [extraHosts]
 * (for example 10.0.2.2, the host machine as seen from an Android emulator).
 *
 * It lives in core's test fixtures (`testImplementation(testFixtures(project(":core")))`), not
 * in the main source set, so release code cannot construct it.
 */
class TestAddressPolicy(
    private val allowLoopback: Boolean = true,
    private val extraHosts: Set<Ipv4> = emptySet(),
) : ProductionAddressPolicy() {
    override fun allowsInterface(iface: LocalInterface): Boolean =
        super.allowsInterface(iface) || (allowLoopback && iface.isUp && iface.address.isLoopback)

    override fun check(host: Ipv4, interfaces: List<LocalInterface>): AddressCheck {
        if (host in extraHosts) return AddressCheck.Allowed(host, interfaces.firstOrNull { it.subnet.contains(host) })
        if (allowLoopback && host.isLoopback) {
            return AddressCheck.Allowed(host, interfaces.firstOrNull { it.address.isLoopback && it.subnet.contains(host) })
        }
        return super.check(host, interfaces)
    }
}
