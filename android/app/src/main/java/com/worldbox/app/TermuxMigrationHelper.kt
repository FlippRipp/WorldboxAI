package com.worldbox.app

import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.URL
import java.util.zip.ZipInputStream

data class TermuxProbeResult(
    val saves: Int,
    val worlds: Int,
    val characters: Int,
    val lorebooks: Int,
    val hasProviders: Boolean,
)

object TermuxMigrationHelper {

    fun hasExistingUserData(userDataDir: File): Boolean {
        val savesDir = File(userDataDir, "saves")
        val hasSaves = savesDir.isDirectory && (savesDir.list()?.isNotEmpty() == true)
        val providersDir = File(userDataDir, "providers")
        val hasProviderKey = providersDir.walkTopDown().any { it.isFile && it.name == "config.json" }
        val hasEnv = File(userDataDir, ".env").isFile
        return hasSaves || hasProviderKey || hasEnv
    }

    fun isPortAvailable(port: Int): Boolean {
        return try {
            ServerSocket().use { socket ->
                socket.reuseAddress = true
                socket.bind(InetSocketAddress("127.0.0.1", port))
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    fun pickAvailablePort(preferred: Int = 8321): Int {
        for (p in preferred..(preferred + 15)) {
            if (isPortAvailable(p)) return p
        }
        return preferred
    }

    /**
     * Probes 127.0.0.1:8321 before our embedded engine binds it to detect a
     * running Termux WorldBox instance on the same phone.
     */
    fun probeRunningTermux(port: Int = 8321): TermuxProbeResult? {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("http://127.0.0.1:$port/api/backup/info").openConnection() as HttpURLConnection).apply {
                connectTimeout = 700
                readTimeout = 1000
                requestMethod = "GET"
            }
            if (conn.responseCode !in 200..299) return null
            val json = JSONObject(conn.inputStream.bufferedReader().use { it.readText() })
            if (json.optBoolean("android", false)) return null
            val summary = json.optJSONObject("summary") ?: return null
            TermuxProbeResult(
                saves = summary.optInt("saves", 0),
                worlds = summary.optInt("worlds", 0),
                characters = summary.optInt("characters", 0),
                lorebooks = summary.optInt("lorebooks", 0),
                hasProviders = summary.optBoolean("has_provider_configs", false) || summary.optBoolean("has_env", false),
            )
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    /**
     * Pulls a full backup ZIP directly over loopback from a running Termux WorldBox
     * server using the one-time 6-digit transfer code and extracts it into `userDataDir`.
     */
    fun pullFromTermux(
        code: String,
        userDataDir: File,
        port: Int = 8321,
    ): Int {
        val cleaned = code.trim().replace(" ", "").replace("-", "")
        if (cleaned.length < 4) {
            throw IllegalArgumentException("Please enter the 6-digit transfer code from Termux WorldBox.")
        }
        val url = URL("http://127.0.0.1:$port/api/backup/export?require_code=true&include_secrets=true&migration_code=$cleaned")
        val conn = (url.openConnection() as HttpURLConnection).apply {
            connectTimeout = 5000
            readTimeout = 60000
            requestMethod = "GET"
        }
        try {
            if (conn.responseCode == 403) {
                throw IllegalArgumentException("Invalid or expired transfer code. Generate a fresh code in Termux Settings → Backup & App.")
            }
            if (conn.responseCode !in 200..299) {
                throw IllegalStateException("Termux export failed (HTTP ${conn.responseCode}).")
            }
            return restoreFromZipStream(conn.inputStream, userDataDir)
        } finally {
            conn.disconnect()
        }
    }

    /**
     * Extracts a WorldBox portable backup ZIP (data/ and global/ trees) safely into userDataDir.
     */
    fun restoreFromZipStream(input: InputStream, userDataDir: File): Int {
        userDataDir.mkdirs()
        val canonicalRoot = userDataDir.canonicalPath + File.separator
        var restored = 0
        var sawKnownRoot = false

        ZipInputStream(BufferedInputStream(input)).use { zis ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val entry = zis.nextEntry ?: break
                val name = entry.name
                if (name == "backup_manifest.json") {
                    sawKnownRoot = true
                    zis.closeEntry()
                    continue
                }
                val rel = when {
                    name.startsWith("data/") -> {
                        sawKnownRoot = true
                        name.removePrefix("data/")
                    }
                    name.startsWith("global/") -> {
                        sawKnownRoot = true
                        name.removePrefix("global/")
                    }
                    else -> {
                        zis.closeEntry()
                        continue
                    }
                }
                if (rel.isEmpty() || entry.isDirectory) {
                    zis.closeEntry()
                    continue
                }
                val outFile = File(userDataDir, rel)
                if (!outFile.canonicalPath.startsWith(canonicalRoot)) {
                    throw SecurityException("Blocked unsafe path in backup: $name")
                }
                outFile.parentFile?.mkdirs()
                FileOutputStream(outFile).use { fos ->
                    while (true) {
                        val n = zis.read(buf)
                        if (n <= 0) break
                        fos.write(buf, 0, n)
                    }
                }
                restored++
                zis.closeEntry()
            }
        }
        if (!sawKnownRoot) {
            throw IllegalArgumentException("This ZIP doesn't look like a WorldBox backup.")
        }
        return restored
    }
}
