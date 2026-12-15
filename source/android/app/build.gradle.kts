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
