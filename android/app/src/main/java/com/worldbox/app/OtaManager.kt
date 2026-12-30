package com.worldbox.app

import android.content.Context
import android.util.Log
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.zip.ZipInputStream

data class OtaManifest(
    val commit: String,
    val shortCommit: String,
    val minApkVersion: Int,
    val bundleUrl: String,
    val bundleSha256: String,
    val bundleSize: Long,
    val apkUrl: String,
)

data class ActiveRelease(
    val id: String,
    val commit: String,
    val dir: File,
    val isNewlyApplied: Boolean = false,
)

sealed class OtaCheckResult {
    data class UpToDate(val release: ActiveRelease) : OtaCheckResult()
    data class Updated(val release: ActiveRelease) : OtaCheckResult()
    data class ApkUpdateRequired(val manifest: OtaManifest, val fallbackRelease: ActiveRelease) : OtaCheckResult()
    data class SkippedOffline(val release: ActiveRelease, val reason: String) : OtaCheckResult()
}

class OtaManager(private val context: Context) {

    private val prefs = context.getSharedPreferences("wb_ota_prefs", Context.MODE_PRIVATE)
    val releasesRoot: File = File(context.filesDir, "releases").apply { mkdirs() }
    val userDataDir: File = File(context.filesDir, "user_data").apply { mkdirs() }

    companion object {
        private const val TAG = "WorldBoxOTA"
        private const val KEY_ACTIVE_ID = "active_release_id"
        private const val KEY_ACTIVE_COMMIT = "active_release_commit"
        private const val KEY_LAST_GOOD_ID = "last_good_release_id"
        private const val KEY_LAST_GOOD_COMMIT = "last_good_release_commit"
        private const val KEY_BUNDLED_APK_CODE = "bundled_extracted_apk_code"
        private const val KEY_BUNDLED_COMMIT = "bundled_extracted_commit"
        private const val KEY_BAD_COMMITS = "bad_commits"
        private const val BUNDLED_ASSET_ZIP = "worldbox-ota-bundle.zip"
        private const val BUNDLED_ASSET_MANIFEST = "bundled_manifest.json"
    }

    /**
     * Ensures at least the APK-bundled snapshot is extracted on disk and returns
     * the currently selected release (preferring a previously downloaded OTA release
     * unless this APK itself ships a newer bundled snapshot).
     */
    fun ensureLocalRelease(onStatus: (String, String) -> Unit): ActiveRelease {
        val bundledMeta = readBundledManifest()
        val bundledCommit = bundledMeta?.optString("commit", "bundled") ?: "bundled"
        val bundledId = "bundled-${bundledCommit.take(8)}"
        val bundledDir = File(releasesRoot, bundledId)

        val extractedApkCode = prefs.getInt(KEY_BUNDLED_APK_CODE, -1)
        val extractedBundledCommit = prefs.getString(KEY_BUNDLED_COMMIT, null)
        val needBundledExtract = !isValidReleaseDir(bundledDir)
            || extractedApkCode != BuildConfig.VERSION_CODE
            || extractedBundledCommit != bundledCommit

        if (needBundledExtract) {
            onStatus("Preparing WorldBox…", "Unpacking built-in engine (first run)")
            extractAssetZip(BUNDLED_ASSET_ZIP, bundledDir)
            prefs.edit()
                .putInt(KEY_BUNDLED_APK_CODE, BuildConfig.VERSION_CODE)
                .putString(KEY_BUNDLED_COMMIT, bundledCommit)
                .apply()
            // If no valid active release exists yet (or APK itself was upgraded), activate bundled.
            val currentId = prefs.getString(KEY_ACTIVE_ID, null)
            if (currentId == null || !isValidReleaseDir(File(releasesRoot, currentId)) || extractedApkCode < BuildConfig.VERSION_CODE) {
                prefs.edit()
                    .putString(KEY_ACTIVE_ID, bundledId)
                    .putString(KEY_ACTIVE_COMMIT, bundledCommit)
                    .putString(KEY_LAST_GOOD_ID, bundledId)
                    .putString(KEY_LAST_GOOD_COMMIT, bundledCommit)
                    .apply()
            }
        }

        val activeId = prefs.getString(KEY_ACTIVE_ID, bundledId) ?: bundledId
        val activeCommit = prefs.getString(KEY_ACTIVE_COMMIT, bundledCommit) ?: bundledCommit
        val activeDir = File(releasesRoot, activeId)
        return if (isValidReleaseDir(activeDir)) {
            ActiveRelease(activeId, activeCommit, activeDir)
        } else {
            ActiveRelease(bundledId, bundledCommit, bundledDir)
        }
    }

