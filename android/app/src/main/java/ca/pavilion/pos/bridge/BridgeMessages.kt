package ca.pavilion.pos.bridge

import ca.pavilion.pos.pay.Availability
import ca.pavilion.pos.pay.ChargeRequest
import ca.pavilion.pos.pay.ChargeResult
import org.json.JSONObject

/**
 * The messages between bridge.js (in the page) and the app. Page → app: {"id": 1, "method": "isAvailable"|"charge",
 * "args": {...}}. App → page: {"id": 1, "ok": true, "result": {...}} or {"id": 1, "ok": false, "error": {code, message}},
 * and events {"event": "change"}. See docs/pos-bridge.md.
 */
object BridgeMessages {

    data class Call(val id: Long, val method: String, val args: JSONObject)

    class BadRequest(val code: String, message: String) : Exception(message)

    const val MAX_CENTS = 1_000_000L  // $10,000: anything bigger is a mistake at a café register

    fun parseCall(text: String): Call {
        val json = try { JSONObject(text) } catch (e: Exception) { throw BadRequest("bad_request", "Not JSON") }
        val id = json.optLong("id", -1)
        val method = json.optString("method")
        if (id < 0 || method.isEmpty()) throw BadRequest("bad_request", "id and method are required")
        return Call(id, method, json.optJSONObject("args") ?: JSONObject())
    }

    /** Check a charge request from the page; every field must be there and make sense. */
    fun parseCharge(args: JSONObject): ChargeRequest {
        val cents = args.opt("amountCents")
        val amount = (cents as? Number)?.toLong()
        if (amount == null || amount.toDouble() != (cents as Number).toDouble() || amount <= 0 || amount > MAX_CENTS) {
            throw BadRequest("bad_request", "amountCents must be a whole number of cents between 1 and $MAX_CENTS")
        }
        val currency = args.optString("currency").uppercase()
        if (!Regex("^[A-Z]{3}$").matches(currency)) throw BadRequest("bad_request", "currency must be a 3-letter code")
        val orderId = args.optString("orderId").trim()
        if (orderId.isEmpty() || orderId.length > 40) throw BadRequest("bad_request", "orderId must be 1 to 40 characters")
        val key = args.optString("idempotencyKey").trim()
        if (key.isEmpty() || key.length > 64) throw BadRequest("bad_request", "idempotencyKey must be 1 to 64 characters")
        val note = args.optString("note").takeIf { it.isNotBlank() }?.take(500)
        return ChargeRequest(amount, currency, orderId, key, note)
    }

    fun availability(provider: String, a: Availability): JSONObject = JSONObject()
        .put("available", a.available)
        .put("provider", provider)
        .apply {
            a.reason?.let { put("reason", it) }
            a.message?.let { put("message", it) }
        }

    fun chargeResult(r: ChargeResult): JSONObject = JSONObject()
        .put("status", r.status.wire)
        .put("provider", r.provider)
        .apply {
            r.paymentId?.let { put("paymentId", it) }
            if (r.errorCode != null) put("error", JSONObject().put("code", r.errorCode).put("message", r.errorMessage ?: ""))
        }

    fun ok(id: Long, result: JSONObject): String = JSONObject().put("id", id).put("ok", true).put("result", result).toString()

    fun error(id: Long, code: String, message: String): String =
        JSONObject().put("id", id).put("ok", false).put("error", JSONObject().put("code", code).put("message", message)).toString()

    fun event(name: String): String = JSONObject().put("event", name).toString()
}
