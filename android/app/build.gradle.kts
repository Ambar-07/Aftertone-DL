plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val syncWebApp by tasks.registering(Copy::class) {
    from(rootProject.projectDir.parentFile) {
        include("app.py", "index.html")
    }
    into(layout.projectDirectory.dir("src/main/python"))
}

tasks.configureEach {
    if (name.contains("Python", ignoreCase = true) || name == "preBuild") {
        dependsOn(syncWebApp)
    }
}

android {
    namespace = "com.aftertone.dl"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.aftertone.dl"
        minSdk = 24
        targetSdk = 35
        versionCode = 1
        versionName = "1.0.0"
    }

    flavorDimensions += "abi"
    productFlavors {
        create("universal") {
            dimension = "abi"
            ndk {
                abiFilters += listOf("arm64-v8a", "armeabi-v7a", "x86_64", "x86")
            }
        }
        create("arm64") {
            dimension = "abi"
            ndk {
                abiFilters += listOf("arm64-v8a")
            }
        }
        create("armv7") {
            dimension = "abi"
            ndk {
                abiFilters += listOf("armeabi-v7a")
            }
        }
        create("x86_64") {
            dimension = "abi"
            ndk {
                abiFilters += listOf("x86_64")
            }
        }
    }

    signingConfigs {
        val ksPath = System.getenv("ANDROID_KEYSTORE_PATH")
        if (!ksPath.isNullOrBlank() && file(ksPath).exists()) {
            create("release") {
                storeFile = file(ksPath)
                storePassword = System.getenv("ANDROID_KEYSTORE_PASSWORD") ?: ""
                keyAlias = System.getenv("ANDROID_KEY_ALIAS") ?: ""
                keyPassword = System.getenv("ANDROID_KEY_PASSWORD") ?: ""
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release")
                ?: signingConfigs.getByName("debug")
        }
        debug {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.11"
        val pyBin = System.getenv("CHAQUOPY_BUILD_PYTHON")
        if (!pyBin.isNullOrBlank()) {
            buildPython(pyBin)
        }
        pip {
            val wheelDir = file("wheels").absolutePath
            options("--find-links", wheelDir)
            install("aiohttp==3.9.1")
            install("yarl==1.9.3")
            install("multidict==5.1.0")
            install("frozenlist==1.4.0")
            install("cffi==1.17.1")
            install("cryptography==42.0.8")
            install("pyyaml==6.0.3")
            install("pycryptodome==3.21.0")
            install("protobuf==4.25.6")
            install("pywidevine==1.8.0")
            install("gamdl==5.0")
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.webkit:webkit:1.12.1")
}
