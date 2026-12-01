"""Announcement pop-ups used to show whatever the register sent and read it out on a voice channel from the screen's
Audio tab. Now they show the messages of the text channels they tick: give the store one text channel for them, read
out (without a name, like before) on the voice channel the first such pop-up used, and tick it on every one."""
from django.db import migrations


def forwards(apps, schema_editor):
    AudioChannel = apps.get_model("audio", "AudioChannel")
    Screen = apps.get_model("screens", "Screen")
    screens = [s for s in Screen.objects.all() if any(isinstance(p, dict) and p.get("widget") == "announcement" for p in s.popups or [])]
    if not screens:
        return
    voice = None
    for screen in screens:
        entries = {e.get("id"): e for e in screen.audio or [] if isinstance(e, dict)}
        for p in screen.popups or []:
            if isinstance(p, dict) and p.get("widget") == "announcement":
                entry = entries.get((p.get("params") or {}).get("channel"))
                channel = ((entry or {}).get("params") or {}).get("channel") if (entry or {}).get("widget") == "voice_channel" else None
                if channel and voice is None:
                    voice = AudioChannel.objects.filter(pk=channel, kind="voice").first()
    taken = set(AudioChannel.objects.values_list("name", flat=True))
    name = next(n for n in ("Announcements", "Staff announcements", "Register announcements", "Announcements (text)") if n not in taken)
    text = AudioChannel.objects.create(name=name, kind="text", notes="Messages from the register, shown on screens.",
                                       speak=voice is not None, speak_on=voice, say_name=False)
    for screen in screens:
        popups = []
        for p in screen.popups or []:
            if isinstance(p, dict) and p.get("widget") == "announcement":
                params = {k: v for k, v in (p.get("params") or {}).items() if k != "channel"}
                p = {**p, "params": {**params, "channels": [text.id]}}
            popups.append(p)
        Screen.objects.filter(pk=screen.pk).update(popups=popups)


class Migration(migrations.Migration):
    dependencies = [
        ("audio", "0006_text_channels"),
        ("screens", "0005_audio"),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