    /**
     * Checks `ota-latest/manifest.json` on GitHub Releases and downloads/extracts
     * a new OTA bundle if a newer commit is available on `main`.
     */
    fun checkAndApplyUpdate(
        current: ActiveRelease,
        onStatus: (title: String, detail: String, progressPercent: Int?) -> Unit,
    ): OtaCheckResult {
        onStatus("Checking for updates…", "Contacting GitHub Releases", null)
        val manifest = try {
            fetchManifest(BuildConfig.OTA_MANIFEST_URL)
        } catch (e: Exception) {
            Log.w(TAG, "OTA manifest check skipped: ${e.message}")
            return OtaCheckResult.SkippedOffline(current, e.message ?: "Offline")
        }

        if (manifest.minApkVersion > BuildConfig.VERSION_CODE) {
            return OtaCheckResult.ApkUpdateRequired(manifest, current)
        }

        if (manifest.commit == current.commit) {
            return OtaCheckResult.UpToDate(current)
        }

        val badCommits = prefs.getStringSet(KEY_BAD_COMMITS, emptySet()) ?: emptySet()
        if (badCommits.contains(manifest.commit)) {
            Log.w(TAG, "Skipping blacklisted commit ${manifest.shortCommit}")
            return OtaCheckResult.UpToDate(current)
        }

        val targetId = "ota-${manifest.shortCommit}"
        val targetDir = File(releasesRoot, targetId)
        if (!isValidReleaseDir(targetDir)) {
            val tmpZip = File(context.cacheDir, "ota_${manifest.shortCommit}.zip")
            try {
                downloadFile(manifest.bundleUrl, tmpZip, manifest.bundleSize) { downloaded, total ->
                    val pct = if (total > 0) ((downloaded * 100) / total).toInt().coerceIn(0, 100) else null
                    val dlMb = String.format("%.1f", downloaded / (1024.0 * 1024.0))
                    val totMb = if (total > 0) String.format(" / %.1f MB", total / (1024.0 * 1024.0)) else " MB"
                    onStatus("Downloading update (${manifest.shortCommit})…", "$dlMb$totMb", pct)
                }

                onStatus("Verifying update…", "Checking SHA-256 integrity", null)
                val actualSha = sha256File(tmpZip)
                if (manifest.bundleSha256.isNotBlank() && !actualSha.equals(manifest.bundleSha256, ignoreCase = true)) {
                    throw IllegalStateException("Checksum mismatch (expected ${manifest.bundleSha256.take(12)}, got ${actualSha.take(12)})")
                }

                onStatus("Installing update…", "Extracting ${manifest.shortCommit}", null)
                val stagingDir = File(releasesRoot, ".staging-$targetId")
                if (stagingDir.exists()) stagingDir.deleteRecursively()
                FileInputStream(tmpZip).use { extractZipStream(it, stagingDir) }

                if (!isValidReleaseDir(stagingDir)) {
                    stagingDir.deleteRecursively()
                    throw IllegalStateException("Downloaded bundle is missing backend or frontend/dist")
                }

                if (targetDir.exists()) targetDir.deleteRecursively()
                if (!stagingDir.renameTo(targetDir)) {
                    stagingDir.copyRecursively(targetDir, overwrite = true)
                    stagingDir.deleteRecursively()
                }
            } catch (e: Exception) {
                Log.e(TAG, "OTA download/install failed, keeping current release", e)
                return OtaCheckResult.SkippedOffline(current, "Update failed: ${e.message}")
            } finally {
                tmpZip.delete()
            }
        }

        prefs.edit()
            .putString(KEY_ACTIVE_ID, targetId)
            .putString(KEY_ACTIVE_COMMIT, manifest.commit)
            .apply()

        pruneOldReleases(keepIds = setOf(targetId, current.id, prefs.getString(KEY_LAST_GOOD_ID, "") ?: ""))
        return OtaCheckResult.Updated(ActiveRelease(targetId, manifest.commit, targetDir, isNewlyApplied = true))
    }

