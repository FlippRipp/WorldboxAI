import java.io.File

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val releaseKeystorePath = System.getenv("WORLDBOX_KEYSTORE_PATH")
val releaseKeystorePassword = System.getenv("WORLDBOX_KEYSTORE_PASSWORD")
val releaseKeyAlias = System.getenv("WORLDBOX_KEY_ALIAS")
val releaseKeyPassword = System.getenv("WORLDBOX_KEY_PASSWORD")
val hasReleaseSigning = !releaseKeystorePath.isNullOrBlank()
    && File(releaseKeystorePath).exists()
    && !releaseKeystorePassword.isNullOrBlank()
    && !releaseKeyAlias.isNullOrBlank()
    && !releaseKeyPassword.isNullOrBlank()

android {
    namespace = "com.worldbox.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.worldbox.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 3
        versionName = "1.2.0"

        buildConfigField(
            "String",
            "GITHUB_REPO",
            "\"FlippRipp/WorldboxAI\""
        )
        buildConfigField(
            "String",
            "GITHUB_BRANCH",
            "\"main\""
        )
        buildConfigField(
            "String",
            "DEFAULT_APK_URL",
            "\"https://github.com/FlippRipp/WorldboxAI/releases/download/ota-latest/WorldBox-arm64.apk\""
        )

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = File(releaseKeystorePath!!)
                storePassword = releaseKeystorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            signingConfig = if (hasReleaseSigning) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    buildFeatures {
        buildConfig = true
    }

    packaging {
        jniLibs {
            // Ensures all native libs (including Chaquopy & mobile-forge .so deps)
            // are extracted cleanly onto disk regardless of device page size.
            useLegacyPackaging = true
        }
    }

    sourceSets {
        getByName("debug") {
            jniLibs.srcDir(layout.buildDirectory.dir("generated/fletJniLibs/debug"))
        }
        getByName("release") {
            jniLibs.srcDir(layout.buildDirectory.dir("generated/fletJniLibs/release"))
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        val customBuildPy = System.getenv("CHAQUOPY_BUILD_PYTHON")
        if (!customBuildPy.isNullOrBlank()) {
            buildPython(customBuildPy)
        }
        pip {
            options("--extra-index-url", "https://pypi.flet.dev")
            install("./shims/fastuuid")
            install("fastapi==0.137.2")
            install("uvicorn==0.49.0")
            install("python-dotenv==1.2.2")
            install("langgraph==1.2.5")
            install("litellm==1.91.5")
            install("pydantic==2.13.4")
            install("websockets==15.0.1")
            install("httpx==0.28.1")
            install("numpy>=1.24.0")
            install("scipy>=1.11.0")
            install("pillow>=10.0.0")
        }
    }
}

// Mirror shared libraries shipped by pypi.flet.dev wheels under opt/lib/*.so
// (libc++_shared, libfreetype, libjpeg, libtiff, libwebp, libyaml, etc.) into
// the APK's jniLibs/arm64-v8a/ so Android's dynamic linker resolves them automatically.
afterEvaluate {
    listOf("debug", "release").forEach { variant ->
        val cap = variant.replaceFirstChar { it.uppercaseChar() }
        val copyTask = tasks.register<Copy>("copyFletSharedLibs$cap") {
            dependsOn("install${cap}PythonRequirements")
            from(layout.buildDirectory.dir("python/pip/$variant/common/opt/lib")) {
                include("*.so", "*.so.*")
            }
            into(layout.buildDirectory.dir("generated/fletJniLibs/$variant/arm64-v8a"))
        }
        tasks.matching { it.name == "merge${cap}JniLibFolders" }.configureEach {
            dependsOn(copyTask)
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("com.google.android.material:material:1.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
}
