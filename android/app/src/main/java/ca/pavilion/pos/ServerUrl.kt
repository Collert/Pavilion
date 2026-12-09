package ca.pavilion.pos

import java.net.URI

/**
 * The Pavilion server's address, as typed on the setup screen. Only HTTPS is accepted, and only the origin is kept
 * (scheme, host and port): the bridge is exposed to exactly that origin, and the app opens its pages under it.
 */
object ServerUrl {

    sealed class Parsed {
        data class Ok(val origin: String) : Parsed()
        data class Invalid(val reason: Reason) : Parsed()
    }

    enum class Reason { EMPTY, NOT_HTTPS, BAD_ADDRESS }

    /** "pavilion.example.com", "https://pavilion.example.com/apps/" → "https://pavilion.example.com" */
    fun parse(input: String): Parsed {
        val text = input.trim()
        if (text.isEmpty()) return Parsed.Invalid(Reason.EMPTY)
        val withScheme = if ("://" in text) text else "https://$text"
        val uri = try {
            URI(withScheme)
        } catch (e: Exception) {
            return Parsed.Invalid(Reason.BAD_ADDRESS)
        }
        if (!uri.scheme.equals("https", ignoreCase = true)) return Parsed.Invalid(Reason.NOT_HTTPS)
        val host = uri.host?.lowercase() ?: return Parsed.Invalid(Reason.BAD_ADDRESS)
        if (uri.userInfo != null || !host.contains('.') && host != "localhost") return Parsed.Invalid(Reason.BAD_ADDRESS)
        val port = if (uri.port == -1 || uri.port == 443) "" else ":${uri.port}"
        return Parsed.Ok("https://$host$port")
    }

    /** Whether `url` is a page of the Pavilion server at `origin` (same scheme, host and port). */
    fun isSameOrigin(url: String?, origin: String): Boolean {
        if (url == null) return false
        return try {
            val uri = URI(url)
            val port = if (uri.port == -1 || uri.port == 443) "" else ":${uri.port}"
            uri.scheme.equals("https", true) && "https://${uri.host?.lowercase()}$port" == origin
        } catch (e: Exception) {
            false
        }
    }
}
