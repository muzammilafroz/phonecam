// Versions live in gradle/libs.versions.toml. AGP 9 compiles Kotlin in Android modules
// itself ("built-in Kotlin"); the pure-JVM core module uses the Kotlin JVM plugin.
plugins {
    alias(libs.plugins.android.application) apply false
    alias(libs.plugins.kotlin.jvm) apply false
}
