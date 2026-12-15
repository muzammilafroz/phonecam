// Pure Kotlin/JVM: no Android imports. Everything here is unit-tested on the JVM.
import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import java.time.Duration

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

// ------------------------------------------------------------------ end-to-end tests (brief 9.2)
// src/e2e: core's pairing client, WebSocket client, discovery and StreamController against the
// REAL laptop server (source/tests/android_server_harness.py, started as a Python subprocess on
// loopback). A separate task, NOT part of `test`/`check`: it needs a Python with the laptop app's
// requirements. Run it with
//   PHONECAM_PYTHON=/path/to/python ./gradlew :core:e2eTest     (default python3)
// PHONECAM_SKIP_E2E=1 skips it. It prints one "E2E-METRICS ..." line (wire_fps: transport
// throughput of pre-encoded frames with no 30 fps cap, not the app's frame rate; ack latency),
// also written to build/e2e/E2E-METRICS.txt; harness logs go to build/e2e/logs.
val e2e: SourceSet = sourceSets.create("e2e")

dependencies {
    "e2eImplementation"(project(path))
    "e2eImplementation"(testFixtures(project(path))) // TestAddressPolicy, ManualScheduler
    "e2eImplementation"(libs.junit)
    // Test-only OkHttp modules: throwaway certificates (a wrong pin) and the recording relay
    // that shows what the client's hello really contains (the laptop ignores hello.client).
    "e2eImplementation"(libs.okhttp.tls)
    "e2eImplementation"(libs.mockwebserver3)
}

val e2eHarness: File = layout.projectDirectory.file("../../tests/android_server_harness.py").asFile
val e2ePython: String = providers.environmentVariable("PHONECAM_PYTHON").orElse("python3").get()
val e2eSkip: Boolean = providers.environmentVariable("PHONECAM_SKIP_E2E").orNull == "1"
val e2eWorkDir: File = layout.buildDirectory.dir("e2e").get().asFile

tasks.register<Test>("e2eTest") {
    description = "End-to-end tests against the real PhoneCam laptop server (Python harness)."
    group = LifecycleBasePlugin.VERIFICATION_GROUP
    testClassesDirs = e2e.output.classesDirs
    classpath = e2e.runtimeClasspath
    useJUnit()
    // Strictly after the unit tests when both run: in parallel they would share the CPU and skew
    // the real-time parts (the laptop's 2 s streaming window) and the measured fps.
    mustRunAfter(tasks.test)
    systemProperty("phonecam.e2e.python", e2ePython)
    systemProperty("phonecam.e2e.harness", e2eHarness.absolutePath)
    systemProperty("phonecam.e2e.workDir", e2eWorkDir.absolutePath)
    systemProperty("java.awt.headless", "true") // the synthetic JPEGs are drawn with java.awt
    val skip = e2eSkip // a local copy: the lambda must not capture the build script (configuration cache)
    onlyIf("PHONECAM_SKIP_E2E is not 1") { !skip }
    // The server is a separate Python process whose code and packages Gradle doesn't track:
    // run the tests every time they are asked for, and never take results from the build cache.
    outputs.upToDateWhen { false }
    outputs.cacheIf { false }
    timeout.set(Duration.ofMinutes(10))
    testLogging {
        events("passed", "skipped", "failed", "standard_out")
        exceptionFormat = org.gradle.api.tasks.testing.logging.TestExceptionFormat.FULL
        // build_apk.sh runs Gradle with -q: still show the E2E-METRICS line (the tests print
        // nothing else) and failures.
        quiet { events("failed", "standard_out"); exceptionFormat = org.gradle.api.tasks.testing.logging.TestExceptionFormat.FULL }
    }
}
