// The register's Talk sheet (the header's Talk button): pick a voice channel and hold the button to talk on it
// (audio/talk.js), or pick a text channel and send it a message (audio/views.py: send_text). Where a message goes
// depends on the text channel (screens whose announcement pop-up ticks it show it; it may be read out on a voice
// channel): the line under the channels says. The channels picked are kept in this register's localStorage.
// The register listens to its voice channel all the time (unless "Play on this register" is off): others' voices and
// order calls play here, and the header's Talk button turns amber with who's talking (red while you are). The
// microphone is only open while the sheet is.

import { $, el, post, toast } from "./staff-ui.js";
import { createTalker } from "../audio/talk.js";

const boot = JSON.parse(document.getElementById("register-boot").textContent);
const channels = boot.voiceChannels || [];
const texts = boot.textChannels || [];
const KEY = "register-talk-channel", TEXT_KEY = "register-text-channel";
const sheet = $("#talk-sheet");
const ptt = $("#talk-ptt");

const stored = (key) => { try { return Number(localStorage.getItem(key)) || null; } catch { return null; } };
const keep = (key, value) => { try { localStorage.setItem(key, String(value || "")); } catch { /* private mode */ } };
let picked = channels.find((c) => c.id === stored(KEY)) || channels[0] || null;
let textPicked = texts.find((c) => c.id === stored(TEXT_KEY)) || texts[0] || null;
const remember = () => keep(KEY, picked?.id);
const SPEAKER_KEY = "register-talk-speaker";
let speakerOn = (() => { try { return localStorage.getItem(SPEAKER_KEY) !== "0"; } catch { return true; } })();
const pill = $("#talk-open");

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
    // the header's Talk button is the indicator: someone talking (or a call playing), or you
    const live = state.mode === "incoming";
    pill.classList.toggle("live", live || (state.clip && speakerOn));
    pill.classList.toggle("talking", state.mode === "talking");
    $("#talk-pill-name").textContent = state.mode === "talking" ? gettext("You’re live")
        : live ? interpolate(gettext("%s is talking"), [state.who])
        : picked?.name || textPicked?.name || gettext("Announce");
    $("#talk-pill-dot").hidden = !live && state.mode !== "talking" && !(state.clip && speakerOn);
    pill.setAttribute("aria-label", $("#talk-pill-name").textContent);
    const speaker = $("#talk-speaker");
    speaker.setAttribute("aria-checked", String(speakerOn));
    speaker.querySelector(".switch").classList.toggle("on", speakerOn);
}

const talker = createTalker({ onChange: render, listen: true });
talker.setVolume(speakerOn ? 100 : 0);
$("#talk-speaker").addEventListener("click", () => {
    speakerOn = !speakerOn;
    keep(SPEAKER_KEY, speakerOn ? "1" : "0");
    talker.setVolume(speakerOn ? 100 : 0);
    render();
});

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

// Where a message to the picked text channel goes
function where(channel) {
    if (!channel) return "";
    const parts = [];
    if (channel.speaksOn) {
        parts.push(channel.sayName ? interpolate(gettext("Read out on %s, with your name"), [channel.speaksOn])
            : interpolate(gettext("Read out on %s"), [channel.speaksOn]));
    }
    if (channel.screens) parts.push(interpolate(ngettext("shown on %s screen", "shown on %s screens", channel.screens), [channel.screens]));
    if (!parts.length) return gettext("Only people reading this channel in the Audio app see it.");
    const line = parts.join(", ");
    return line.charAt(0).toUpperCase() + line.slice(1) + ".";
}

function renderTexts() {
    $("#text-channels").replaceChildren(...texts.map((channel) => {
        const button = el("button", { className: "choice", text: channel.name,
            attrs: { type: "button", role: "radio", "aria-checked": String(channel === textPicked) } });
        button.addEventListener("click", () => {
            textPicked = channel;
            keep(TEXT_KEY, channel.id);
            renderTexts();
            render();
        });
        return button;
    }));
    $("#text-where").textContent = where(textPicked);
}

$("#talk-voice").hidden = !channels.length;
$("#message-form").hidden = !texts.length;
$("#talk-none").hidden = Boolean(channels.length || texts.length);

$("#talk-open").addEventListener("click", () => {
    renderChannels();
    renderTexts();
    if (picked && talker.state.channel !== picked.ws) talker.connect(picked.ws);
    render();
    sheet.showModal();
});
sheet.addEventListener("close", () => {
    talker.release();
    talker.closeMic();  // keeps listening; only the microphone goes
    render();
});
if (picked) talker.connect(picked.ws);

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

$("#message-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!textPicked) return;
    const form = event.currentTarget;
    const button = $("#message-send");
    button.disabled = true;
    const result = await post(textPicked.send, { text: form.elements.text.value }).catch(() => ({ ok: false, data: {} }));
    button.disabled = false;
    if (!result.ok) {
        toast(result.data.message || gettext("The message wasn't sent."), { error: true });
        return;
    }
    form.elements.text.value = "";
    sheet.close();
    toast(interpolate(gettext("Sent to %s"), [textPicked.name]));
});

render();
