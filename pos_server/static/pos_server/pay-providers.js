// Card payments taken by the device the register runs on (docs/pos-bridge.md).
//
// In the Pavilion POS Android app (android/), the page gets `window.PavilionPay`: the phone takes the card itself (Square's
// Tap to Pay). In a browser there's no bridge and the register keeps its Terminal / customer's phone flow unchanged.
// The bridge is provider-agnostic; what it reports is kept here so the register can ask `onDevice()` without waiting.

const t = (text) => gettext(text);
const CHECK_MS = 4000;  // a bridge that doesn't answer counts as unavailable

let state = { present: !!window.PavilionPay, available: false, provider: null, reason: "" };
const listeners = new Set();

function withTimeout(promise, ms) {
    return Promise.race([promise, new Promise((_resolve, reject) => setTimeout(() => reject(new Error("timeout")), ms))]);
}

// Ask the app whether it can take a card now (NFC can be turned off, permissions taken away, a reader paired...)
export async function check() {
    if (!window.PavilionPay) return state;
    let answer;
    try {
        answer = await withTimeout(window.PavilionPay.isAvailable(), CHECK_MS);
    } catch {
        answer = { available: false, reason: "bridge_error" };
    }
    state = { present: true, available: !!answer?.available, provider: answer?.provider || null, reason: answer?.reason || "",
              message: answer?.message || "" };
    listeners.forEach((listener) => listener(state));
    return state;
}

// The provider when the phone can take the card, else null (then the register uses the Terminal or a QR code)
export function onDevice() {
    return state.available ? state : null;
}

// {present, available, provider, reason}: present = we're in the app, whatever it says
export function deviceState() {
    return state;
}

export function onChange(listener) {
    listeners.add(listener);
}

// Take `request` ({amountCents, currency, orderId, idempotencyKey, note}) on the phone. Always resolves to
// {status: "succeeded"|"canceled"|"failed", provider, paymentId?, error?: {code, message}}.
export async function charge(request) {
    try {
        const result = await window.PavilionPay.charge(request);
        if (result && ["succeeded", "canceled", "failed"].includes(result.status)) return result;
        return { status: "failed", provider: state.provider, error: { code: "bad_result", message: "" } };
    } catch (error) {
        return { status: "failed", provider: state.provider, error: { code: error?.code || "bridge_error", message: error?.message || "" } };
    }
}

// What a reason or error code means, for the cashier
const REASONS = {
    not_authorized: () => t("The phone isn't signed in to Square yet. Wait a moment, or reopen the app."),
    no_nfc: () => t("This phone has no NFC, so it can't take tapped cards."),
    nfc_off: () => t("NFC is off. Turn it on in the phone's settings."),
    permissions: () => t("The app is missing a permission it needs. Open the app's settings and allow it."),
    location_off: () => t("Location is off. Square needs it to take payments."),
    reader_paired: () => t("A Square reader is paired with this phone. Forget it in the app's Square settings to use Tap to Pay."),
    unsupported_device: () => t("This phone can't use Tap to Pay."),
    busy: () => t("Another card payment is already running."),
    timeout: () => t("The card wasn't tapped in time."),
    no_network: () => t("The phone is offline."),
    clock_skewed: () => t("The phone's clock is wrong. Set it to automatic."),
    declined: () => t("The card was declined."),
    bridge_error: () => t("The app didn't answer."),
    signed_out: () => t("Sign in on the register, then Tap to Pay gets ready."),
    server: (m) => t("Pavilion couldn't give the phone Square's details. Check Square on the admin's Payments page.") + (m ? ` (${m})` : ""),
    refused: (m) => interpolate(t("Pavilion turned the phone away: %s"), [m || "403"]),
    restart_needed: () => t("Square's account changed. Close the app and open it again."),
    unsupported_country: () => t("Square doesn't take payments in this country."),
    update_needed: () => t("This version of the app is too old for Square. Update the app."),
    reader_not_ready: () => t("Tap to Pay is still getting ready. Try again in a moment."),
    developer_mode: () => t("Square won't take taps while the phone's Developer options are on. Turn them off in the phone's settings."),
    rooted: () => t("Square won't take taps on a rooted phone."),
    merchant: (m) => interpolate(t("Square's account can't take Tap to Pay yet (%s). Check the Square Dashboard."), [m]),
    secure_connection: () => t("The phone couldn't connect securely to Square. It's trying again; if it keeps failing, check this app's signature in Square's Developer Console."),
    updating: () => t("Square is updating Tap to Pay on this phone. Try again in a few minutes."),
    reader_unavailable: (m) => interpolate(t("Square says Tap to Pay can't be used right now (%s)."), [m || "?"]),
    consent: () => t("Answer Square's question about analytics in the app's Square settings first."),
    offline: () => t("Square couldn't be reached, so the card wasn't charged."),
    bad_request: () => t("The app refused the payment details."),
    sdk_error: () => t("Square reported a problem on the phone."),
};

// A reason code, an error ({code, message}) or the device state ({reason, message})
export function reasonText(codeOrError) {
    const code = typeof codeOrError === "string" ? codeOrError : codeOrError?.code || codeOrError?.reason;
    const message = typeof codeOrError === "object" ? codeOrError?.message : "";
    return REASONS[code]?.(message) || message || t("Something went wrong on the phone.");
}

if (window.PavilionPay) {
    check();
    // Coming back to the register (from the phone's settings, say) checks again
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") check(); });
    // and the app says when it changes by itself (Square finished signing in, say)
    window.addEventListener("pavilionpay:change", () => check());
}
