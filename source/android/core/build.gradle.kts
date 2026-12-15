// Pure Kotlin/JVM: no Android imports. Everything here is unit-tested on the JVM.
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    alias(libs.plugins.kotlin.jvm)
    // Test-only helpers (ManualScheduler, TestAddressPolicy) live in src/testFixtures, so the
    // shipped library can't contain them. Other modules/source sets get them with
    // testImplementation(testFixtures(project(":core"))).
    `java-test-fixtures`
}

java {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
}

kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_17)
        allWarningsAsErrors.set(false)
    }
}

dependencies {
    api(libs.okhttp)
    testImplementation(libs.junit)
    // Test-only: throwaway self-signed certificates and a local HTTPS/WebSocket server.
    testImplementation(libs.okhttp.tls)
    testImplementation(libs.mockwebserver3)
}

tasks.test {
    useJUnit()
    testLogging { events("failed"); exceptionFormat = org.gradle.api.tasks.testing.logging.TestExceptionFormat.FULL }
}
