import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    // AGP 9 compiles Kotlin itself: no org.jetbrains.kotlin.android plugin (Square's SDK docs say to leave it out)
}

// The version comes from the release tag (CI passes -PpavilionVersion=1.2.3 for tag android-v1.2.3).
// versionCode = major*10000 + minor*100 + patch, the same formula the server uses (payments/pos_app.py), so a
// newer release always has a bigger code and installs over the old one.
val pavilionVersion = (findProperty("pavilionVersion") as String?) ?: "0.1.0"
val pavilionVersionCode = pavilionVersion.split(".").map { it.toInt() }.let { (major, minor, patch) -> major * 10000 + minor * 100 + patch }

// Release signing: from environment variables (CI) or android/keystore.properties (your machine). Never committed.
val keystoreProps = Properties().apply {
    val file = rootProject.file("keystore.properties")
    if (file.exists()) file.inputStream().use { load(it) }
}
fun signingValue(env: String, prop: String): String? = System.getenv(env)?.takeIf { it.isNotBlank() } ?: keystoreProps.getProperty(prop)

android {
    namespace = "ca.pavilion.pos"
    // Square's SDK needs compileSdk 37. Android's SDK names that platform "android-37.0" (API levels have minor versions
    // now), so it's spelled out here.
    compileSdk {
        version = release(37) { minorApiLevel = 0 }
    }

    defaultConfig {
        applicationId = "ca.pavilion.pos"  // registered with Square with the signing key's SHA-256: don't change it
        minSdk = 28                         // Android 9: what Square's Tap to Pay needs
        targetSdk = 36
        versionCode = pavilionVersionCode
        versionName = pavilionVersion
    }

    signingConfigs {
        create("release") {
            val storePath = signingValue("PAVILION_KEYSTORE", "storeFile")
            if (storePath != null) {
                storeFile = file(storePath)
                storePassword = signingValue("PAVILION_KEYSTORE_PASSWORD", "storePassword")
                keyAlias = signingValue("PAVILION_KEY_ALIAS", "keyAlias")
                keyPassword = signingValue("PAVILION_KEY_PASSWORD", "keyPassword")
            }
        }
    }

    buildTypes {
        release {
            // Square's SDK doesn't support R8/ProGuard: minifying or shrinking breaks payments at runtime (only in
            // release builds), and keep rules don't fix it. Leave both off.
            isMinifyEnabled = false
            isShrinkResources = false
            // Tap to Pay runs on real phones, which are ARM: leave out the x86 native libraries (about 50 MB).
            // Debug builds keep them for the emulator (sandbox tests with Square's simulated reader).
            ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a") }
            if (signingValue("PAVILION_KEYSTORE", "storeFile") != null) signingConfig = signingConfigs.getByName("release")
        }
        debug {
            applicationIdSuffix = ".debug"  // installs next to the release app; Square needs its own signature for it
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        buildConfig = true
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    // Square's Mobile Payments SDK. It pins its own Bouncy Castle: don't add, exclude or force another version.
    implementation(libs.square.mobile.payments)
    // The sandbox's simulated reader: debug builds only (Square: "do not ship in release builds")
    debugImplementation(libs.square.mockreader.ui)

    implementation(libs.androidx.appcompat)
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.webkit)

    testImplementation(libs.junit)
    testImplementation(libs.json)  // the real org.json for unit tests (android.jar only has stubs)
}
