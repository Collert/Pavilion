// The cash drawer (see docs/mockups/Cash drawer-html and pos_server/register.py: cash_drawer).
// Phases: pick (which cash drawer, when the store has some) -> closed (enter the starting cash) -> open (today's
// totals) -> count (enter what's there) -> done. Cash is counted coin by coin and note by note (cash-count.js) or
// typed as a total; the choice is remembered on this register.
import { $, el, fmt, keypad, post, toCents, dollars, toast, wireSheets } from "./staff-ui.js";
import { wireCount } from "./cash-count.js";

const boot = JSON.parse(document.getElementById("drawer-boot").textContent);
const t = (text) => gettext(text);
const time = (iso) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const when = (iso) => {
    const date = new Date(iso);
    const today = new Date();
    const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
    if (date.toDateString() === today.toDateString()) return interpolate(t("Today, %s"), [time(iso)]);
    if (date.toDateString() === yesterday.toDateString()) return interpolate(t("Yesterday, %s"), [time(iso)]);
    return date.toLocaleDateString([], { month: "short", day: "numeric" }) + ", " + time(iso);
};

const MODE_KEY = "pavilion-drawer-count";
const state = {
    phase: boot.drawer ? "open" : boot.boxes.length ? "pick" : "closed",
    drawer: boot.drawer,
    closed: null,
    box: null,         // the cash drawer being opened; null = a temporary one
    mode: localStorage.getItem(MODE_KEY) === "type" ? "type" : "count",
    entry: boot.last?.left || 20000,
    fresh: true,       // the next digit replaces the amount instead of adding to it
    moveIn: true,
    busy: false,
};

function render() {
    const { phase } = state;
    $("#entry-view").hidden = !(phase === "pick" || phase === "closed" || phase === "count");
    $("#open-view").hidden = phase !== "open";
    $("#done-view").hidden = phase !== "done";
    renderStatus();
    if (phase === "pick" || phase === "closed" || phase === "count") renderEntry();
    if (phase === "open") renderOpen();
    if (phase === "done") renderDone();
}

function renderStatus() {
    const pill = $("#status");
    pill.className = "status-pill";
    let text = t("Drawer closed");
    if (state.phase === "open") { pill.classList.add("open"); text = interpolate(t("Open since %s"), [time(state.drawer.openedAt)]); }
    if (state.phase === "count") { pill.classList.add("counting"); text = t("Counting the cash"); }
    if (state.phase === "done") text = interpolate(t("Closed at %s"), [time(state.closed.closedAt)]);
    $("#status-text").textContent = text;
}

const amountNow = () => (state.mode === "count" ? counter.total() : state.entry);

function renderPick() {
    const row = (title, note, onClick, disabled) => el("button", { className: "box-pick", attrs: disabled ? { disabled: "" } : {}, on: { click: onClick } }, [
        el("span", { className: "box-name", text: title }), el("span", { className: "sub", text: note }),
    ]);
    $("#box-list").replaceChildren(
        ...boot.boxes.map((box) => row(box.name,
            box.openOn ? interpolate(t("Open on %s"), [box.openOn])
                : box.amount === null ? t("Not counted yet") : interpolate(t("%s left in it"), [fmt(box.amount)]),
            () => startOpening(box), Boolean(box.openOn))),
        row(t("Temporary drawer"), t("Only for this shift, on this register"), () => startOpening(null)),
    );
}

function startOpening(box) {
    state.box = box;
    state.phase = "closed";
    state.entry = box ? (box.amount ?? box.standard ?? 0) : (boot.last?.left || 20000);
    state.fresh = true;
    counter.clear();
    render();
}

