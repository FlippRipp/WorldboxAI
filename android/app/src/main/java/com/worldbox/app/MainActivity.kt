package com.worldbox.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Process
import android.provider.MediaStore
import android.util.Base64
import android.util.Log
import android.view.View
import android.webkit.DownloadListener
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import com.google.android.material.progressindicator.LinearProgressIndicator
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "WorldBoxMain"
        private const val EXTRA_OPEN_MIGRATION = "open_migration"
        private const val EXTRA_SKIP_OTA = "skip_ota"
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var otaManager: OtaManager

    private lateinit var webView: WebView
    private lateinit var loadingOverlay: LinearLayout
    private lateinit var progressSection: LinearLayout
    private lateinit var progressBar: LinearProgressIndicator
    private lateinit var statusTitle: TextView
    private lateinit var statusDetail: TextView
    private lateinit var versionFooter: TextView

    private lateinit var migrationCard: LinearLayout
    private lateinit var migrationTitle: TextView
    private lateinit var migrationSubtitle: TextView
    private lateinit var migrationCodeInput: EditText
    private lateinit var migrationError: TextView
    private lateinit var btnMigrateLive: Button
    private lateinit var btnMigrateZip: Button
    private lateinit var btnMigrateSkip: Button

    private lateinit var apkUpdateCard: LinearLayout
    private lateinit var apkUpdateBody: TextView
    private lateinit var btnDownloadApk: Button
    private lateinit var btnSkipApkUpdate: Button

    private lateinit var errorCard: LinearLayout
    private lateinit var errorDetails: TextView
    private lateinit var btnRetry: Button

    private var fileChooserCallback: ValueCallback<Array<Uri>>? = null
    private var migrationGate: CompletableDeferred<Unit>? = null
    private var apkDecisionGate: CompletableDeferred<Boolean>? = null
    private var webLoaded = false
    private var bootJob: Job? = null

    private val webFilePickerLauncher =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            val cb = fileChooserCallback
            fileChooserCallback = null
            if (cb == null) return@registerForActivityResult
            val uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
                ?: result.data?.data?.let { arrayOf(it) }
            cb.onReceiveValue(uris)
        }

    private val backupZipPickerLauncher =
        registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
            if (uri == null) return@registerForActivityResult
            importMigrationZip(uri)
        }

    private val notificationPermLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { _ -> }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        otaManager = OtaManager(this)
        bindViews()
        setupWebView()
        setupBackNavigation()
        requestNotificationPermissionIfNeeded()

        val forceMigration = intent?.getBooleanExtra(EXTRA_OPEN_MIGRATION, false) == true
        val skipOta = intent?.getBooleanExtra(EXTRA_SKIP_OTA, false) == true

        if (EngineService.isRunning.get() && !forceMigration) {
            // Engine already alive (e.g. Activity recreated after config/memory pressure).
            // Reconnect directly without re-running OTA or restarting FastAPI.
            attachToRunningEngine(EngineService.activePort)
        } else {
            startBootSequence(forceMigration = forceMigration, skipOta = skipOta)
        }
    }

    private fun bindViews() {
        webView = findViewById(R.id.webView)
        loadingOverlay = findViewById(R.id.loadingOverlay)
        progressSection = findViewById(R.id.progressSection)
        progressBar = findViewById(R.id.progressBar)
        statusTitle = findViewById(R.id.statusTitle)
        statusDetail = findViewById(R.id.statusDetail)
        versionFooter = findViewById(R.id.versionFooter)

        migrationCard = findViewById(R.id.migrationCard)
        migrationTitle = findViewById(R.id.migrationTitle)
        migrationSubtitle = findViewById(R.id.migrationSubtitle)
        migrationCodeInput = findViewById(R.id.migrationCodeInput)
        migrationError = findViewById(R.id.migrationError)
        btnMigrateLive = findViewById(R.id.btnMigrateLive)
        btnMigrateZip = findViewById(R.id.btnMigrateZip)
        btnMigrateSkip = findViewById(R.id.btnMigrateSkip)

        apkUpdateCard = findViewById(R.id.apkUpdateCard)
        apkUpdateBody = findViewById(R.id.apkUpdateBody)
        btnDownloadApk = findViewById(R.id.btnDownloadApk)
        btnSkipApkUpdate = findViewById(R.id.btnSkipApkUpdate)

        errorCard = findViewById(R.id.errorCard)
        errorDetails = findViewById(R.id.errorDetails)
        btnRetry = findViewById(R.id.btnRetry)

        btnRetry.setOnClickListener {
            errorCard.visibility = View.GONE
            progressSection.visibility = View.VISIBLE
            startBootSequence(forceMigration = false, skipOta = false)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        webView.setBackgroundColor(Color.parseColor("#030712"))
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
            allowContentAccess = true
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            cacheMode = WebSettings.LOAD_DEFAULT
            builtInZoomControls = false
            displayZoomControls = false
            setSupportMultipleWindows(false)
        }

        webView.addJavascriptInterface(WorldBoxJsBridge(), "WorldBoxAndroid")

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val url = request?.url ?: return false
                val host = url.host ?: ""
                if (host == "127.0.0.1" || host == "localhost") {
                    return false
                }
                // Open external links (docs, provider dashboards, etc.) in the system browser.
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, url))
                } catch (_: Exception) {
                }
                return true
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                injectBlobDownloadHelper()
                if (!webLoaded && url != null && (url.startsWith("http://127.0.0.1") || url.startsWith("http://localhost"))) {
                    webLoaded = true
                    revealWebView()
                }
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                fileChooserCallback?.onReceiveValue(null)
                fileChooserCallback = filePathCallback
                val intent = try {
                    fileChooserParams?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                    }
                } catch (_: Exception) {
                    Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                    }
                }
                return try {
                    webFilePickerLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    fileChooserCallback = null
                    false
                }
            }
        }

        webView.setDownloadListener(DownloadListener { url, _, contentDisposition, mimeType, _ ->
            if (url.startsWith("blob:")) {
                // Handled by our injected blob-download bridge.
                return@DownloadListener
            }
            val filename = URLUtil.guessFileName(url, contentDisposition, mimeType)
            downloadUrlToDownloads(url, filename, mimeType ?: "application/octet-stream")
        })
    }

    private fun setupBackNavigation() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webLoaded && webView.canGoBack()) {
                    webView.goBack()
                } else {
                    // Move app to background without destroying EngineService so returning is instant.
                    moveTaskToBack(true)
                }
            }
        })
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this, Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun setStatus(title: String, detail: String, progressPct: Int? = null) {
        runOnUiThread {
            statusTitle.text = title
            statusDetail.text = detail
            if (progressPct == null) {
                progressBar.isIndeterminate = true
            } else {
                progressBar.isIndeterminate = false
                progressBar.setProgressCompat(progressPct, true)
            }
        }
    }

    private fun updateFooter(commit: String) {
        runOnUiThread {
            val shortSha = commit.take(8).ifBlank { "bundled" }
            versionFooter.text = "v${BuildConfig.VERSION_NAME} · $shortSha"
        }
    }

    private fun startBootSequence(forceMigration: Boolean, skipOta: Boolean) {
        bootJob?.cancel()
        bootJob = scope.launch {
            loadingOverlay.visibility = View.VISIBLE
            loadingOverlay.alpha = 1f
            progressSection.visibility = View.VISIBLE
            migrationCard.visibility = View.GONE
            apkUpdateCard.visibility = View.GONE
            errorCard.visibility = View.GONE

            // 1. Ensure local release exists on disk.
            val localRelease = withContext(Dispatchers.IO) {
                otaManager.ensureLocalRelease { t, d -> setStatus(t, d, null) }
            }
            updateFooter(localRelease.commit)

            // 2. Seamless Termux migration check (before starting our own engine on 8321).
            val hasData = withContext(Dispatchers.IO) {
                TermuxMigrationHelper.hasExistingUserData(otaManager.userDataDir)
            }
            if (forceMigration || !hasData) {
                setStatus("Checking device…", "Looking for an existing Termux WorldBox instance", null)
                val termuxInfo = withContext(Dispatchers.IO) {
                    TermuxMigrationHelper.probeRunningTermux(8321)
                }
                if (termuxInfo != null || forceMigration) {
                    showMigrationCard(termuxInfo)
                    migrationGate = CompletableDeferred()
                    migrationGate?.await()
                    migrationCard.visibility = View.GONE
                    progressSection.visibility = View.VISIBLE
                }
            }

            // 3. Auto-update from latest `main` push on GitHub Releases.
            var releaseToRun = localRelease
            if (!skipOta) {
                val otaResult = withContext(Dispatchers.IO) {
                    otaManager.checkAndApplyUpdate(localRelease) { title, detail, pct ->
                        setStatus(title, detail, pct)
                    }
                }
                when (otaResult) {
                    is OtaCheckResult.UpToDate -> {
                        releaseToRun = otaResult.release
                        setStatus("Up to date", "Launching build ${releaseToRun.commit.take(8)}", null)
                    }
                    is OtaCheckResult.Updated -> {
                        releaseToRun = otaResult.release
                        updateFooter(releaseToRun.commit)
                        setStatus("Update installed!", "Starting build ${releaseToRun.commit.take(8)}", null)
                    }
                    is OtaCheckResult.SkippedOffline -> {
                        releaseToRun = otaResult.release
                        setStatus("Starting offline…", "Using cached build ${releaseToRun.commit.take(8)}", null)
                    }
                    is OtaCheckResult.ApkUpdateRequired -> {
                        releaseToRun = otaResult.fallbackRelease
                        val installing = promptApkUpdate(otaResult.manifest)
                        if (installing) return@launch
                    }
                }
            }

            // 4. Start embedded FastAPI inside ForegroundService and wait for /api/health.
            val port = withContext(Dispatchers.IO) {
                TermuxMigrationHelper.pickAvailablePort(8321)
            }
            setStatus("Starting WorldBox engine…", "Loading AI engine & modules on port $port", null)
            startEngineService(releaseToRun, port)

            val healthy = withContext(Dispatchers.IO) {
                waitForHealth(port, timeoutMs = 45_000L)
            }

            if (healthy) {
                withContext(Dispatchers.IO) { otaManager.markHealthy(releaseToRun) }
                setStatus("Opening WorldBox…", "Loading interface", null)
                webLoaded = false
                webView.loadUrl("http://127.0.0.1:$port/")
                // Fallback reveal in case onPageFinished already fired or delays.
                delay(1500)
                if (!webLoaded) {
                    webLoaded = true
                    revealWebView()
                }
            } else {
                val errMsg = EngineService.lastFatalError ?: "Timed out waiting for /api/health on port $port."
                Log.e(TAG, "Engine failed to become healthy: $errMsg")

                if (releaseToRun.isNewlyApplied) {
                    val rolledBack = withContext(Dispatchers.IO) {
                        otaManager.rollbackFailedRelease(releaseToRun)
                    }
                    if (rolledBack != null) {
                        Toast.makeText(
                            this@MainActivity,
                            "New update failed to start — rolled back to previous version.",
                            Toast.LENGTH_LONG
                        ).show()
                        restartFreshProcess(skipOta = true)
                        return@launch
                    }
                }

                progressSection.visibility = View.GONE
                errorCard.visibility = View.VISIBLE
                errorDetails.text = errMsg.take(800)
            }
        }
    }

    private fun attachToRunningEngine(port: Int) {
        updateFooter(EngineService.activeCommit.ifBlank { otaManager.getActiveCommit() })
        setStatus("Reconnecting…", "WorldBox engine is already running", null)
        scope.launch {
            val ok = withContext(Dispatchers.IO) { waitForHealth(port, timeoutMs = 5000L) }
            if (ok) {
                webLoaded = false
                webView.loadUrl("http://127.0.0.1:$port/")
            } else {
                startBootSequence(forceMigration = false, skipOta = true)
            }
        }
    }

    private fun startEngineService(release: ActiveRelease, port: Int) {
        val serviceIntent = Intent(this, EngineService::class.java).apply {
            action = EngineService.ACTION_START
            putExtra(EngineService.EXTRA_RELEASE_DIR, release.dir.absolutePath)
            putExtra(EngineService.EXTRA_USER_DATA_DIR, otaManager.userDataDir.absolutePath)
            putExtra(EngineService.EXTRA_OTA_COMMIT, release.commit)
            putExtra(EngineService.EXTRA_PORT, port)
        }
        ContextCompat.startForegroundService(this, serviceIntent)
    }

    private fun waitForHealth(port: Int, timeoutMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (EngineService.lastFatalError != null) {
                return false
            }
            try {
                val conn = (URL("http://127.0.0.1:$port/api/health").openConnection() as HttpURLConnection).apply {
                    connectTimeout = 800
                    readTimeout = 800
                }
                val code = conn.responseCode
                conn.disconnect()
                if (code in 200..299) return true
            } catch (_: Exception) {
            }
            try {
                Thread.sleep(300)
            } catch (_: InterruptedException) {
                return false
            }
        }
        return false
    }

    private fun revealWebView() {
        runOnUiThread {
            webView.visibility = View.VISIBLE
            loadingOverlay.animate()
                .alpha(0f)
                .setDuration(260)
                .withEndAction {
                    loadingOverlay.visibility = View.GONE
                }
                .start()
        }
    }

    private fun showMigrationCard(termuxInfo: TermuxProbeResult?) {
        progressSection.visibility = View.GONE
        migrationCard.visibility = View.VISIBLE
        migrationError.visibility = View.GONE
        migrationCodeInput.setText("")

        if (termuxInfo != null) {
            migrationTitle.text = "Termux WorldBox Detected!"
            migrationSubtitle.text =
                "Found ${termuxInfo.saves} saves, ${termuxInfo.worlds} worlds, ${termuxInfo.characters} characters. " +
                "Open Termux WorldBox → Settings → Backup & App → Generate 6-Digit Transfer Code and enter it below."
            migrationCodeInput.visibility = View.VISIBLE
            btnMigrateLive.visibility = View.VISIBLE
        } else {
            migrationTitle.text = "Import from Termux or Backup"
            migrationSubtitle.text =
                "Termux WorldBox wasn't detected on localhost:8321. Pick a backup .zip exported from Settings → Backup & App (or `python3 tools/export_backup.py`), or start Termux and tap Retry."
            migrationCodeInput.visibility = View.GONE
            btnMigrateLive.visibility = View.GONE
        }

        btnMigrateLive.setOnClickListener {
            val code = migrationCodeInput.text.toString()
            migrationError.visibility = View.GONE
            btnMigrateLive.isEnabled = false
            btnMigrateZip.isEnabled = false
            btnMigrateSkip.isEnabled = false
            btnMigrateLive.text = "Transferring saves & settings…"

            scope.launch {
                try {
                    val count = withContext(Dispatchers.IO) {
                        TermuxMigrationHelper.pullFromTermux(code, otaManager.userDataDir, 8321)
                    }
                    Toast.makeText(
                        this@MainActivity,
                        "Migrated $count files from Termux! You can now close Termux.",
                        Toast.LENGTH_LONG
                    ).show()
                    migrationGate?.complete(Unit)
                } catch (e: Exception) {
                    migrationError.text = e.message ?: "Migration failed"
                    migrationError.visibility = View.VISIBLE
                    btnMigrateLive.isEnabled = true
                    btnMigrateZip.isEnabled = true
                    btnMigrateSkip.isEnabled = true
                    btnMigrateLive.text = "Migrate from Running Termux"
                }
            }
        }

        btnMigrateZip.setOnClickListener {
            backupZipPickerLauncher.launch(arrayOf("application/zip", "application/octet-stream", "*/*"))
        }

        btnMigrateSkip.setOnClickListener {
            migrationGate?.complete(Unit)
        }
    }

    private fun importMigrationZip(uri: Uri) {
        migrationError.visibility = View.GONE
        btnMigrateZip.isEnabled = false
        btnMigrateZip.text = "Restoring…"
        scope.launch {
            try {
                val count = withContext(Dispatchers.IO) {
                    contentResolver.openInputStream(uri)?.use { stream ->
                        TermuxMigrationHelper.restoreFromZipStream(stream, otaManager.userDataDir)
                    } ?: throw IllegalStateException("Could not open selected file.")
                }
                Toast.makeText(
                    this@MainActivity,
                    "Restored $count files from backup!",
                    Toast.LENGTH_LONG
                ).show()
                migrationGate?.complete(Unit)
            } catch (e: Exception) {
                migrationError.text = e.message ?: "Could not restore backup ZIP"
                migrationError.visibility = View.VISIBLE
                btnMigrateZip.isEnabled = true
                btnMigrateZip.text = "Import .zip"
            }
        }
    }

    private suspend fun promptApkUpdate(manifest: OtaManifest): Boolean {
        progressSection.visibility = View.GONE
        apkUpdateCard.visibility = View.VISIBLE
        apkUpdateBody.text =
            "Build ${manifest.shortCommit} requires APK version ${manifest.minApkVersion} " +
            "(installed: ${BuildConfig.VERSION_CODE}). Tap below to download and install in place."

        val gate = CompletableDeferred<Boolean>()
        apkDecisionGate = gate

        btnDownloadApk.setOnClickListener {
            apkUpdateCard.visibility = View.GONE
            progressSection.visibility = View.VISIBLE
            scope.launch {
                try {
                    val apkFile = withContext(Dispatchers.IO) {
                        otaManager.downloadApk(manifest.apkUrl) { dl, total ->
                            val pct = if (total > 0) ((dl * 100) / total).toInt().coerceIn(0, 100) else null
                            val dlMb = String.format("%.1f", dl / (1024.0 * 1024.0))
                            val totMb = if (total > 0) String.format(" / %.1f MB", total / (1024.0 * 1024.0)) else " MB"
                            setStatus("Downloading WorldBox APK…", "$dlMb$totMb", pct)
                        }
                    }
                    launchApkInstaller(apkFile)
                    gate.complete(true)
                } catch (e: Exception) {
                    Toast.makeText(this@MainActivity, "APK download failed: ${e.message}", Toast.LENGTH_LONG).show()
                    gate.complete(false)
                }
            }
        }

        btnSkipApkUpdate.setOnClickListener {
            apkUpdateCard.visibility = View.GONE
            progressSection.visibility = View.VISIBLE
            gate.complete(false)
        }

        return gate.await()
    }

    private fun launchApkInstaller(apkFile: File) {
        val uri = FileProvider.getUriForFile(this, "${packageName}.fileprovider", apkFile)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        startActivity(intent)
    }

    private fun downloadUrlToDownloads(urlString: String, filename: String, mimeType: String) {
        scope.launch(Dispatchers.IO) {
            try {
                val conn = (URL(urlString).openConnection() as HttpURLConnection).apply {
                    connectTimeout = 10_000
                    readTimeout = 60_000
                }
                val bytes = conn.inputStream.use { it.readBytes() }
                conn.disconnect()
                saveBytesToDownloads(filename, mimeType, bytes)
            } catch (e: Exception) {
                withContext(Dispatchers.Main) {
                    Toast.makeText(this@MainActivity, "Download failed: ${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    private suspend fun saveBytesToDownloads(filename: String, mimeType: String, bytes: ByteArray) {
        val safeName = filename.ifBlank { "worldbox-download.bin" }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("Could not create entry in Downloads")
            contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
        } else {
            @Suppress("DEPRECATION")
            val dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
            dir.mkdirs()
            FileOutputStream(File(dir, safeName)).use { it.write(bytes) }
        }
        withContext(Dispatchers.Main) {
            Toast.makeText(this@MainActivity, "Saved to Downloads/$safeName", Toast.LENGTH_SHORT).show()
        }
    }

    /**
     * Intercepts client-side `blob:` anchor downloads (used for JSON/log exports)
     * and routes them to `WorldBoxAndroid.saveBase64Download(...)`.
     */
    private fun injectBlobDownloadHelper() {
        val js = """
            (function() {
              if (window.__wbBlobHookInstalled) return;
              window.__wbBlobHookInstalled = true;
              document.addEventListener('click', function(ev) {
                var a = ev.target && ev.target.closest ? ev.target.closest('a[href^="blob:"]') : null;
                if (!a || !a.hasAttribute('download')) return;
                ev.preventDefault();
                var fname = a.getAttribute('download') || 'worldbox-export.bin';
                fetch(a.href).then(function(r) { return r.blob(); }).then(function(blob) {
                  var reader = new FileReader();
                  reader.onloadend = function() {
                    var res = reader.result || '';
                    var b64 = res.indexOf(',') >= 0 ? res.split(',')[1] : res;
                    if (window.WorldBoxAndroid && window.WorldBoxAndroid.saveBase64Download) {
                      window.WorldBoxAndroid.saveBase64Download(fname, blob.type || 'application/octet-stream', b64);
                    }
                  };
                  reader.readAsDataURL(blob);
                }).catch(function() {});
              }, true);
            })();
        """.trimIndent()
        webView.evaluateJavascript(js, null)
    }

    private fun restartFreshProcess(openMigration: Boolean = false, skipOta: Boolean = false) {
        stopService(Intent(this, EngineService::class.java))
        val restartIntent = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
            putExtra(EXTRA_OPEN_MIGRATION, openMigration)
            putExtra(EXTRA_SKIP_OTA, skipOta)
        }
        startActivity(restartIntent)
        finish()
        Process.killProcess(Process.myPid())
    }

    inner class WorldBoxJsBridge {
        @JavascriptInterface
        fun getAppInfo(): String {
            return JSONObject().apply {
                put("available", true)
                put("apkVersionName", BuildConfig.VERSION_NAME)
                put("apkVersionCode", BuildConfig.VERSION_CODE)
                put("otaCommit", EngineService.activeCommit.ifBlank { otaManager.getActiveCommit() })
                put("port", EngineService.activePort)
            }.toString()
        }

        @JavascriptInterface
        fun checkForUpdatesNow() {
            runOnUiThread { restartFreshProcess(openMigration = false, skipOta = false) }
        }

        @JavascriptInterface
        fun openTermuxMigration() {
            runOnUiThread { restartFreshProcess(openMigration = true, skipOta = true) }
        }

        @JavascriptInterface
        fun restartEngine() {
            runOnUiThread { restartFreshProcess(openMigration = false, skipOta = true) }
        }

        @JavascriptInterface
        fun saveBase64Download(filename: String, mimeType: String, base64Data: String) {
            scope.launch(Dispatchers.IO) {
                try {
                    val bytes = Base64.decode(base64Data, Base64.DEFAULT)
                    saveBytesToDownloads(filename, mimeType, bytes)
                } catch (e: Exception) {
                    withContext(Dispatchers.Main) {
                        Toast.makeText(this@MainActivity, "Save failed: ${e.message}", Toast.LENGTH_LONG).show()
                    }
                }
            }
        }
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }
}
