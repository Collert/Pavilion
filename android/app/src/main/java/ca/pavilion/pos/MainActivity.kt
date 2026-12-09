package ca.pavilion.pos

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.location.LocationManager
import android.net.Uri
import android.nfc.NfcAdapter
import android.os.Bundle
import android.view.View
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import ca.pavilion.pos.bridge.PayBridge
import ca.pavilion.pos.pay.Permissions
import ca.pavilion.pos.pay.SquareProvider
import ca.pavilion.pos.update.Updater

/**
 * The register: Pavilion's own pages in a full-screen WebView, with window.PavilionPay for Tap to Pay.
 * Pages of the configured Pavilion server open here; links anywhere else open in the phone's browser.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var prefs: Prefs
    private lateinit var origin: String
    private lateinit var webView: WebView
    private lateinit var errorPanel: View
    private lateinit var square: SquareProvider
    private var updateChecked = false
    private var pendingWebPermission: PermissionRequest? = null
    private var fileCallback: ValueCallback<Array<Uri>>? = null

    private val askPermissions = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        square.prepare(force = true)
        square.onChange?.invoke()
    }

    private val askWebPermission = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { granted ->
        val request = pendingWebPermission ?: return@registerForActivityResult
        pendingWebPermission = null
        val allowed = request.resources.filter { resource -> androidPermission(resource)?.let { granted[it] ?: hasPermission(it) } == true }
        if (allowed.isEmpty()) request.deny() else request.grant(allowed.toTypedArray())
    }

    private val chooseFiles = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        fileCallback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data))
        fileCallback = null
    }

    /** NFC or location turned on or off: tell the page Tap to Pay may have changed. */
    private val deviceChanged = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            square.onChange?.invoke()
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        origin = prefs.serverOrigin ?: run {
            startActivity(Intent(this, SetupActivity::class.java))
            finish()
            return
        }
        square = (application as PavilionApp).square
        setContentView(R.layout.activity_main)
        webView = findViewById(R.id.web)
        errorPanel = findViewById(R.id.error_panel)
        fitBetweenSystemBars()

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false  // the register's sounds and the Talk button
            userAgentString = "$userAgentString ${Http.userAgentSuffix()}"
            Http.browserUserAgent = userAgentString  // the app's own requests with the WebView's cookies look the same
        }
        CookieManager.getInstance().setAcceptCookie(true)  // persistent: staff stay signed in
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        webView.webViewClient = Client()
        webView.webChromeClient = Chrome()

        if (!PayBridge(this, webView, origin, square).attach()) {
            Toast.makeText(this, R.string.webview_too_old, Toast.LENGTH_LONG).show()
        }

        findViewById<Button>(R.id.retry).setOnClickListener {
            errorPanel.visibility = View.GONE
            webView.reload()
        }
        findViewById<Button>(R.id.open_settings).setOnClickListener { startActivity(Intent(this, SetupActivity::class.java)) }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) webView.goBack()
                else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                    isEnabled = true
                }
            }
        })

        if (savedInstanceState != null) webView.restoreState(savedInstanceState)
        else webView.loadUrl("$origin/restaurant/register")

        val filter = IntentFilter().apply {
            addAction(NfcAdapter.ACTION_ADAPTER_STATE_CHANGED)
            addAction(LocationManager.PROVIDERS_CHANGED_ACTION)
        }
        ContextCompat.registerReceiver(this, deviceChanged, filter, ContextCompat.RECEIVER_EXPORTED)  // system broadcasts
        explainPermissionsIfNeeded()
    }

    override fun onResume() {
        super.onResume()
        if (prefs.serverOrigin != origin) return recreate()  // the address was changed in Settings
        square.prepare(force = true)
        if (!updateChecked) {
            updateChecked = true
            Updater(this, origin).check(quiet = true)
        }
    }

    override fun onPause() {
        super.onPause()
        CookieManager.getInstance().flush()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        webView.saveState(outState)
    }

    override fun onDestroy() {
        if (::webView.isInitialized) {
            unregisterReceiver(deviceChanged)
            webView.destroy()
        }
        super.onDestroy()
    }

    /**
     * The phone's status and navigation bars stay (hiding them left odd empty bands around camera cutouts); the page
     * sits between them on Pavilion's paper colour, with dark icons, and above the keyboard.
     */
    private fun fitBetweenSystemBars() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            show(WindowInsetsCompat.Type.systemBars())
            isAppearanceLightStatusBars = true
            isAppearanceLightNavigationBars = true
        }
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(R.id.root)) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
    }

    /** Once, in plain words, before Android's own permission prompts. */
    private fun explainPermissionsIfNeeded() {
        val missing = Permissions.missing(this)
        if (missing.isEmpty()) return
        if (prefs.permissionsExplained) return askPermissions.launch(missing.toTypedArray())
        AlertDialog.Builder(this)
            .setTitle(R.string.permissions_title)
            .setMessage(R.string.permissions_message)
            .setCancelable(false)
            .setPositiveButton(R.string.continue_) { _, _ ->
                prefs.permissionsExplained = true
                askPermissions.launch(missing.toTypedArray())
            }
            .show()
    }

    private fun hasPermission(permission: String) =
        ContextCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun androidPermission(resource: String) = when (resource) {
        PermissionRequest.RESOURCE_VIDEO_CAPTURE -> Manifest.permission.CAMERA
        PermissionRequest.RESOURCE_AUDIO_CAPTURE -> Manifest.permission.RECORD_AUDIO
        else -> null
    }

    private fun openOutside(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
        } catch (e: ActivityNotFoundException) {
            Toast.makeText(this, R.string.no_app_for_link, Toast.LENGTH_SHORT).show()
        }
    }

    private inner class Client : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val url = request.url.toString()
            if (ServerUrl.isSameOrigin(url, origin)) return false  // Pavilion's own pages stay in the app
            openOutside(request.url)  // anything else: the phone's browser (or the app for tel:, mailto:...)
            return true
        }

        override fun onPageFinished(view: WebView, url: String?) {
            CookieManager.getInstance().flush()
            if (ServerUrl.isSameOrigin(url, origin)) square.prepare(force = true)  // signing in on the register makes credentials available
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (!request.isForMainFrame) return
            findViewById<TextView>(R.id.error_text).text = getString(R.string.page_error, error.description)
            errorPanel.visibility = View.VISIBLE
        }
    }

    private inner class Chrome : WebChromeClient() {
        /** Camera and microphone for Pavilion's pages only (gift card scanning, Talk), after Android's own prompt. */
        override fun onPermissionRequest(request: PermissionRequest) {
            if (!ServerUrl.isSameOrigin(request.origin.toString(), origin)) return request.deny()
            val needed = request.resources.mapNotNull { androidPermission(it) }
            if (needed.isEmpty()) return request.deny()
            if (needed.all { hasPermission(it) }) return request.grant(request.resources.filter { androidPermission(it) != null }.toTypedArray())
            pendingWebPermission?.deny()
            pendingWebPermission = request
            askWebPermission.launch(needed.toTypedArray())
        }

        override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
            fileCallback?.onReceiveValue(null)
            fileCallback = callback
            return try {
                chooseFiles.launch(params.createIntent())
                true
            } catch (e: ActivityNotFoundException) {
                fileCallback = null
                false
            }
        }
    }
}
