"""
Text channels (AudioChannel.TEXT): typed messages, from the register's Talk sheet and the Channels app.

post() keeps the message (ChannelMessage, a week), shows it on screens whose announcement pop-up ticks this channel
(screens/popups.py: record "announcement" with the channel), and, when the channel reads messages out loud, speaks it
on its voice channel (audio/calls.py: speak), after a chime when `chime` is on, starting with "<first name> says:"
when `say_name` is on. Only that voice channel hears it: a screen whose announcement pop-up shows this channel speaks
the message only if its Audio tab plays that voice channel; otherwise it just shows the text. Speech is in
English (misc_tools/speech.py), so that phrase isn't translated.

Who may post: the same staff who may talk (voice.TALKERS).
"""
import datetime

from django.utils import timezone

from .models import AudioChannel, ChannelMessage

KEEP = datetime.timedelta(days=7)
MAX = 500


def can_post(user) -> bool:
    from users.access import can

    from .voice import TALKERS
    return bool(user and user.is_authenticated and user.is_staff and any(can(user, code) for code in TALKERS))


def spoken(channel, text, first) -> str:
    """What's read out for a message."""
    return f"{first} says: {text}" if channel.say_name and first else text


def post(channel: AudioChannel, text: str, user) -> ChannelMessage | None:
    """Send `text` to a text channel as `user`. None when there's nothing to send."""
    from pavilion.realtime import publish
    from screens.popups import record

    from . import calls
    from .voice import person
    text = " ".join(str(text or "").split())[:MAX]
    if not text or channel.kind != AudioChannel.TEXT or channel.archived:
        return None
    who = person(user)
    message = ChannelMessage.objects.create(channel=channel, text=text, by=user, by_name=who["name"][:150])
    ChannelMessage.objects.filter(at__lt=timezone.now() - KEEP).delete()
    record("announcement", {"text": text, "by": who["first"], "channel": channel.id})
    voice_id = channel.speak_on_id if channel.speak else None
    if voice_id:
        calls.speak(spoken(channel, text, who["first"]), channels=[voice_id], chime=channel.chime)
    publish("audio")
    return message


def recent(channel, limit=100) -> list:
    """The channel's messages, oldest first (the newest `limit`)."""
    return list(reversed(ChannelMessage.objects.filter(channel=channel).select_related("by")[:limit]))
