// Counting cash by coin and note (pos_server/_cash_count.html): how many of each, added up here for the screen.
// The server adds them up again (pos_server/cash.py).
import { fmt } from "./staff-ui.js";

const MAX = 9999;

export function wireCount(root, onChange = () => {}) {
    const inputs = [...root.querySelectorAll(".cc-qty")];
    const quantity = (input) => Math.min(MAX, parseInt(input.value, 10) || 0);
    const total = (kind) => inputs.reduce((sum, input) => sum + (!kind || input.dataset.kind === kind ? quantity(input) * Number(input.dataset.cents) : 0), 0);
    function show() {
        root.querySelectorAll("[data-cc-sub]").forEach((sub) => { sub.textContent = fmt(total(sub.dataset.ccSub)); });
        onChange(total());
    }
    root.addEventListener("input", (e) => {
        if (!e.target.matches(".cc-qty")) return;
        const digits = e.target.value.replace(/\D/g, "").slice(0, 4);
        if (digits !== e.target.value) e.target.value = digits;
        show();
    });
    root.addEventListener("focusin", (e) => { if (e.target.matches(".cc-qty")) e.target.select(); });
    root.addEventListener("click", (e) => {
        const step = e.target.closest("[data-cc-step]");
        if (!step) return;
        const input = step.parentElement.querySelector(".cc-qty");
        const next = Math.max(0, Math.min(MAX, quantity(input) + Number(step.dataset.ccStep)));
        input.value = next ? String(next) : "";
        show();
    });
    show();
    return {
        total,
        // {"2000": 4, "25": 12}: only what there is some of
        count: () => Object.fromEntries(inputs.filter((input) => quantity(input)).map((input) => [input.dataset.cents, quantity(input)])),
        clear: () => { inputs.forEach((input) => { input.value = ""; }); show(); },
    };
}
