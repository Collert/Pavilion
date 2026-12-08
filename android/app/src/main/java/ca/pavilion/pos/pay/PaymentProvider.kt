package ca.pavilion.pos.pay

import android.app.Activity

/**
 * A way for this phone to take a card payment itself. Square's Tap to Pay is the only one for now; another provider
 * implements this interface and the bridge (ca.pavilion.pos.bridge) and the web page stay as they are.
 * The contract the page sees is docs/pos-bridge.md.
 */
interface PaymentProvider {
    /** Short name sent to the page: "square". */
    val id: String

    /** Whether a card can be taken right now, and if not, why (a reason code from docs/pos-bridge.md). */
    fun availability(): Availability

    /** Get ready to take payments (sign in to the provider and so on), so the first charge has no wait. */
    fun prepare(force: Boolean = false)

    /** Take one payment. `done` is called once, on the main thread. */
    fun charge(activity: Activity, request: ChargeRequest, done: (ChargeResult) -> Unit)

    /** Called with no arguments whenever availability may have changed. */
    var onChange: (() -> Unit)?
}

data class Availability(val available: Boolean, val reason: String? = null, val message: String? = null)

data class ChargeRequest(
    val amountCents: Long,
    val currency: String,
    /** Pavilion's id for this payment (its checkout id): the provider's reference id. */
    val orderId: String,
    /** Unique per attempt: Square's paymentAttemptId. */
    val idempotencyKey: String,
    val note: String?,
)

data class ChargeResult(
    val status: Status,
    val provider: String,
    val paymentId: String? = null,
    val errorCode: String? = null,
    val errorMessage: String? = null,
) {
    enum class Status(val wire: String) { SUCCEEDED("succeeded"), CANCELED("canceled"), FAILED("failed") }

    companion object {
        fun failed(provider: String, code: String, message: String? = null) = ChargeResult(Status.FAILED, provider, errorCode = code, errorMessage = message)
    }
}
