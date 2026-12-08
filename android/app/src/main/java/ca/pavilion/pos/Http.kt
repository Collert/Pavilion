package ca.pavilion.pos

import android.webkit.CookieManager
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** A small HTTPS client for the few JSON calls the app makes itself (credentials, version.json). */
object Http {

    class HttpError(val status: Int, message: String) : Exception(message)

    /**
     * GET `url` and parse its JSON. With `withCookies`, sends the WebView's cookies for that address, so the server
     * sees the staff member signed in on the register (and the registered device). Call off the main thread.
     */
    fun getJson(url: String, withCookies: Boolean = false, timeoutMs: Int = 10_000): JSONObject {
        require(url.startsWith("https://")) { "HTTPS only" }
        val connection = URL(url).openConnection() as HttpURLConnection
        try {
            connection.connectTimeout = timeoutMs
            connection.readTimeout = timeoutMs
            connection.useCaches = false
            connection.instanceFollowRedirects = false  // a redirect means "sign in first", not somewhere to follow
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("User-Agent", userAgentSuffix())
            if (withCookies) CookieManager.getInstance().getCookie(url)?.let { connection.setRequestProperty("Cookie", it) }
            val status = connection.responseCode
            val body = (if (status in 200..299) connection.inputStream else connection.errorStream)
                ?.bufferedReader()?.use { it.readText() }.orEmpty()
            val json = try { JSONObject(body) } catch (e: Exception) { JSONObject() }
            if (status !in 200..299) throw HttpError(status, json.optString("message", "HTTP $status"))
            return json
        } finally {
            connection.disconnect()
        }
    }

    fun userAgentSuffix() = "PavilionPOS/${BuildConfig.VERSION_NAME}"
}
