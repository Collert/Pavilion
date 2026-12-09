package ca.pavilion.pos.bridge

import android.app.Activity
import android.net.Uri
import android.webkit.WebView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import ca.pavilion.pos.ServerUrl
import ca.pavilion.pos.pay.PaymentProvider

/**
 * window.PavilionPay for the Pavilion server's pages, and for nothing else.
 *
 * WebViewCompat.addWebMessageListener and addDocumentStartJavaScript take an origin allowlist: the message channel
 * (window.PavilionPayNative) and bridge.js are only put into frames of the configured Pavilion origin, so a third-party
 * page (or an iframe from elsewhere) never sees them. No addJavascriptInterface. Contract: docs/pos-bridge.md.
 */
class PayBridge(
    private val activity: Activity,
    private val webView: WebView,
    private val origin: String,
    private val provider: PaymentProvider,
) {
    private var replyTo: JavaScriptReplyProxy? = null
    private var charging = false

    /** False when this phone's Android System WebView is too old for an origin-restricted bridge. */
    fun attach(): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)
        ) return false
        val rules = setOf(origin)
        WebViewCompat.addWebMessageListener(webView, "PavilionPayNative", rules) { _, message, sourceOrigin, isMainFrame, reply ->
            onMessage(message, sourceOrigin, isMainFrame, reply)
        }
        val script = activity.assets.open("bridge.js").bufferedReader().use { it.readText() }
        WebViewCompat.addDocumentStartJavaScript(webView, script, rules)
        provider.onChange = { replyTo?.postMessage(BridgeMessages.event("change")) }
        return true
    }

    private fun onMessage(message: WebMessageCompat, sourceOrigin: Uri, isMainFrame: Boolean, reply: JavaScriptReplyProxy) {
        // The allowlist already limits this to our origin; check again, and only the top page may pay
        if (!isMainFrame || !ServerUrl.isSameOrigin(sourceOrigin.toString(), origin)) return
        replyTo = reply
        val call = try {
            BridgeMessages.parseCall(message.data ?: "")
        } catch (e: BridgeMessages.BadRequest) {
            return
        }
        when (call.method) {
            "isAvailable" -> {
                val availability = provider.availability()
                reply.postMessage(BridgeMessages.ok(call.id, BridgeMessages.availability(provider.id, availability)))
                // Not ready: try again now (someone may have signed in since); a "change" event follows if that helps
                if (!availability.available) provider.prepare()
            }
            "charge" -> {
                if (charging) return reply.postMessage(BridgeMessages.error(call.id, "busy", "A card payment is already in progress"))
                val request = try {
                    BridgeMessages.parseCharge(call.args)
                } catch (e: BridgeMessages.BadRequest) {
                    return reply.postMessage(BridgeMessages.error(call.id, e.code, e.message ?: ""))
                }
                charging = true
                provider.charge(activity, request) { result ->
                    charging = false
                    reply.postMessage(BridgeMessages.ok(call.id, BridgeMessages.chargeResult(result)))
                }
            }
            else -> reply.postMessage(BridgeMessages.error(call.id, "unknown_method", call.method))
        }
    }
}