    fun markHealthy(release: ActiveRelease) {
        prefs.edit()
            .putString(KEY_LAST_GOOD_ID, release.id)
            .putString(KEY_LAST_GOOD_COMMIT, release.commit)
            .apply()
        pruneOldReleases(keepIds = setOf(release.id))
    }

    /**
     * Blacklists a newly-applied OTA commit that failed `/api/health` on startup
     * and reverts `active_release` back to `last_good_release` (or bundled snapshot).
     */
    fun rollbackFailedRelease(failed: ActiveRelease): ActiveRelease? {
        val lastGoodId = prefs.getString(KEY_LAST_GOOD_ID, null)
        val lastGoodCommit = prefs.getString(KEY_LAST_GOOD_COMMIT, null)
        if (lastGoodId == null || lastGoodId == failed.id) {
            return null
        }

        val bad = (prefs.getStringSet(KEY_BAD_COMMITS, emptySet()) ?: emptySet()).toMutableSet()
        bad.add(failed.commit)
        prefs.edit()
            .putStringSet(KEY_BAD_COMMITS, bad)
            .putString(KEY_ACTIVE_ID, lastGoodId)
            .putString(KEY_ACTIVE_COMMIT, lastGoodCommit ?: "")
            .apply()

        val fallbackDir = File(releasesRoot, lastGoodId)
        return if (isValidReleaseDir(fallbackDir)) {
            ActiveRelease(lastGoodId, lastGoodCommit ?: "", fallbackDir)
        } else {
            null
        }
    }

    fun downloadApk(
        apkUrl: String,
        onProgress: (downloaded: Long, total: Long) -> Unit,
    ): File {
        val updatesDir = File(context.cacheDir, "updates").apply { mkdirs() }
        val apkFile = File(updatesDir, "WorldBox-update.apk")
        downloadFile(apkUrl, apkFile, -1L, onProgress)
        return apkFile
    }

    fun getActiveCommit(): String = prefs.getString(KEY_ACTIVE_COMMIT, "") ?: ""

