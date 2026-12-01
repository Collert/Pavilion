"""
Audio: the music library and the channels screens play (design: AdminAudio, AdminLibrary).

A **music** channel is a radio station: its queue and timeline (which song, when it started) live here, every screen on
it plays that song from the media storage at the same moment (audio/music.py), and changes nudge screens over SSE
("audio"). Staff control it in the Channels app (audio/views.py).
A **voice** channel is push-to-talk: audio is relayed live over a WebSocket (audio/voice.py), and order calls are
spoken on it.
A **text** channel carries typed messages (audio/text.py: from the register's Talk sheet and the Channels app). Screens'
announcement pop-ups show the messages of the text channels they tick, and a text channel can read each message out
loud on a voice channel (`speak`, `speak_on`), saying who sent it first (`say_name`).
"""
from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class Track(models.Model):
    """A song in the library: a file under music/ in the media storage, kept as it was uploaded, with what its
    tags said (read by the browser before uploading: audio/library.py) and anything the admin changed since."""
    file = models.FileField(upload_to="music/", max_length=300, unique=True)
    title = models.CharField(max_length=200)
    artist = models.CharField(max_length=200, blank=True)
    album = models.CharField(max_length=200, blank=True)
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    genres = models.JSONField(default=list, blank=True, help_text='["Jazz", "Soul"]: from the tags, or typed in (audio.library.genres_of)')
    duration = models.FloatField(default=0, help_text="Seconds")
    artwork = models.ImageField(upload_to="music/artwork/", blank=True, max_length=300)
    format = models.CharField(max_length=10, blank=True, help_text="MP3, M4A, FLAC...")
    bitrate = models.PositiveIntegerField(default=0, help_text="kbps")
    size = models.PositiveBigIntegerField(default=0, help_text="Bytes")
    original_name = models.CharField(max_length=255, blank=True, help_text="The file's name when it was uploaded")
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["title", "id"]

    def __str__(self):
        return f"{self.title} · {self.artist}" if self.artist else self.title

    @property
    def genre_text(self) -> str:
        return ", ".join(self.genres or [])


class Playlist(models.Model):
    name = models.CharField(max_length=120, blank=True, help_text="Blank: Untitled playlist")
    description = models.CharField(max_length=200, blank=True)
    tracks = models.ManyToManyField(Track, through="PlaylistTrack", related_name="playlists", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def ordered_tracks(self):
        return [entry.track for entry in self.entries.select_related("track").order_by("position", "id")]


class PlaylistTrack(models.Model):
    playlist = models.ForeignKey(Playlist, on_delete=models.CASCADE, related_name="entries")
    track = models.ForeignKey(Track, on_delete=models.CASCADE, related_name="+")
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]


class AudioChannel(models.Model):
    """A music, voice or text channel. Screens play music and voice ones (each screen's Audio tab picks them) and show
    text ones in their announcement pop-ups."""
    MUSIC, VOICE, TEXT = "music", "voice", "text"
    KINDS = [(MUSIC, _("Music")), (VOICE, _("Voice")), (TEXT, _("Text"))]

    name = models.CharField(max_length=60, unique=True)
    kind = models.CharField(max_length=5, choices=KINDS, default=MUSIC)
    notes = models.CharField(max_length=200, blank=True)
    archived = models.BooleanField(default=False)
    # music: the queue and the timeline (audio/music.py)
    REPEAT_OFF, REPEAT_ALL, REPEAT_ONE = "off", "all", "one"
    REPEATS = [(REPEAT_OFF, _("Off")), (REPEAT_ALL, _("Repeat the queue")), (REPEAT_ONE, _("Repeat the song"))]
    queue = models.JSONField(default=list, blank=True, help_text='What plays, in order: [{"k": key, "t": track id}]')
    cur = models.PositiveIntegerField(default=0, help_text="Which entry of the queue is playing")
    source = models.CharField(max_length=120, blank=True, help_text="What the queue was started from (a playlist's name)")
    repeat = models.CharField(max_length=3, choices=REPEATS, default=REPEAT_ALL)
    shuffle = models.BooleanField(default=False)
    volume = models.PositiveSmallIntegerField(default=70, help_text="0-100, on every screen that plays it")
    started_at = models.DateTimeField(null=True, blank=True, help_text="When the current song started (moved back by any pause)")
    paused_at = models.DateTimeField(null=True, blank=True, help_text="Set while paused (or stopped at the end of the queue)")
    # text: reading messages out loud (audio/text.py)
    speak = models.BooleanField(default=False, help_text="Text: read each message out loud on speak_on")
    speak_on = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                 limit_choices_to={"kind": "voice"}, help_text="Text: the voice channel messages are read out on")
    say_name = models.BooleanField(default=True, help_text="Text: say who sent it first (“Andrew says: …”)")
    chime = models.BooleanField(default=True, help_text="Text: play a chime before reading it out")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ChannelMessage(models.Model):
    """A message typed into a text channel. Kept for a week (audio/text.py: KEEP)."""
    channel = models.ForeignKey(AudioChannel, on_delete=models.CASCADE, related_name="messages")
    text = models.CharField(max_length=500)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    by_name = models.CharField(max_length=150, blank=True, help_text="Who sent it, kept if their account goes")
    at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-at", "-id"]

    def __str__(self):
        return f"{self.by_name}: {self.text}"
