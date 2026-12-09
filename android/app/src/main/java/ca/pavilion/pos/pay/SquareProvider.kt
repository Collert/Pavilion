package ca.pavilion.pos.pay

import android.app.Activity
import android.app.Application
import android.content.Context
import android.location.LocationManager
import android.nfc.NfcAdapter
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import androidx.core.location.LocationManagerCompat
import ca.pavilion.pos.Http
import ca.pavilion.pos.Prefs
import com.squareup.sdk.mobilepayments.MobilePaymentsSdk
import com.squareup.sdk.mobilepayments.authorization.AuthorizeErrorCode
import com.squareup.sdk.mobilepayments.cardreader.ReaderInfo
import com.squareup.sdk.mobilepayments.cardreader.ReaderInfo.Status.ReaderUnavailable.ReaderUnavailableReason
import com.squareup.sdk.mobilepayments.core.CallbackReference
import com.squareup.sdk.mobilepayments.core.Result
import com.squareup.sdk.mobilepayments.payment.CurrencyCode
import com.squareup.sdk.mobilepayments.payment.Money
import com.squareup.sdk.mobilepayments.payment.Payment
import com.squareup.sdk.mobilepayments.payment.PaymentErrorCode
import com.squareup.sdk.mobilepayments.payment.PaymentParameters
import com.squareup.sdk.mobilepayments.payment.ProcessingMode
import com.squareup.sdk.mobilepayments.payment.PromptMode
import com.squareup.sdk.mobilepayments.payment.PromptParameters
import org.json.JSONObject
import java.util.concurrent.Executors

/**
 * Square's Mobile Payments SDK with Tap to Pay on Android.
 *
 * - The SDK is initialized with the Square application id the Pavilion server gave last (Application.onCreate), or
 *   on first contact. A different id (sandbox ↔ production) needs the app restarted.
 * - It's authorized with the store's OAuth access token and location from Pavilion
 *   (GET /payments/pos-app/square, as the signed-in staff member), as early as possible and again when
 *   Square drops the authorization (a token runs out after 30 days; Pavilion refreshes it).
 * - Payments are online only (Tap to Pay can't take offline payments, and Pavilion checks every payment with Square).
 *
 * All calls happen on the main thread.
 */
class SquareProvider(private val app: Application, private val prefs: Prefs) : PaymentProvider {

    override val id = "square"
    override var onChange: (() -> Unit)? = null

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private var initializedWith: String? = null
    private var problem: Availability? = null  // why we couldn't authorize, last time we tried
    private var authorizing = false
    private var lastAttempt = 0L
    private var charging = false
    private val callbacks = mutableListOf<CallbackReference>()

    fun initializeFromSavedId() {
        prefs.squareApplicationId?.takeIf { it.isNotBlank() }?.let { initialize(it) }
    }

    val initialized get() = initializedWith != null

    private fun initialize(applicationId: String) {
        MobilePaymentsSdk.initialize(applicationId, app)
        initializedWith = applicationId
        callbacks += MobilePaymentsSdk.authorizationManager().setAuthorizationStateChangedCallback { state ->
            if (!state.isAuthorized && !state.isAuthorizationInProgress && !authorizing) {
                MockReader.hide()
                main.post { prepare(force = true) }  // the token ran out or Square signed us out: sign in again
            }
            changed()
        }
        callbacks += MobilePaymentsSdk.readerManager().setReaderChangedCallback { changed() }
        callbacks += MobilePaymentsSdk.paymentManager().setAvailableCardEntryMethodChangedCallback { changed() }
    }

    private fun changed() {
        main.post { onChange?.invoke() }
    }

    private fun isAuthorized() = initialized && MobilePaymentsSdk.authorizationManager().authorizationState.isAuthorized

    /**
     * Fetch Square's credentials from Pavilion and authorize the SDK, unless it already is or is on its way. `force`
     * (a page loaded, the app came back, Square signed out) always tries; otherwise (the page asking whether Tap to
     * Pay is available) at most every 3 seconds. A wait after a page load once kept the lock screen's "sign in first"
     * answer after someone signed in, until the app restarted.
     */
    override fun prepare(force: Boolean) {
        if (authorizing || isAuthorized()) return
        val now = SystemClock.elapsedRealtime()
        if (!force && now - lastAttempt < 3_000) return
        val origin = prefs.serverOrigin ?: return
        authorizing = true
        lastAttempt = now
        io.execute {
            val result = runCatching { Http.getJson("$origin/payments/pos-app/square", withCookies = true) }
            main.post {
                authorizing = false
                result.fold(onSuccess = { authorizeWith(it) }, onFailure = { error ->
                    problem = when {
                        // 401 (or a redirect to the lock screen): nobody signed in on the register
                        error is Http.HttpError && error.status in setOf(301, 302, 401) -> Availability(false, "signed_out", error.message)
                        // 403: signed in, but Pavilion said no (this device isn't registered, no register app, not HTTPS…)
                        error is Http.HttpError && error.status == 403 -> Availability(false, "refused", error.message)
                        error is Http.HttpError -> Availability(false, "server", error.message)
                        else -> Availability(false, "no_network", error.message)
                    }
                    Log.i(TAG, "No Square credentials yet: ${problem?.reason} ${error.message}")
                    changed()
                })
            }
        }
    }

