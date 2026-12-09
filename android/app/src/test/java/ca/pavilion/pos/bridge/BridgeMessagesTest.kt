package ca.pavilion.pos.bridge

import ca.pavilion.pos.pay.Availability
import ca.pavilion.pos.pay.ChargeResult
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Test

class BridgeMessagesTest {
    private val good = """{"amountCents": 1523, "currency": "cad", "orderId": "tap-abc", "idempotencyKey": "tap-abc", "note": "Pavilion register"}"""

    @Test fun parsesACall() {
        val call = BridgeMessages.parseCall("""{"id": 3, "method": "charge", "args": $good}""")
        assertEquals(3L, call.id)
        assertEquals("charge", call.method)
        val request = BridgeMessages.parseCharge(call.args)
        assertEquals(1523L, request.amountCents)
        assertEquals("CAD", request.currency)
        assertEquals("tap-abc", request.orderId)
        assertEquals("Pavilion register", request.note)
    }

    @Test fun refusesBadCalls() {
        assertThrows(BridgeMessages.BadRequest::class.java) { BridgeMessages.parseCall("nope") }
        assertThrows(BridgeMessages.BadRequest::class.java) { BridgeMessages.parseCall("""{"method": "charge"}""") }
    }

    @Test fun refusesBadCharges() {
        fun bad(change: JSONObject.() -> Unit) = assertThrows(BridgeMessages.BadRequest::class.java) {
            BridgeMessages.parseCharge(JSONObject(good).apply(change))
        }
        bad { put("amountCents", 0) }
        bad { put("amountCents", -5) }
        bad { put("amountCents", 12.5) }  // cents are whole
        bad { put("amountCents", "1523") }
        bad { put("amountCents", BridgeMessages.MAX_CENTS + 1) }
        bad { put("currency", "dollars") }
        bad { remove("orderId") }
        bad { put("orderId", "x".repeat(41)) }  // Square's reference id is at most 40 characters
        bad { put("idempotencyKey", "") }
    }

    @Test fun answers() {
        val available = JSONObject(BridgeMessages.ok(1, BridgeMessages.availability("square", Availability(false, "nfc_off"))))
        assertEquals(true, available.getBoolean("ok"))
        assertFalse(available.getJSONObject("result").getBoolean("available"))
        assertEquals("nfc_off", available.getJSONObject("result").getString("reason"))

        val paid = JSONObject(BridgeMessages.chargeResult(ChargeResult(ChargeResult.Status.SUCCEEDED, "square", paymentId = "pay-1")).toString())
        assertEquals("succeeded", paid.getString("status"))
        assertEquals("pay-1", paid.getString("paymentId"))
        assertFalse(paid.has("error"))

        val failed = BridgeMessages.chargeResult(ChargeResult.failed("square", "timeout", "Too slow"))
        assertEquals("failed", failed.getString("status"))
        assertEquals("timeout", failed.getJSONObject("error").getString("code"))

        val busy = JSONObject(BridgeMessages.error(2, "busy", "One at a time"))
        assertFalse(busy.getBoolean("ok"))
        assertEquals("busy", busy.getJSONObject("error").getString("code"))
    }
}