    private fun readBundledManifest(): JSONObject? {
        return try {
            context.assets.open(BUNDLED_ASSET_MANIFEST).bufferedReader().use {
                JSONObject(it.readText())
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun isValidReleaseDir(dir: File): Boolean {
        return dir.isDirectory
            && File(dir, "backend/api/server.py").isFile
            && File(dir, "frontend/dist/index.html").isFile
    }

    private fun fetchManifest(urlString: String): OtaManifest {
        val conn = openFollowRedirects(urlString, connectTimeoutMs = 4000, readTimeoutMs = 5000)
        try {
            val code = conn.responseCode
            if (code !in 200..299) {
                throw IllegalStateException("HTTP $code")
            }
            val body = conn.inputStream.bufferedReader().use { it.readText() }
            val json = JSONObject(body)
            val commit = json.getString("commit")
            return OtaManifest(
                commit = commit,
                shortCommit = json.optString("short_commit", commit.take(8)),
                minApkVersion = json.optInt("min_apk_version", 1),
                bundleUrl = json.getString("bundle_url"),
                bundleSha256 = json.optString("bundle_sha256", ""),
                bundleSize = json.optLong("bundle_size", -1L),
                apkUrl = json.optString("apk_url", ""),
            )
        } finally {
            conn.disconnect()
        }
    }

    private fun downloadFile(
        urlString: String,
        dest: File,
        expectedSize: Long,
        onProgress: (downloaded: Long, total: Long) -> Unit,
    ) {
        val conn = openFollowRedirects(urlString, connectTimeoutMs = 10000, readTimeoutMs = 30000)
        try {
            if (conn.responseCode !in 200..299) {
                throw IllegalStateException("Download failed: HTTP ${conn.responseCode}")
            }
            val total = conn.contentLengthLong.takeIf { it > 0 } ?: expectedSize
            var downloaded = 0L
            val buf = ByteArray(64 * 1024)
            BufferedInputStream(conn.inputStream).use { input ->
                FileOutputStream(dest).use { out ->
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        out.write(buf, 0, n)
                        downloaded += n
                        onProgress(downloaded, total)
                    }
                }
            }
        } finally {
            conn.disconnect()
        }
    }

    private fun openFollowRedirects(
        urlString: String,
        connectTimeoutMs: Int,
        readTimeoutMs: Int,
    ): HttpURLConnection {
        var current = urlString
        repeat(6) {
            val conn = (URL(current).openConnection() as HttpURLConnection).apply {
                instanceFollowRedirects = true
                connectTimeout = connectTimeoutMs
                readTimeout = readTimeoutMs
                setRequestProperty("User-Agent", "WorldBoxAndroid/${BuildConfig.VERSION_NAME}")
                setRequestProperty("Cache-Control", "no-cache")
            }
            val code = conn.responseCode
            if (code in 301..308) {
                val loc = conn.getHeaderField("Location")
                conn.disconnect()
                if (loc.isNullOrBlank()) throw IllegalStateException("Redirect without Location")
                current = loc
            } else {
                return conn
            }
        }
        throw IllegalStateException("Too many HTTP redirects")
    }

    private fun extractAssetZip(assetName: String, targetDir: File) {
        val staging = File(releasesRoot, ".staging-${targetDir.name}")
        if (staging.exists()) staging.deleteRecursively()
        context.assets.open(assetName).use { extractZipStream(it, staging) }
        if (targetDir.exists()) targetDir.deleteRecursively()
        if (!staging.renameTo(targetDir)) {
            staging.copyRecursively(targetDir, overwrite = true)
            staging.deleteRecursively()
        }
    }

    private fun extractZipStream(input: InputStream, destDir: File) {
        destDir.mkdirs()
        val canonicalRoot = destDir.canonicalPath + File.separator
        ZipInputStream(BufferedInputStream(input)).use { zis ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val entry = zis.nextEntry ?: break
                val outFile = File(destDir, entry.name)
                if (!outFile.canonicalPath.startsWith(canonicalRoot)) {
                    throw SecurityException("Blocked zip path traversal: ${entry.name}")
                }
                if (entry.isDirectory) {
                    outFile.mkdirs()
                } else {
                    outFile.parentFile?.mkdirs()
                    FileOutputStream(outFile).use { fos ->
                        while (true) {
                            val n = zis.read(buf)
                            if (n <= 0) break
                            fos.write(buf, 0, n)
                        }
                    }
                }
                zis.closeEntry()
            }
        }
    }

    private fun sha256File(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        FileInputStream(file).use { fis ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val n = fis.read(buf)
                if (n <= 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    private fun pruneOldReleases(keepIds: Set<String>) {
        releasesRoot.listFiles()?.forEach { child ->
            if (child.isDirectory && child.name !in keepIds && !child.name.startsWith(".staging-")) {
                child.deleteRecursively()
            }
        }
    }
}