    private fun authorizeWith(json: JSONObject) {
        val applicationId = json.optString("applicationId")
        val token = json.optString("accessToken")
        val locationId = json.optString("locationId")
        if (applicationId.isEmpty() || token.isEmpty() || locationId.isEmpty()) {
            problem = Availability(false, "server", "Pavilion's Square settings are incomplete")
            return changed()
        }
        if (initializedWith == null) {
            prefs.squareApplicationId = applicationId
            initialize(applicationId)
        } else if (initializedWith != applicationId) {  // the SDK is initialized once per process
            prefs.squareApplicationId = applicationId
            problem = Availability(false, "restart_needed", "Pavilion switched Square accounts")
            return changed()
        }
        val auth = MobilePaymentsSdk.authorizationManager()
        if (auth.authorizationState.isAuthorized) {
            if (auth.location?.locationId == locationId) return afterAuthorized()
            auth.deauthorize()  // the store picked another location
        }
        authorizing = true
        callbacks += auth.authorize(token, locationId) { result ->
            authorizing = false
            when (result) {
                is Result.Success -> afterAuthorized()
                is Result.Failure -> {
                problem = Availability(false, when (result.errorCode) {
                    AuthorizeErrorCode.NO_NETWORK -> "no_network"
                    AuthorizeErrorCode.UNSUPPORTED_COUNTRY -> "unsupported_country"
                    AuthorizeErrorCode.OBSOLETE_SDK -> "update_needed"
                    else -> "not_authorized"
                }, result.errorMessage)
                Log.w(TAG, "Square authorization failed: ${result.errorCode} ${result.errorMessage} ${result.debugMessage}")
                changed()
                }
            }
        }
    }

    private fun afterAuthorized() {
        problem = null
        MockReader.showIfSandbox()
        changed()
    }

    override fun availability(): Availability {
        if (!isAuthorized()) return problem ?: Availability(false, "not_authorized")
        if (Permissions.missing(app).isNotEmpty()) return Availability(false, "permissions")
        val location = app.getSystemService(Context.LOCATION_SERVICE) as LocationManager
        if (!LocationManagerCompat.isLocationEnabled(location)) return Availability(false, "location_off")
        if (MobilePaymentsSdk.isSandboxEnvironment()) return Availability(true)  // the simulated reader, not this phone's NFC
        val nfc = NfcAdapter.getDefaultAdapter(app) ?: return Availability(false, "no_nfc")
        if (!nfc.isEnabled) return Availability(false, "nfc_off")
        val manager = MobilePaymentsSdk.readerManager()
        if (!manager.tapToPaySettings.isDeviceCapable()) return Availability(false, "unsupported_device")
        val readers: List<ReaderInfo> = manager.getReaders()
        // Square shows Tap to Pay only while no other reader is paired with the phone
        if (readers.any { it.model != ReaderInfo.Model.TAP_TO_PAY }) return Availability(false, "reader_paired")
        // A capable phone is its own "reader" (model TAP_TO_PAY): it must be Ready
        val tap = readers.firstOrNull { it.model == ReaderInfo.Model.TAP_TO_PAY }
            ?: return Availability(false, "reader_not_ready", "No Tap to Pay reader yet")
        return when (val status = tap.status) {
            is ReaderInfo.Status.Ready -> Availability(true)
            is ReaderInfo.Status.ConnectingToSquare, is ReaderInfo.Status.ConnectingToDevice ->
                Availability(false, "reader_not_ready", "Connecting to Square")
            is ReaderInfo.Status.Faulty -> Availability(false, "reader_unavailable", "FAULTY")
            is ReaderInfo.Status.ReaderUnavailable -> unavailable(tap, status.reason)
            else -> Availability(false, "reader_not_ready", (status as Any?)?.javaClass?.simpleName)
        }
    }

    private var lastRetry = 0L

    /** Why Square won't let this phone take taps, in the register's words; retry the connection when that can help. */
    private fun unavailable(tap: ReaderInfo, reason: ReaderUnavailableReason): Availability {
        val code = when (reason) {
            ReaderUnavailableReason.DEVICE_DEVELOPER_MODE -> "developer_mode"
            ReaderUnavailableReason.DEVICE_ROOTED -> "rooted"
            ReaderUnavailableReason.DEVICE_NOT_SUPPORTED, ReaderUnavailableReason.READER_NOT_SUPPORTED -> "unsupported_device"
            ReaderUnavailableReason.MICROPHONE_PERMISSION_REQUIRED -> "permissions"
            ReaderUnavailableReason.MERCHANT_SUSPENDED, ReaderUnavailableReason.MERCHANT_INELIGIBLE,
            ReaderUnavailableReason.MERCHANT_NOT_ACTIVATED -> "merchant"
            ReaderUnavailableReason.SECURE_CONNECTION_NETWORK_FAILURE -> "no_network"
            ReaderUnavailableReason.SECURE_CONNECTION_TO_SQUARE_FAILURE -> "secure_connection"
            ReaderUnavailableReason.READER_UPDATE_FAILED, ReaderUnavailableReason.BLOCKING_UPDATE,
            ReaderUnavailableReason.READER_FIRMWARE_UPDATE_REQUIRED -> "updating"
            else -> "reader_unavailable"
        }
        if (reason == ReaderUnavailableReason.SECURE_CONNECTION_TO_SQUARE_FAILURE ||
            reason == ReaderUnavailableReason.SECURE_CONNECTION_NETWORK_FAILURE) {
            val now = SystemClock.elapsedRealtime()
            if (now - lastRetry > 20_000) {
                lastRetry = now
                val result = MobilePaymentsSdk.readerManager().retryConnection(tap)
                Log.i(TAG, "Tap to Pay unavailable ($reason): retrying, $result")
            }
        }
        Log.i(TAG, "Tap to Pay unavailable: $reason")
        return Availability(false, code, reason.name)
    }