function renderEntry() {
    const picking = state.phase === "pick";
    const counting = state.phase === "count";
    const byCount = state.mode === "count";
    $("#entry-over").textContent = counting ? t("Closing count") : t("Starting cash");
    $("#entry-title").textContent = counting ? t("How much is in the drawer?")
        : picking ? t("Which drawer are you opening?")
        : state.box ? interpolate(t("Open %s"), [state.box.name]) : t("Open the drawer");
    $("#box-list").hidden = !picking;
    $("#entry-block").hidden = picking;
    $(".entry-foot").hidden = picking;
    if (picking) renderPick();
    const amount = $("#entry-amount");
    const text = fmt(amountNow());
    if (amount.textContent !== text) {
        amount.textContent = text;
        amount.classList.remove("bump");
        void amount.offsetWidth;
        amount.classList.add("bump");
    }
    $("#entry-mode").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.mode === state.mode)));
    $("#entry-count").hidden = !byCount;
    $("#entry-typed").hidden = byCount;
    $("#entry-chips").hidden = counting;
    $("#entry-hint").hidden = !counting;
    const chips = [...new Set([state.box?.standard, 10000, 15000, 20000, 25000].filter(Boolean))].slice(0, 4).sort((a, b) => a - b);
    $("#entry-chips").replaceChildren(...chips.map((value) => el("button", {
        text: fmt(value).replace(".00", ""), attrs: { "aria-pressed": String(state.entry === value) },
        on: { click: () => { state.entry = value; state.fresh = true; render(); } },
    })));
    const none = state.entry === 0;
    keys.clear.disabled = none;
    keys.back.disabled = none;
    const back = !counting && boot.boxes.length > 0;  // back to picking a drawer
    $("#count-cancel").hidden = !(counting || back);
    $("#count-cancel").textContent = counting ? t("Cancel") : t("Back");
    $("#entry-go").textContent = counting ? t("Close the drawer") : t("Open the drawer");
    $("#entry-go").disabled = (!counting && amountNow() === 0) || state.busy;

    $("#side-over").textContent = counting ? t("Before you close") : t("Before you start");
    $("#side-title").textContent = counting ? t("Count first, then see how you did.") : t("Count the float, then start selling.");
    $("#side-body").textContent = counting
        ? t("The expected amount stays hidden until you close, so the count is honest. You'll see the difference right after.")
        : t("Cash payments are blocked until the drawer is open. The starting cash is what you leave in the drawer to make change.");
    let facts = [];
    if (counting) {
        facts = [[t("Opened with"), fmt(state.drawer.opening)], [t("Opened at"), time(state.drawer.openedAt)]];
        if (state.drawer.box) facts.unshift([t("Cash drawer"), state.drawer.box]);
    } else if (state.box) {
        if (state.box.amount !== null) facts.push([t("Left in it"), fmt(state.box.amount)]);
        if (state.box.standard !== null) facts.push([t("Usually opens with"), fmt(state.box.standard)]);
    } else if (!picking && boot.last) {
        facts = [[t("Last close"), when(boot.last.closedAt)], [t("Left in the drawer"), fmt(boot.last.left)]];
    }
    $("#side-facts").replaceChildren(...facts.map(([label, value]) => el("div", { className: "fact" }, [el("span", { text: label }), el("span", { text: value })])));
}

let ready = false;  // wireCount reports its first total before `counter` and the keypad exist
const counter = wireCount($("#entry-count"), () => { if (ready && state.phase !== "open" && state.phase !== "done") renderEntry(); });
$("#entry-mode").addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (!button) return;
    state.mode = button.dataset.mode;
    localStorage.setItem(MODE_KEY, state.mode);
    render();
});

const keys = keypad($("#entry-keys"), {
    onDigit: (digit) => {
        const base = state.fresh ? 0 : state.entry;
        state.entry = Math.min(99999999, base * 10 + digit);
        state.fresh = false;
        render();
    },
    onClear: () => { state.entry = 0; state.fresh = false; render(); },
    onBack: () => { state.entry = Math.floor(state.entry / 10); state.fresh = false; render(); },
});

function renderOpen() {
    const d = state.drawer;
    const moved = d.paidIn - d.paidOut;
    const tiles = [
        [t("Cash sales"), fmt(d.cashSales), interpolate(ngettext("%s payment", "%s payments", d.cashCount), [d.cashCount])],
        [t("Card sales"), fmt(d.cardSales), interpolate(ngettext("%s payment", "%s payments", d.cardCount), [d.cardCount])],
        [t("Paid in and out"), (moved < 0 ? "−" : "") + fmt(Math.abs(moved)), interpolate(t("%s in · %s out"), [fmt(d.paidIn), fmt(d.paidOut)])],
        [t("Orders"), String(d.orders), d.orders ? interpolate(t("Average %s"), [fmt(d.average)]) : t("None yet")],
    ];
    $("#tiles").replaceChildren(...tiles.map(([label, value, note]) => el("div", { className: "tile row-in" }, [
        el("div", { className: "overline", text: label }),
        el("div", { className: "tile-value", text: value }),
        el("div", { className: "sub", text: note }),
    ])));
    $("#open-title").textContent = d.box ? interpolate(t("%s is open"), [d.box]) : t("The drawer is open");
    $("#opened-amount").textContent = fmt(d.opening);
    $("#opened-text").textContent = interpolate(t("Opened at %s by %s. When the shift ends, count what is in the drawer and close it."), [time(d.openedAt), d.openedBy]);
}

