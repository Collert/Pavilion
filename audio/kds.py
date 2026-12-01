"""
Audio on the order marking screen (the KDS, pos_server.views.order_marking): one music channel and one voice
channel, picked in its address so a kitchen computer wired to a speaker plays them with no setup on the screen:

    ?audio-music=<channel id>&audio-voice=<channel id>&audio-duck=<0-100>

The voice channel always comes first: while someone talks on it (or an order call plays), the music drops to
`audio-duck` percent of its volume (DUCK without it). The screen plays them with the same player as Screens
(screens/static/screens/audio-player.js) and talks on the voice channel from its rail (audio/static/audio/talk.js).
The admin's Devices page builds these links (admin_portal/devices.py: kds_builder), so nobody types them.
"""
from django.urls import reverse

from .models import AudioChannel

MUSIC, VOICE, DUCK = "audio-music", "audio-voice", "audio-duck"
DEFAULT_DUCK = 20


def _id(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def duck_of(value) -> int:
    """The music's level while the voice speaks, 0-100 (DEFAULT_DUCK when missing or not a number)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_DUCK
    return max(0, min(100, number))


def channel(kind, value):
    """The live channel of that kind with that id, or None."""
    number = _id(value)
    return AudioChannel.objects.filter(pk=number, kind=kind, archived=False).first() if number else None


def lanes(query) -> dict:
    """What the screen plays, from its address: {"lanes": [...] for audio-player.js (voice first), "voice": the voice
    channel's {"id", "name", "ws"} for talking (or None), "music": the music channel's {"id", "name"} (or None)}."""
    voice = channel(AudioChannel.VOICE, query.get(VOICE))
    music = channel(AudioChannel.MUSIC, query.get(MUSIC))
    out = {"lanes": [], "voice": None, "music": None}
    if voice:
        ws = f"/ws/voice/{voice.id}"
        out["voice"] = {"id": voice.id, "name": voice.name, "ws": ws}
        out["lanes"].append({"id": "voice", "kind": AudioChannel.VOICE, "channel": voice.id, "name": voice.name,
                             "keep": 100, "now": "", "ws": ws})
    if music:
        out["music"] = {"id": music.id, "name": music.name}
        out["lanes"].append({"id": "music", "kind": AudioChannel.MUSIC, "channel": music.id, "name": music.name,
                             "keep": duck_of(query.get(DUCK)) if voice else 100,
                             "now": reverse("audio_now", args=[music.id]), "ws": ""})
    return out


def query(music=None, voice=None, duck=DEFAULT_DUCK) -> list[tuple[str, str]]:
    """The address's audio part, for urlencode: nothing for a channel not picked, and the duck only with both."""
    out = []
    if music:
        out.append((MUSIC, str(music)))
    if voice:
        out.append((VOICE, str(voice)))
    if music and voice:
        out.append((DUCK, str(duck_of(duck))))
    return out
