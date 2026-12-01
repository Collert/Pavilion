// Sound on the order marking screen (only loaded when its address picks channels: audio/kds.py). The music and voice
// channels play through the Screens player (screens/audio-player.js: the music ducks while the voice speaks), and the
// rail's Talk button (or holding T) talks on the voice channel (audio/talk.js). While this screen talks, its own
// voice channel goes quiet here and the music ducks.

import { selfTalking } from "../screens/audio-player.js";
import { createTalker } from "../audio/talk.js";
import { toast } from "./staff-ui.js";

const voice = JSON.parse(document.getElementById("kds-voice")?.textContent || "null");
const button = document.getElementById("talk-ptt");

if (voice && button) {
    const label = button.querySelector("[data-talk-label]");
    let lastProblem = "";
    const talker = createTalker({
        onChange(state) {
            const talking = state.mode === "talking";
            selfTalking(talking);
            button.classList.toggle("talking", talking);
            button.classList.toggle("busy", state.mode === "incoming");
            button.setAttribute("aria-pressed", String(talking));
            button.disabled = ["off", "denied"].includes(state.mode);
            label.textContent = talking ? gettext("Live") : state.mode === "incoming" ? state.who
                : state.mode === "off" ? gettext("Offline") : gettext("Talk");
            const what = talking ? interpolate(gettext("Talking on %s. Let go to stop."), [voice.name])
                : state.mode === "incoming" ? interpolate(gettext("%s is talking"), [state.who])
                : state.mode === "denied" ? gettext("This account can’t talk on voice channels.")
                : interpolate(gettext("Hold to talk on %s"), [voice.name]);
            button.setAttribute("aria-label", what);
            button.title = what;
            if (state.problem && state.problem !== lastProblem) toast(state.problem, { error: true });
            lastProblem = state.problem;
        },
    });
    talker.connect(voice.ws);

    button.addEventListener("pointerdown", (event) => {
        if (event.button > 0) return;
        button.setPointerCapture?.(event.pointerId);
        talker.press();
    });
    for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) button.addEventListener(name, () => talker.release());
    button.addEventListener("contextmenu", (event) => event.preventDefault());
    // Hold T to talk (the screen is keyboard driven: order-marking.js has the other keys)
    window.addEventListener("keydown", (event) => {
        if ((event.key === "t" || event.key === "T") && !event.repeat && !event.ctrlKey && !event.altKey && !event.metaKey
            && !document.querySelector("dialog[open]")) {
            event.preventDefault();
            talker.press();
        }
    });
    window.addEventListener("keyup", (event) => { if (event.key === "t" || event.key === "T") talker.release(); });
    window.addEventListener("blur", () => talker.release());
}
