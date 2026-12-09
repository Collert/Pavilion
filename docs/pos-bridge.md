# The PavilionPay bridge

How Pavilion's register talks to the **Pavilion POS** Android app (`android/`) to take cards with Square Tap to Pay.

In a normal browser none of this exists: `window.PavilionPay` is undefined and the register keeps its usual card flow
(the register's Square Terminal, else a QR code for the customer's phone).

## Where it exists

The app injects `window.PavilionPay` (from `android/app/src/main/assets/bridge.js`) **only into pages from the server
address set in the app** (one origin, HTTPS), and only in the main frame:

- `WebViewCompat.addDocumentStartJavaScript(bridge.js, {origin})` adds the script.
- `WebViewCompat.addWebMessageListener("PavilionPayNative", {origin})` adds the channel it talks through. The app
  checks the origin and `isMainFrame` again on every message (`bridge/PayBridge.kt`).
- Links to other sites open in the phone's browser, so third-party pages never run inside the app.
- If the phone's WebView is too old for these APIs, the app has no bridge at all (no `addJavascriptInterface`
  fallback) and the register falls back to its usual flow.

`window.PavilionPay` is frozen and can't be replaced.

## API (version 1)

```js
PavilionPay.version          // 1
await PavilionPay.isAvailable()
// → {available: true,  provider: "square"}
// → {available: false, provider: "square", reason: "nfc_off", message?: "…"}

await PavilionPay.charge({
  amountCents: 1250,          // integer, 1 … 1 000 000
  currency: "CAD",            // ISO 4217, 3 letters
  orderId: "tap-…",           // 1 … 40 characters: Square's reference_id
  idempotencyKey: "tap-…",    // 1 … 64 characters: Square's paymentAttemptId
  note: "Pavilion register",  // optional, shown on the payment in Square
})
// → {status: "succeeded", provider: "square", paymentId: "…"}
// → {status: "canceled",  provider: "square", error?: {code, message}}
// → {status: "failed",    provider: "square", error: {code, message}}
```

- `charge` **resolves** for every payment outcome. It **rejects** only when the call itself is wrong: a bad request
  (`error.code = "bad_request"`) or a second charge while one is running (`"busy"`, rejected straight away in the
  page and again in the app).
- The result from the phone is never trusted on its own: Pavilion asks Square about the payment (below).
- When availability may have changed by itself (Square finished signing in, NFC turned on, a reader paired), the app
  fires `window` event **`pavilionpay:change`**; the page calls `isAvailable()` again. The register also checks again
  when it becomes visible.

### Reason and error codes

Shown to staff through `reasonText()` in `pos_server/static/pos_server/pay-providers.js` (translated there).

| Code | Meaning |
| --- | --- |
| `not_authorized` | The Square SDK isn't signed in yet |
| `signed_out` | Pavilion refused the credentials request: nobody is signed in on the register (or not allowed) |
| `server` | Pavilion couldn't give Square credentials (no Square connection, …) |
| `no_network` / `offline` | The phone is offline / Square couldn't be reached |
| `restart_needed` | The Square application id changed: the app must restart |
| `permissions` | A runtime permission is missing |
| `location_off` | Location services are off |
| `no_nfc` / `nfc_off` | No NFC / NFC turned off |
| `unsupported_device` | The phone can't do Tap to Pay |
| `reader_paired` | A Square reader is paired, which hides Tap to Pay |
| `reader_not_ready` | Tap to Pay is still setting up |
| `busy` | Another charge is running |
| `timeout` | No card was tapped in time |
| `declined` | The card was declined |
| `clock_skewed` | The phone's clock is wrong |
| `unsupported_country`, `update_needed`, `consent`, `sdk_error` | Square SDK problems (country, SDK too old, analytics consent in Canada, other) |
| `bad_request` | The app refused the charge request |
| `bridge_error` | The app didn't answer |

## Wire format (bridge.js ↔ app)

Strings of JSON over the `PavilionPayNative` channel:

- page → app: `{"id": 1, "method": "isAvailable" | "charge", "args": {…}}`
- app → page: `{"id": 1, "ok": true, "result": {…}}` or `{"id": 1, "ok": false, "error": {"code", "message"}}`
- app → page events: `{"event": "change"}` → `pavilionpay:change`

Parsed and checked in `android/app/src/main/java/ca/pavilion/pos/bridge/BridgeMessages.kt`.

## The register's flow

Pavilion creates the order *after* the payment, so the bridge's `orderId` is the id of a card checkout, not an order.

1. The register (in the app, `PavilionPay.isAvailable()` true) posts `register/card` with `{"tap": true, …}`.
   The server prices the cart and creates a `TerminalCheckout` of kind `tap` (`payments.square.start_tap_checkout`)
   with `checkout_id = "tap-<random>"`, and answers with the request to pass to the app:
   `{"checkoutId", "status", "tap": {amountCents, currency, orderId: checkoutId, idempotencyKey: checkoutId, note}}`.
2. The register calls `PavilionPay.charge(tap)`. Square's own payment screen takes over until the card is tapped.
3. On `succeeded`, the register posts `register/card/<checkoutId>` with `{"op": "verify", "paymentId"}`.
   `payments.square.verify_tap` gets the payment from Square's Payments API and accepts it only if it is
   **COMPLETED**, for **the checkout's amount in CAD**, with **`reference_id` = the checkout id**, at **the store's
   location**, and not already used by another checkout (`TerminalCheckout.payment_id` is unique). Verifying again with
   the same payment id returns the same answer (idempotent). The row becomes COMPLETED and `checkout` is published.
4. The register places the order with the checkout as its card payment; `create_order` claims it once, as with a
   Terminal checkout.
5. On `canceled` or `failed`, the register cancels the checkout (local only: nothing was charged) and says why.

If the phone can't reach Pavilion after a successful tap, the register shows "Check with Square":
`register/card/<id>?refresh=1` looks the payment up in Square by its reference id (`find_tap_payment`) and verifies it.

## Credentials

The app asks `GET /payments/pos-app/square` (with the WebView's cookies) after each page load (named plainly on purpose: a Cloudflare rule against "secret file scanners" blocked it as `square-credentials`):

- needs a signed-in staff member with the register app (`app.register`) on a registered device, HTTPS (except DEBUG);
  sent `no-cache`.
- answers `{"provider", "applicationId", "accessToken", "locationId", "environment", "currency", "expiresAt"}`: the store's connected Square account
  (`SquareConnection`, OAuth), or the `SQUARE_ACCESS_TOKEN` env token in sandbox only.

The app keeps the application id (the SDK is initialized with it at start) and never stores the access token; it
authorizes the SDK with it and drops it. To use a narrower token later, give the app its own OAuth connection with only
`PAYMENTS_WRITE`, `PAYMENTS_WRITE_IN_PERSON` and `MERCHANT_PROFILE_READ` and return that from
`payments/pos_app.py: square_credentials_for_app()`; nothing else changes.

## Updates

`GET /pos-app/version.json` (public, never cached; GitHub asked at most every 10 minutes):
`{"app": "pavilion-pos", "versionCode", "versionName", "apkUrl", "notes"}` (`versionCode` 0 when there is no release yet) from the newest `android-vX.Y.Z` GitHub
release with an `.apk` (`POS_APP_GITHUB_REPO`). The app also uses `"app": "pavilion-pos"` to check that an address
is a Pavilion server. Version code = `major × 10000 + minor × 100 + patch`.