function renderDone() {
    const c = state.closed;
    const diff = c.counted - c.expected;
    const kind = diff === 0 ? "balanced" : diff > 0 ? "over" : "short";
    $("#hero").className = "hero" + (kind === "balanced" ? "" : " " + kind);
    $("#hero-icon").replaceChildren(el("span", { icon: kind === "balanced" ? "checkHuge" : kind === "over" ? "up" : "down" }));
    const diffText = diff === 0 ? fmt(0) : (diff > 0 ? "+" : "−") + fmt(Math.abs(diff));
    $("#hero-amount").textContent = diffText;
    $("#hero-words").textContent = { balanced: t("Balanced. The drawer matches."), over: t("Over"), short: t("Short") }[kind];
    $("#hero-note").textContent = {
        balanced: t("Every dollar is accounted for."),
        over: t("There is more cash in the drawer than the register expected. Check for a missed sale or a miscount."),
        short: t("There is less cash in the drawer than the register expected. Recount, and check for unrecorded change or a payout."),
    }[kind];
    $("#closed-over").textContent = interpolate(t("%s · closed at %s"), [c.box || boot.device, time(c.closedAt)]);
    const rows = [
        [t("Opening balance"), fmt(c.opening)],
        [t("Cash sales"), "+" + fmt(c.cashSales)],
    ];
    if (c.paidIn) rows.push([t("Paid in"), "+" + fmt(c.paidIn)]);
    if (c.paidOut) rows.push([t("Paid out"), "−" + fmt(c.paidOut)]);
    rows.push([t("Expected in drawer"), fmt(c.expected), "strong"], [t("You counted"), fmt(c.counted), "strong last"]);
    $("#rows").replaceChildren(
        ...rows.map(([label, value, extra]) => el("div", { className: "result-row row-in " + (extra || "") }, [el("span", { text: label }), el("span", { text: value })])),
        el("div", { className: "result-diff row-in " + (kind === "balanced" ? "" : kind) }, [el("span", { text: t("Difference") }), el("span", { className: "money", text: diffText })]),
    );
    // The coins and notes that were counted, when they were
    $("#count-rows").hidden = !c.countRows.length;
    $("#count-rows").replaceChildren(el("div", { className: "overline", text: t("What was counted") }),
        ...c.countRows.map((row) => el("div", { className: "report-move" }, [el("span", { text: `${row.quantity} × ${row.label}` }), el("span", { text: row.amount })])));
    $("#deposit-link").href = `${$("#deposit-link").href.split("?")[0]}?count=${c.id}`;
}

$("#entry-go").addEventListener("click", async () => {
    if (state.busy) return;
    state.busy = true;
    render();
    const counting = state.phase === "count";
    const counted = state.mode === "count" ? { count: counter.count() } : { [counting ? "counted" : "amount"]: dollars(state.entry) };
    const result = await post(location.pathname, counting ? { action: "close", ...counted } : { action: "open", box: state.box?.id || null, ...counted })
        .catch(() => ({ ok: false, data: { message: t("The register is offline. Check the connection.") } }));
    state.busy = false;
    if (result.data?.boxes) boot.boxes = result.data.boxes;
    if (!result.ok) {
        toast(result.data.message || t("That didn't work. Try again."), { error: true });
        if (!counting && state.box && !boot.boxes.some((box) => box.id === state.box.id && !box.openOn)) state.phase = "pick";  // someone else took it
        render();
        return;
    }
    if (counting) {
        state.closed = result.data.closed;
        boot.last = result.data.last;
        state.drawer = null;
        state.phase = "done";
    } else {
        const left = state.box?.amount ?? null;
        state.drawer = result.data.drawer;
        state.phase = "open";
        if (boot.next) {
            location.href = boot.next;
            return;
        }
        const off = left === null ? 0 : state.drawer.opening - left;
        if (off) toast(interpolate(off > 0 ? t("Opened with %s more than was left in it.") : t("Opened with %s less than was left in it."), [fmt(Math.abs(off))]), { error: true });
        else toast(interpolate(t("Drawer opened with %s"), [fmt(state.drawer.opening)]));
    }
    render();
});

$("#start-close").addEventListener("click", () => { state.phase = "count"; state.entry = 0; state.fresh = false; counter.clear(); render(); });
$("#count-cancel").addEventListener("click", () => { state.phase = state.phase === "count" ? "open" : "pick"; render(); });
$("#finish").addEventListener("click", () => {
    state.closed = null;
    if (boot.boxes.length) state.phase = "pick";
    else startOpening(null);
    render();
});
$("#print").addEventListener("click", () => window.print());

// Paid in / paid out
wireSheets();
$("#open-move").addEventListener("click", () => {
    state.moveIn = true;
    $("#move-amount").value = "";
    $("#move-reason").value = "";
    renderMove();
    $("#move-sheet").showModal();
});
function renderMove() {
    $("#move-dir").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String((b.dataset.dir === "in") === state.moveIn)));
}
$("#move-dir").addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (!button) return;
    state.moveIn = button.dataset.dir === "in";
    renderMove();
});
$("#move-save").addEventListener("click", async () => {
    const cents = toCents($("#move-amount").value);
    if (!cents) { toast(t("Enter an amount."), { error: true }); return; }
    const result = await post(location.pathname, { action: "move", amount: dollars(state.moveIn ? cents : -cents), reason: $("#move-reason").value })
        .catch(() => ({ ok: false, data: {} }));
    if (!result.ok) { toast(result.data.message || t("That didn't work. Try again."), { error: true }); return; }
    state.drawer = result.data.drawer;
    $("#move-sheet").close();
    toast(state.moveIn ? interpolate(t("Put %s in the drawer"), [fmt(cents)]) : interpolate(t("Took %s out of the drawer"), [fmt(cents)]));
    render();
});

ready = true;
render();
