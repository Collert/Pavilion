// Push-to-talk on a voice channel (audio/voice.py), for screens that talk but aren't the Audio app: the register's
// Talk sheet and the order marking screen's rail. (The Audio app's own talk screen, voice.js, also plays the channel.)
//
//   const talker = createTalker({ onChange(state) {...} });
//   talker.connect("/ws/voice/3");   // which channel; null hangs up
//   talker.press(); talker.release(); // hold to talk
//   talker.closeMic();               // let the microphone go (the register does when its sheet closes)
//
// state.mode is one of: off (not connected yet), idle (clear: hold to talk), talking (you're live), incoming
// (someone else is talking: state.who), denied (this account can't talk). state.problem says why the microphone
// can't open, if it can't. The microphone opens on the first press (the browser asks once), so the first press may
// take a moment before it goes live. While held, it's encoded to Opus (20 ms packets, 48 kHz mono, WebCodecs) and
// sent straight away; the server lets one person talk at a time. It only works on https:// pages (or localhost).

export function createTalker({ onChange = () => {} } = {}) {
    const state = { mode: "off", who: "", problem: "", channel: null };
    let socket = null, retry = null, release = null;
    let encoder = null, wantTalk = false;
    let stream = null, micCtx = null, opening = null, micReady = false;

    const set = (mode, extra = {}) => {
        Object.assign(state, { mode, ...extra });
        onChange({ ...state });
    };

    // ---------- the channel ----------

    function connect(ws) {
        clearTimeout(retry);
        if (socket) {
            const old = socket;
            socket = null;
            old.close();
        }
        stop(false);
        state.channel = ws || null;
        if (!ws) {
            set("off");
            return;
        }
        set("off", { who: "" });
        const here = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${ws}`);
        socket = here;
        here.binaryType = "arraybuffer";  // others' voices arrive too: this end doesn't play them
        here.addEventListener("open", () => socket === here && set("idle", { who: "" }));
        here.addEventListener("message", (event) => {
            if (socket !== here || typeof event.data !== "string") return;
            let message;
            try { message = JSON.parse(event.data); } catch { return; }
            if (message.type === "start") {
                clearTimeout(release);
                set("incoming", { who: message.first || message.who || gettext("Someone") });
            } else if (message.type === "stop") {
                release = setTimeout(() => state.mode === "incoming" && set("idle", { who: "" }), 700);
            } else if (message.type === "talking") {
                if (wantTalk) set("talking");
                else here.send(JSON.stringify({ type: "stop" }));  // let go before the channel was ours
            } else if (message.type === "busy") {
                stop(false);
                if (state.mode !== "incoming") set("incoming", { who: state.who || gettext("Someone") });
            } else if (message.type === "denied") {
                stop(false);
                set("denied");
            }
        });
        here.addEventListener("close", () => {
            if (socket !== here) return;  // hung up on purpose
            stop(false);
            socket = null;
            set("off");
            retry = setTimeout(() => state.channel === ws && connect(ws), 2000);
        });
    }

    // ---------- the microphone ----------

    function openMic() {
        if (micReady) return Promise.resolve(true);
        opening ??= (async () => {
            if (!("AudioEncoder" in window) || !("MediaStreamTrackProcessor" in window)) {
                state.problem = gettext("This browser can’t send voice. Use Chrome.");
                return false;
            }
            try {
                stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
            } catch {
                state.problem = gettext("The microphone isn’t allowed (it needs https).");
                return false;
            }
            state.problem = "";
            micCtx = new AudioContext({ sampleRate: 48000 });
            micCtx.resume().catch(() => {});
            const dest = micCtx.createMediaStreamDestination();
            dest.channelCount = 1;
            micCtx.createMediaStreamSource(stream).connect(dest);
            const reader = new MediaStreamTrackProcessor({ track: dest.stream.getAudioTracks()[0] }).readable.getReader();
            micReady = true;
            (async () => {
                for (;;) {
                    const { value, done } = await reader.read().catch(() => ({ done: true }));
                    if (done) break;
                    if (state.mode === "talking" && encoder?.state === "configured") encoder.encode(value);
                    value.close();
                }
            })();
            return true;
        })().finally(() => { opening = null; onChange({ ...state }); });
        return opening;
    }

    function closeMic() {
        stop();
        stream?.getTracks().forEach((track) => track.stop());
        micCtx?.close().catch(() => {});
        stream = micCtx = null;
        micReady = false;
    }

    // ---------- talking ----------

    async function press() {
        if (wantTalk || state.mode !== "idle") return;
        wantTalk = true;
        if (!(await openMic())) {
            wantTalk = false;
            return;
        }
        if (!wantTalk || state.mode !== "idle" || socket?.readyState !== WebSocket.OPEN) {
            wantTalk = false;
            return;
        }
        const here = socket;
        encoder = new AudioEncoder({
            output: (chunk) => {
                const data = new Uint8Array(chunk.byteLength);
                chunk.copyTo(data);
                if (here.readyState === WebSocket.OPEN) here.send(data);
            },
            error: () => stop(),
        });
        encoder.configure({ codec: "opus", sampleRate: 48000, numberOfChannels: 1, bitrate: 32000, opus: { frameDuration: 20000 } });
        here.send(JSON.stringify({ type: "start" }));  // "talking" comes back when we have the channel, "busy" if not
    }

    async function stop(say = true) {
        if (!wantTalk) return;
        wantTalk = false;
        const done = encoder;
        encoder = null;
        try { await done?.flush(); } catch { /* closed */ }
        try { done?.close(); } catch { /* closed */ }
        if (say && socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "stop" }));
        if (state.mode === "talking") set("idle");
    }

    return { state, connect, press, release: () => stop(), closeMic, get micReady() { return micReady; } };
}
