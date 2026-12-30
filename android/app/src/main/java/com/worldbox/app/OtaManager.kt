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
import java.util.zip.ZipInputStream

data class OtaManifest(
    val commit: String,
    val shortCommit: String,
    val minApkVersion: Int,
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
            onStatus("Preparing WorldBox…", "Unpacking built-in engine")
            extractAssetZip(BUNDLED_ASSET_ZIP, bundledDir)
            prefs.edit()
                .putInt(KEY_BUNDLED_APK_CODE, BuildConfig.VERSION_CODE)
                .putString(KEY_BUNDLED_COMMIT, bundledCommit)
                .apply()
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
     * Checks the live HEAD commit of `main` directly on GitHub (via Git smart-HTTP
     * `info/refs`, zero CDN cache delay, zero GitHub Actions dependency, and no
     * 60/hr REST API rate limit) and pulls `codeload.github.com/.../zip/<sha>`
     * whenever `main` has a newer commit.
     */
    fun checkAndApplyUpdate(
        current: ActiveRelease,
        onStatus: (title: String, detail: String, progressPercent: Int?) -> Unit,
    ): OtaCheckResult {
        val branch = BuildConfig.GITHUB_BRANCH
        onStatus("Checking for updates…", "Checking $branch on GitHub", null)

        val remoteSha = try {
            fetchLatestBranchCommit(BuildConfig.GITHUB_REPO, branch)
        } catch (e: Exception) {
            Log.w(TAG, "Direct GitHub update check skipped: ${e.message}")
            return OtaCheckResult.SkippedOffline(current, e.message ?: "Offline")
        }

        val shortSha = remoteSha.take(8)
        if (remoteSha == current.commit) {
            return OtaCheckResult.UpToDate(current)
        }

        val badCommits = prefs.getStringSet(KEY_BAD_COMMITS, emptySet()) ?: emptySet()
        if (badCommits.contains(remoteSha)) {
            Log.w(TAG, "Skipping blacklisted commit $shortSha")
            return OtaCheckResult.UpToDate(current)
        }

        val targetId = "main-$shortSha"
        val targetDir = File(releasesRoot, targetId)
        if (!isValidReleaseDir(targetDir)) {
            val zipUrl = "https://codeload.github.com/${BuildConfig.GITHUB_REPO}/zip/$remoteSha"
            val tmpZip = File(context.cacheDir, "main_$shortSha.zip")
            val stagingDir = File(releasesRoot, ".staging-$targetId")
            try {
                downloadFile(zipUrl, tmpZip, -1L) { downloaded, total ->
                    val pct = if (total > 0) ((downloaded * 100) / total).toInt().coerceIn(0, 100) else null
                    val dlMb = String.format("%.1f", downloaded / (1024.0 * 1024.0))
                    val totMb = if (total > 0) String.format(" / %.1f MB", total / (1024.0 * 1024.0)) else " MB"
                    onStatus("Downloading update ($shortSha)…", "$dlMb$totMb", pct)
                }

                onStatus("Installing update…", "Applying commit $shortSha", null)
                if (stagingDir.exists()) stagingDir.deleteRecursively()
                FileInputStream(tmpZip).use { extractGitHubSourceZip(it, stagingDir) }

                // Check android/ota_config.json (if present) for native APK version floor.
                val otaCfg = readOtaConfig(File(stagingDir, "android/ota_config.json"))
                val minApk = otaCfg?.optInt("min_apk_version", 1) ?: 1
                val apkUrl = otaCfg?.optString("apk_url", BuildConfig.DEFAULT_APK_URL)
                    ?.ifBlank { BuildConfig.DEFAULT_APK_URL }
                    ?: BuildConfig.DEFAULT_APK_URL
                if (minApk > BuildConfig.VERSION_CODE) {
                    stagingDir.deleteRecursively()
                    return OtaCheckResult.ApkUpdateRequired(
                        OtaManifest(
                            commit = remoteSha,
                            shortCommit = shortSha,
                            minApkVersion = minApk,
                            apkUrl = apkUrl,
                        ),
                        current,
                    )
                }

                // Defensive fallback: if a commit didn't include frontend/dist/index.html,
                // preserve the previous release's built frontend so the app still boots.
                val stagedIndex = File(stagingDir, "frontend/dist/index.html")
                val prevDist = File(current.dir, "frontend/dist")
                if (!stagedIndex.isFile && prevDist.isDirectory) {
                    Log.w(TAG, "Commit $shortSha missing frontend/dist; carrying over previous build")
                    prevDist.copyRecursively(File(stagingDir, "frontend/dist"), overwrite = true)
                }

                // Carry over content-addressed jsx_cache/<sha1>.cjs so unchanged module
                // JSX files load instantly; any edited module JSX compiles in-browser.
                val prevJsxCache = File(current.dir, "jsx_cache")
                if (prevJsxCache.isDirectory) {
                    prevJsxCache.copyRecursively(File(stagingDir, "jsx_cache"), overwrite = true)
                }

                if (!isValidReleaseDir(stagingDir)) {
                    stagingDir.deleteRecursively()
                    throw IllegalStateException("Downloaded commit $shortSha is missing backend or frontend/dist")
                }

                if (targetDir.exists()) targetDir.deleteRecursively()
                if (!stagingDir.renameTo(targetDir)) {
                    stagingDir.copyRecursively(targetDir, overwrite = true)
                    stagingDir.deleteRecursively()
                }
            } catch (e: Exception) {
                Log.e(TAG, "Direct main update failed, keeping current release", e)
                if (stagingDir.exists()) stagingDir.deleteRecursively()
                return OtaCheckResult.SkippedOffline(current, "Update failed: ${e.message}")
            } finally {
                tmpZip.delete()
            }
        }

        prefs.edit()
            .putString(KEY_ACTIVE_ID, targetId)
            .putString(KEY_ACTIVE_COMMIT, remoteSha)
            .apply()

        pruneOldReleases(keepIds = setOf(targetId, current.id, prefs.getString(KEY_LAST_GOOD_ID, "") ?: ""))
        return OtaCheckResult.Updated(ActiveRelease(targetId, remoteSha, targetDir, isNewlyApplied = true))
    }

    fun markHealthy(release: ActiveRelease) {
        prefs.edit()
            .putString(KEY_LAST_GOOD_ID, release.id)
            .putString(KEY_LAST_GOOD_COMMIT, release.commit)
            .apply()
        pruneOldReleases(keepIds = setOf(release.id))
    }

    /**
     * Blacklists a newly-applied commit that failed `/api/health` on startup
     * and reverts `active_release` back to `last_good_release`.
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

    private fun readOtaConfig(file: File): JSONObject? {
        if (!file.isFile) return null
        return try {
            JSONObject(file.readText())
        } catch (_: Exception) {
            null
        }
    }

    private fun isValidReleaseDir(dir: File): Boolean {
        return dir.isDirectory
            && File(dir, "backend/api/server.py").isFile
            && File(dir, "frontend/dist/index.html").isFile
    }

    /**
     * Queries GitHub's Git smart-HTTP `info/refs` endpoint for the exact live
     * 40-char SHA of `refs/heads/<branch>` (uncached, no REST API 60/hr limit).
     * Falls back to GitHub's REST commits API if smart-HTTP is unavailable.
     */
    private fun fetchLatestBranchCommit(repo: String, branch: String): String {
        try {
            val smartUrl = "https://github.com/$repo.git/info/refs?service=git-upload-pack"
            val conn = openFollowRedirects(smartUrl, connectTimeoutMs = 4000, readTimeoutMs = 5000)
            try {
                if (conn.responseCode in 200..299) {
                    val text = conn.inputStream.bufferedReader(Charsets.ISO_8859_1).use { it.readText() }
                    val regex = Regex("([0-9a-f]{40})\\s+refs/heads/${Regex.escape(branch)}(?:\\u0000|\\r|\\n|$)")
                    val match = regex.find(text)
                    if (match != null) {
                        return match.groupValues[1]
                    }
                }
            } finally {
                conn.disconnect()
            }
        } catch (e: Exception) {
            Log.w(TAG, "Smart-HTTP ref lookup failed, trying REST API fallback: ${e.message}")
        }

        val apiUrl = "https://api.github.com/repos/$repo/commits/$branch"
        val conn = openFollowRedirects(apiUrl, connectTimeoutMs = 4000, readTimeoutMs = 5000)
        try {
            if (conn.responseCode !in 200..299) {
                throw IllegalStateException("GitHub API HTTP ${conn.responseCode}")
            }
            val json = JSONObject(conn.inputStream.bufferedReader().use { it.readText() })
            return json.getString("sha")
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
        val conn = openFollowRedirects(urlString, connectTimeoutMs = 10000, readTimeoutMs = 45000)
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

    /**
     * Extracts only the runtime directories (`backend/`, `modules/`, `frontend/dist/`,
     * `demo_data/`, `android/ota_config.json`) from a GitHub `codeload` source zip,
     * stripping the top-level `<repo>-<sha>/` folder and skipping tests/caches.
     */
    private fun extractGitHubSourceZip(input: InputStream, destDir: File) {
        destDir.mkdirs()
        val canonicalRoot = destDir.canonicalPath + File.separator
        ZipInputStream(BufferedInputStream(input)).use { zis ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val entry = zis.nextEntry ?: break
                if (entry.isDirectory) {
                    zis.closeEntry()
                    continue
                }
                val slashIdx = entry.name.indexOf('/')
                if (slashIdx < 0 || slashIdx == entry.name.length - 1) {
                    zis.closeEntry()
                    continue
                }
                val rel = entry.name.substring(slashIdx + 1)
                if (!shouldExtractRepoPath(rel)) {
                    zis.closeEntry()
                    continue
                }
                val outFile = File(destDir, rel)
                if (!outFile.canonicalPath.startsWith(canonicalRoot)) {
                    throw SecurityException("Blocked zip path traversal: ${entry.name}")
                }
                outFile.parentFile?.mkdirs()
                FileOutputStream(outFile).use { fos ->
                    while (true) {
                        val n = zis.read(buf)
                        if (n <= 0) break
                        fos.write(buf, 0, n)
                    }
                }
                zis.closeEntry()
            }
        }
    }

    private fun shouldExtractRepoPath(rel: String): Boolean {
        val allowed = rel.startsWith("backend/")
            || rel.startsWith("modules/")
            || rel.startsWith("frontend/dist/")
            || rel.startsWith("demo_data/")
            || rel == "android/ota_config.json"
        if (!allowed) return false

        val parts = rel.split('/')
        if (parts.any { it == "__pycache__" || it == "node_modules" || it == ".git" }) return false
        val fname = parts.last()
        if (fname == ".env" || fname.endsWith(".pyc") || fname.endsWith(".pyo")) return false
        if ((rel.startsWith("backend/") || rel.startsWith("modules/"))
            && (fname.startsWith("test_") || fname == "conftest.py")
        ) {
            return false
        }
        return true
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

    private fun pruneOldReleases(keepIds: Set<String>) {
        releasesRoot.listFiles()?.forEach { child ->
            if (child.isDirectory && child.name !in keepIds && !child.name.startsWith(".staging-")) {
                child.deleteRecursively()
            }
        }
    }
}
