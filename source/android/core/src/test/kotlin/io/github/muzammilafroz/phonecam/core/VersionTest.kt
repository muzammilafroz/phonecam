package io.github.muzammilafroz.phonecam.core

import org.junit.Assert.assertEquals
import org.junit.Test

class VersionTest {
    @Test fun protocolVersionIsOne() = assertEquals(1, PROTOCOL_VERSION)
}
