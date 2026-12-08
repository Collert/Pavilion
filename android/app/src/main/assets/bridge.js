// window.PavilionPay: injected by the Pavilion POS Android app into the Pavilion server's pages only (the app's
// configured origin). It wraps the app's message channel (window.PavilionPayNative) in promises. Contract:
// docs/pos-bridge.md. In a normal browser none of this exists and Pavilion keeps its usual card flow.
(function () {
    "use strict";
    if (window.PavilionPay || !window.PavilionPayNative) return;
    var native = window.PavilionPayNative;
    var pending = new Map();
    var nextId = 1;
    var charging = false;

    native.addEventListener("message", function (event) {
        var message;
        try { message = JSON.parse(event.data); } catch (e) { return; }
        if (message.event) {
            window.dispatchEvent(new CustomEvent("pavilionpay:" + message.event, { detail: message.detail || null }));
            return;
        }
        var call = pending.get(message.id);
        if (!call) return;
        pending.delete(message.id);
        if (message.ok) call.resolve(message.result);
        else {
            var error = new Error((message.error && message.error.message) || "PavilionPay error");
            error.code = (message.error && message.error.code) || "bridge_error";
            call.reject(error);
        }
    });

    function call(method, args) {
        return new Promise(function (resolve, reject) {
            var id = nextId++;
            pending.set(id, { resolve: resolve, reject: reject });
            native.postMessage(JSON.stringify({ id: id, method: method, args: args || {} }));
        });
    }

    function busy() {
        var error = new Error("A card payment is already in progress");
        error.code = "busy";
        return Promise.reject(error);
    }

    var api = Object.freeze({
        version: 1,
        isAvailable: function () { return call("isAvailable"); },
        charge: function (request) {
            if (charging) return busy();  // one at a time (the app also refuses a second one)
            charging = true;
            return call("charge", request).finally(function () { charging = false; });
        },
    });
    Object.defineProperty(window, "PavilionPay", { value: api, writable: false, configurable: false, enumerable: true });
})();
