import com.android.build.api.variant.HostTestBuilder

plugins {
    alias(libs.plugins.android.application)
}

android {
    namespace = "io.github.muzammilafroz.phonecam"
    // compileSdk only decides which APIs the code can see; targetSdk decides runtime behaviour.
    // Current AndroidX and OkHttp need compileSdk 37. targetSdk stays 36 (see DESIGN.md).
    compileSdk = 37

    defaultConfig {
        // Never change: phones can only update an app with the same id (and signing key).
        applicationId = "io.github.muzammilafroz.phonecam"
        minSdk = 26
        targetSdk = 36
        versionCode = 1
        versionName = "1.0.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            // No signingConfig: build_apk.sh signs the APK with apksigner (keys never enter Gradle).
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        buildConfig = true
    }
    lint {
        abortOnError = true
        checkReleaseBuilds = true
        // targetSdk stays 36 on purpose (owner decision; brief 3.9): targeting 37 turns on
        // Android 17's local network protection, which needs a new permission and flow.
        disable += "OldTargetApi"
    }
}

// AGP 9 creates JVM unit tests only for the tested build type (debug) by default. The release
// checks (`:app:testReleaseUnitTest`) run them against the release variant too.
androidComponents {
    beforeVariants(selector().withBuildType("release")) { variant ->
        variant.hostTests[HostTestBuilder.UNIT_TEST_TYPE]?.enable = true
    }
}

dependencies {
    implementation(project(":core"))
    implementation(libs.androidx.core)
    implementation(libs.androidx.activity)
    implementation(libs.androidx.lifecycle.service)
    implementation(libs.androidx.lifecycle.runtime)
    implementation(libs.camera.core)
    implementation(libs.camera.camera2)
    implementation(libs.camera.lifecycle)
    testImplementation(libs.junit)
}
