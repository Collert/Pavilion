package ca.pavilion.pos

import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.content.res.AppCompatResources
import androidx.core.widget.doAfterTextChanged
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import ca.pavilion.pos.update.Updater
import ca.pavilion.pos.update.VersionInfo
import java.util.concurrent.Executors

/**
 * First launch: the Pavilion server's address (HTTPS only), checked by asking it for /pos-app/version.json.
 * Later (the "Settings" shortcut on the app icon, or the error screen): change the address, see whether Tap to Pay
 * is ready, open Square's settings, check for updates.
 */
class SetupActivity : AppCompatActivity() {

    private lateinit var prefs: Prefs
    private val io = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        setContentView(R.layout.activity_setup)
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(R.id.root)) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        findViewById<View>(R.id.hero).clipToOutline = true  // keep the blobs inside the rounded panel (the XML attribute needs API 31)
        val address = findViewById<EditText>(R.id.address)
        address.setText(prefs.serverOrigin ?: "")
        address.doAfterTextChanged { showError(null) }
        address.setOnEditorActionListener { _, action, _ -> (action == EditorInfo.IME_ACTION_GO).also { if (it) connect() } }
        findViewById<Button>(R.id.connect).setOnClickListener { connect() }

        val configured = prefs.serverOrigin != null
        findViewById<View>(R.id.more).visibility = if (configured) View.VISIBLE else View.GONE
        findViewById<TextView>(R.id.version).text = getString(R.string.app_version, BuildConfig.VERSION_NAME, BuildConfig.VERSION_CODE)
        findViewById<Button>(R.id.square_settings).setOnClickListener {
            if (!(application as PavilionApp).square.showSettings()) Toast.makeText(this, R.string.square_not_ready, Toast.LENGTH_SHORT).show()
        }
        findViewById<Button>(R.id.check_updates).setOnClickListener {
            prefs.serverOrigin?.let { Updater(this, it).check(quiet = false) }
        }
    }

    override fun onResume() {
        super.onResume()
        findViewById<TextView>(R.id.tap_status).text = (application as PavilionApp).square.describe()
    }

    private fun connect() {
        val parsed = ServerUrl.parse(findViewById<EditText>(R.id.address).text.toString())
        if (parsed is ServerUrl.Parsed.Invalid) {
            showError(getString(when (parsed.reason) {
                ServerUrl.Reason.EMPTY -> R.string.address_empty
                ServerUrl.Reason.NOT_HTTPS -> R.string.address_not_https
                ServerUrl.Reason.BAD_ADDRESS -> R.string.address_bad
            }))
            return
        }
        val origin = (parsed as ServerUrl.Parsed.Ok).origin
        showError(null)
        busy(true)
        io.execute {
            val ok = runCatching { VersionInfo.isPavilion(Http.getJson("$origin/pos-app/version.json")) }
            main.post {
                busy(false)
                val failure = ok.exceptionOrNull()
                when {
                    // The server answered but has no /pos-app/version.json: not Pavilion, or a Pavilion without the app's endpoints
                    failure is Http.HttpError && failure.status in 400..499 -> showError(getString(R.string.address_not_pavilion))
                    failure != null -> showError(getString(R.string.address_unreachable, failure.message ?: ""))
                    ok.getOrNull() != true -> showError(getString(R.string.address_not_pavilion))
                    else -> {
                        prefs.serverOrigin = origin
                        startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP))
                        finish()
                    }
                }
            }
        }
    }

    /** The error under the address, with the field ringed in red (users/login.css .si-field.bad); null hides it. */
    private fun showError(message: String?) {
        val error = findViewById<TextView>(R.id.error)
        error.text = message
        error.visibility = if (message == null) View.GONE else View.VISIBLE
        findViewById<View>(R.id.address_field).isActivated = message != null
    }

    private fun busy(on: Boolean) {
        findViewById<ProgressBar>(R.id.progress).visibility = if (on) View.VISIBLE else View.GONE
        findViewById<Button>(R.id.connect).apply {
            isEnabled = !on
            setText(if (on) R.string.connecting else R.string.connect)
            // the spinner takes the arrow's place
            setCompoundDrawablesRelativeWithIntrinsicBounds(null, null, if (on) null else AppCompatResources.getDrawable(context, R.drawable.ic_arrow), null)
        }
    }
}
