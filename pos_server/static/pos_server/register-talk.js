// The register's Talk sheet (the header's Talk button): pick a voice channel, hold the button to talk on it
// (audio/talk.js), or type a message that's read out on it (screens/views.py: announce) and, ticked, also shown on
// screens with the staff announcement pop-up. The channel picked is kept in this register's localStorage. The
// channel's socket and the microphone are only open while the sheet is.

import { $, el, post, toast } from "./staff-ui.js";
import { createTalker } from "../audio/talk.js";

const boot = JSON.parse(document.getElementById("register-boot").textContent);
const channels = boot.voiceChannels || [];
const KEY = "register-talk-channel";
const sheet = $("#talk-sheet");
const ptt = $("#talk-ptt");
const screensBox = $("#talk-screens");

const stored = () => { try { return Number(localStorage.getItem(KEY)) || null; } catch { return null; } };
let picked = channels.find((c) => c.id === stored()) || channels[0] || null;
const remember = () => { try { localStorage.setItem(KEY, String(picked?.id || "")); } catch { /* private mode */ } };

const TEXT = {
    off: () => [gettext("Not connected"), gettext("Reconnecting…")],
    idle: (s) => [gettext("Channel is clear"), s.problem || gettext("Hold the button to talk.")],
    talking: () => [gettext("You’re live"), interpolate(gettext("Everyone on %s can hear you. Let go to stop."), [picked?.name || ""])],
    incoming: (s) => [interpolate(gettext("%s is talking"), [s.who]), gettext("You can talk once they let go.")],
    denied: () => [gettext("You can’t talk on voice channels"), gettext("A typed message still works.")],
};

function render(state = talker.state) {
    const [head, sub] = TEXT[state.mode](state);
    $("#talk-status").className = `talk-status ${state.mode}`;
    $("#talk-status-head").textContent = head;
    $("#talk-status-sub").textContent = sub;
    ptt.disabled = state.mode !== "idle" && state.mode !== "talking";
    ptt.setAttribute("aria-pressed", String(state.mode === "talking"));
    ptt.classList.toggle("talking", state.mode === "talking");
    $("#talk-ptt-text").textContent = state.mode === "talking" ? gettext("Release to stop") : state.mode === "incoming" ? gettext("Channel busy") : gettext("Hold to talk");
    $("#talk-pill-name").textContent = picked?.name || gettext("Announce");
    $("#talk-pill-dot").hidden = state.mode !== "talking";
}

const talker = createTalker({ onChange: render });

function renderChannels() {
    $("#talk-channels").replaceChildren(...channels.map((channel) => {
        const button = el("button", { className: "choice", text: channel.name,
            attrs: { type: "button", role: "radio", "aria-checked": String(channel === picked) } });
        button.addEventListener("click", () => {
            if (picked === channel) return;
            picked = channel;
            remember();
            renderChannels();
            talker.connect(channel.ws);
        });
        return button;
    }));
}

$("#talk-voice").hidden = !channels.length;
$("#talk-none").hidden = Boolean(channels.length);
if (!channels.length) {  // nothing to read it out on: it goes to the screens
    screensBox.checked = true;
    screensBox.closest("label").hidden = true;
    $("#talk-type-title").textContent = gettext("Show on screens");
}

$("#talk-open").addEventListener("click", () => {
    renderChannels();
    if (picked) talker.connect(picked.ws);
    render();
    sheet.showModal();
});
sheet.addEventListener("close", () => {
    talker.connect(null);
    talker.closeMic();
    render();
});

ptt.addEventListener("pointerdown", (event) => {
    if (event.button > 0) return;
    ptt.setPointerCapture?.(event.pointerId);
    talker.press();
});
for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) ptt.addEventListener(name, () => talker.release());
ptt.addEventListener("contextmenu", (event) => event.preventDefault());
ptt.addEventListener("keydown", (event) => {
    if ((event.key === " " || event.key === "Enter") && !event.repeat) { event.preventDefault(); talker.press(); }
});
ptt.addEventListener("keyup", (event) => { if (event.key === " " || event.key === "Enter") talker.release(); });
window.addEventListener("blur", () => talker.release());

$("#announce-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $("#announce-send");
    button.disabled = true;
    const result = await post(form.dataset.url, { text: form.elements.text.value, channel: picked?.id ?? null,
        screens: screensBox.checked }).catch(() => ({ ok: false, data: {} }));
    button.disabled = false;
    if (!result.ok) {
        toast(result.data.message || gettext("The announcement wasn't sent."), { error: true });
        return;
    }
    form.elements.text.value = "";
    sheet.close();
    toast(picked && result.data.channels?.length
        ? (result.data.screens ? interpolate(gettext("Read out on %s and shown on screens"), [picked.name]) : interpolate(gettext("Read out on %s"), [picked.name]))
        : gettext("Announcement sent to the screens"));
});

render();