    override fun charge(activity: Activity, request: ChargeRequest, done: (ChargeResult) -> Unit) {
        if (charging) return done(ChargeResult.failed(id, "busy", "A payment is already in progress"))
        val ready = availability()
        if (!ready.available) return done(ChargeResult.failed(id, ready.reason ?: "not_authorized", ready.message))
        val currency = CurrencyCode.entries.firstOrNull { it.name == request.currency }
            ?: return done(ChargeResult.failed(id, "bad_request", "Square can't take ${request.currency}"))
        val locationCurrency = MobilePaymentsSdk.authorizationManager().location?.currencyCode
        if (locationCurrency != null && locationCurrency != currency) {
            return done(ChargeResult.failed(id, "bad_request", "The Square location takes ${locationCurrency.name}"))
        }
        val parameters = PaymentParameters.Builder(
            Money(request.amountCents, currency),
            ProcessingMode.ONLINE_ONLY,  // Tap to Pay is online only, and Pavilion checks every payment with Square
            false,                       // no card surcharges: the amount must be exactly what Pavilion asked for
            request.idempotencyKey,      // paymentAttemptId: Square refuses a second payment with the same one
        )
            .referenceId(request.orderId)
            .autocomplete(true)
            .apply { request.note?.let { note(it) } }
            .build()
        charging = true
        MobilePaymentsSdk.paymentManager().startPaymentActivity(parameters, PromptParameters(PromptMode.DEFAULT, emptyList())) { result ->
            charging = false
            when (result) {
                is Result.Success -> when (val payment = result.value) {
                    is Payment.OnlinePayment -> done(ChargeResult(ChargeResult.Status.SUCCEEDED, id, paymentId = payment.id))
                    else -> done(ChargeResult.failed(id, "offline", "Square stored the payment offline"))
                }
                is Result.Failure -> {
                    Log.w(TAG, "Payment failed: ${result.errorCode} ${result.errorMessage} ${result.debugMessage}")
                    done(failure(result.errorCode, result.errorMessage))
                }
            }
            changed()
        }
    }

    private fun failure(code: PaymentErrorCode?, message: String?): ChargeResult = when (code) {
        PaymentErrorCode.CANCELED -> ChargeResult(ChargeResult.Status.CANCELED, id)
        PaymentErrorCode.NOT_AUTHORIZED -> ChargeResult.failed(id, "not_authorized", message)
        PaymentErrorCode.TIMEOUT -> ChargeResult.failed(id, "timeout", message)
        PaymentErrorCode.LOCATION_SERVICES_DISABLED -> ChargeResult.failed(id, "location_off", message)
        PaymentErrorCode.DEVICE_CLOCK_SKEWED -> ChargeResult.failed(id, "clock_skewed", message)
        PaymentErrorCode.CONSENT_NOT_PROVIDED -> ChargeResult.failed(id, "consent", message)
        PaymentErrorCode.OBSOLETE_SDK -> ChargeResult.failed(id, "update_needed", message)
        else -> ChargeResult.failed(id, "sdk_error", message)
    }

    /** Square's own settings screen: paired readers, the authorized location, analytics consent. */
    fun showSettings(): Boolean {
        if (!initialized) return false
        MobilePaymentsSdk.settingsManager().showSettings { }
        return true
    }

    /** A line for the settings screen. */
    fun describe(): String {
        // Before Pavilion has ever given Square's details, say why it hasn't
        if (!initialized) return problem?.let { "Not set up: ${it.reason}${it.message?.let { m -> " ($m)" } ?: ""}" } ?: "Not set up yet"
        val location = MobilePaymentsSdk.authorizationManager().location
        val environment = if (MobilePaymentsSdk.isSandboxEnvironment()) "sandbox" else "production"
        val state = availability()
        return listOfNotNull(
            location?.let { "${it.businessName} · ${it.name} ($environment)" },
            if (state.available) "Tap to Pay ready" else "Not ready: ${state.reason}${state.message?.let { " ($it)" } ?: ""}",
        ).joinToString("\n")
    }

    companion object {
        private const val TAG = "PavilionSquare"
    }
}
