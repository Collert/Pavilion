import datetime
import io
import json
import math
import struct
import tempfile
import wave
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import library, music, voice
from .models import AudioChannel, Playlist, PlaylistTrack, Track
from users.testing import crew


def tone(seconds=2.0, rate=8000):
    """A short WAV file (a sine tone)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 8))) for i in range(int(seconds * rate))))
    return buffer.getvalue()


class LibraryTests(TestCase):
    """audio/library.py: songs are kept exactly as uploaded, with the tags the browser read."""

    def test_add_track_keeps_the_file_as_is_and_the_tags_given(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        song = tone(1.0)
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            playlist = Playlist.objects.create(name="Evenings")
            track = library.add_track(SimpleUploadedFile("Velvet Hour.wav", song, "audio/wav"),
                                      {"title": " Velvet Hour ", "artist": "Juno Hale", "year": "2024-05-01", "duration": "1.0", "bitrate": "128"},
                                      artwork=SimpleUploadedFile("cover.png", b"\x89PNG fake", "image/png"), playlist=playlist)
            with default_storage.open(track.file.name) as f:
                self.assertEqual(f.read(), song)  # not a byte changed
            self.assertEqual((track.title, track.artist, track.year, track.format, track.size, track.original_name),
                             ("Velvet Hour", "Juno Hale", 2024, "WAV", len(song), "Velvet Hour.wav"))  # a date keeps its year
            self.assertTrue(track.artwork.name.endswith(".png"))
            self.assertEqual([t.title for t in playlist.ordered_tracks()], ["Velvet Hour"])
            untitled = library.add_track(SimpleUploadedFile("track_07.wav", song, "audio/wav"), {"year": "2021"})
            self.assertEqual((untitled.title, untitled.year), ("track_07", 2021))  # no title: the file's name
            files = [track.file.name, track.artwork.name]
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(library.delete_tracks([track.id]), 1)
            self.assertFalse(any(default_storage.exists(name) for name in files))
            self.assertFalse(playlist.entries.exists())

    def test_genres_are_split_cleaned_and_spelled_like_the_library(self):
        self.assertEqual(library.genres_of("Jazz; Soul, jazz | R&B"), ["Jazz", "Soul", "R&B"])
        self.assertEqual(library.genres_of(["  Indie   pop ", "", "Pop/Funk"]), ["Indie pop", "Pop/Funk"])
        self.assertEqual(library.genres_of("Rock / Blues"), ["Rock", "Blues"])
        self.assertEqual(library.genres_of(None), [])
        self.assertEqual(len(library.genres_of(",".join(f"g{n}" for n in range(20)))), library.MAX_GENRES)
        Track.objects.create(file="music/a.mp3", title="A", genres=["Lo-fi", "Jazz"])
        Track.objects.create(file="music/b.mp3", title="B", genres=["Jazz"])
        self.assertEqual(library.genres_of("lo-FI, Ambient"), ["Lo-fi", "Ambient"])
        self.assertEqual(library.all_genres(), [("Jazz", 2), ("Lo-fi", 1)])

    def test_playlist_append_and_reorder(self):
        a, b, c = (Track.objects.create(file=f"music/{n}.mp3", title=n) for n in "ABC")
        playlist = library.new_playlist([b.id, a.id])
        self.assertEqual(library.append(playlist, [a.id, c.id]), 1)  # A is already in it
        library.reorder(playlist, [c.id, b.id])
        self.assertEqual([t.title for t in playlist.ordered_tracks()], ["C", "B", "A"])


class MusicQueueTests(TestCase):
    """Music channels are radio stations playing a queue: one timeline per channel, every screen in step."""

    def setUp(self):
        self.a = Track.objects.create(file="music/a.mp3", title="A", duration=100)
        self.b = Track.objects.create(file="music/b.mp3", title="B", duration=50)
        self.c = Track.objects.create(file="music/c.mp3", title="C", duration=30)
        self.channel = AudioChannel.objects.create(name="Lobby music", kind="music")
        self.t0 = timezone.now()
        nudges = mock.patch("audio.music.publish")
        self.nudge = nudges.start()
        self.addCleanup(nudges.stop)

    def at(self, seconds):
        return self.t0 + datetime.timedelta(seconds=seconds)

    def do(self, op, seconds=0, **kw):
        return music.control(self.channel, op, now=self.at(seconds), **kw)

    def state(self, seconds):
        return music.now_playing(self.channel, self.at(seconds))

    def test_an_empty_channel_is_idle(self):
        state = self.state(0)
        self.assertEqual((state["track"], state["paused"]), (None, True))
        self.do("play")
        self.assertIsNone(self.state(5)["track"])

    def test_the_queue_plays_through_and_repeats_or_stops(self):
        self.do("playnow", ids=[self.a.id, self.b.id, self.c.id], source="Evenings")
        self.nudge.assert_called_with("audio")
        state = self.state(0)
        self.assertEqual((state["track"], state["next"], state["channel"].source), (self.a, self.b, "Evenings"))
        self.assertEqual((self.state(120)["track"], round(self.state(120)["offset"])), (self.b, 20))
        state = self.state(100 + 50 + 30 + 5 + 180 * 10)  # repeat all (the default): round and round
        self.assertEqual((state["track"], round(state["offset"])), (self.a, 5))
        self.do("repeat", 2000, value="one")
        self.assertEqual(self.state(2000 + 250)["track"], self.a)  # the song again
        self.do("repeat", 2300, value="off")
        state = self.state(2300 + 1000)  # off: it stops after the last song, back at its start
        self.assertEqual((state["track"], state["paused"], state["offset"], state["next"]), (self.c, True, 0, None))
        self.do("play", 2300 + 1000)
        self.assertFalse(self.state(2300 + 1001)["paused"])

    def test_pause_seek_skip_and_previous(self):
        self.do("playnow", ids=[self.a.id, self.b.id, self.c.id])
        self.do("pause", 10)
        state = self.state(500)
        self.assertEqual((state["track"], state["offset"], state["paused"]), (self.a, 10, True))  # time stands still
        self.do("toggle", 500)
        self.assertEqual(round(self.state(505)["offset"]), 15)  # picks up where it stopped
        self.do("seek", 505, value=80)
        self.assertEqual(round(self.state(506)["offset"]), 81)
        self.do("next", 506)
        self.assertEqual((self.state(507)["track"], round(self.state(507)["offset"])), (self.b, 1))
        self.do("prev", 510)  # 4 s into B: back to its start
        self.assertEqual((self.state(510)["track"], self.state(510)["offset"]), (self.b, 0))
        self.do("prev", 511)  # 1 s in: back to A
        self.assertEqual(self.state(511)["track"], self.a)

    def test_queue_editing(self):
        self.do("playnow", ids=[self.a.id])
        self.do("playlast", ids=[self.c.id])
        self.do("playnext", ids=[self.b.id])
        keys = lambda: [e["k"] for e in AudioChannel.objects.get(pk=self.channel.pk).queue]  # noqa: E731
        titles = lambda: [t.title for _e, t in self.state(1)["entries"]]  # noqa: E731
        self.assertEqual(titles(), ["A", "B", "C"])
        a, b, c = keys()
        self.do("tonext", key=c)
        self.assertEqual(titles(), ["A", "C", "B"])
        self.do("move", key=a, value=2)  # the playing song moves; it keeps playing
        self.assertEqual((titles(), self.state(1)["track"]), (["C", "B", "A"], self.a))
        self.do("remove", key=a)  # not the one playing
        self.assertEqual(len(keys()), 3)
        self.do("remove", key=c)
        self.assertEqual(titles(), ["B", "A"])
        self.do("jump", 2, key=b)
        self.assertEqual(self.state(3)["track"], self.b)
        self.do("clear", 3)
        self.assertEqual(titles(), ["B"])
        self.do("volume", value=140)
        self.assertEqual(AudioChannel.objects.get(pk=self.channel.pk).volume, 100)

    def test_shuffle_mixes_only_whats_up_next(self):
        many = [Track.objects.create(file=f"music/{n}.mp3", title=str(n), duration=60) for n in range(12)]
        self.do("playnow", ids=[t.id for t in many])
        self.assertEqual(self.do("shuffle"), "shuffled")
        entries = self.state(1)["entries"]
        self.assertEqual(entries[0][1], many[0])  # the playing song stays first
        self.assertEqual({t.id for _e, t in entries}, {t.id for t in many})

    def test_deleted_songs_leave_the_queue(self):
        self.do("playnow", ids=[self.a.id, self.b.id, self.c.id])
        self.do("next", 1)  # B is playing
        self.b.delete()
        state = self.state(5)
        self.assertEqual(([t.title for _e, t in state["entries"]], state["track"]), (["A", "C"], self.c))

    def test_endpoints(self):
        staff = crew(User.objects.create_user("staff", password="x", is_staff=True))
        self.do("playnow", ids=[self.a.id, self.b.id])
        response = self.client.get(reverse("audio_now", args=[self.channel.id]))
        data = response.json()
        self.assertEqual((data["track"]["title"], data["next"]["title"], data["paused"], data["volume"]), ("A", "B", False, 70))
        self.assertTrue(data["track"]["url"].endswith("music/a.mp3"))
        self.assertEqual(self.client.post(reverse("audio_control", args=[self.channel.id]), "{}", content_type="application/json").status_code, 401)
        self.client.force_login(staff)
        response = self.client.post(reverse("audio_control", args=[self.channel.id]), json.dumps({"op": "pause"}),
                                    content_type="application/json")
        self.assertTrue(response.json()["paused"])
        voice = AudioChannel.objects.create(name="Calls", kind="voice")
        self.assertEqual(self.client.get(reverse("audio_now", args=[voice.id])).status_code, 404)


class AudioAppTests(TestCase):
    """The Audio app's pages (audio/views.py, pages.py): any staff member plays music and talks."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.staff = crew(User.objects.create_user("dana", password="x", is_staff=True, first_name="Dana", last_name="Wu"))
        self.lobby = AudioChannel.objects.create(name="Lobby music", kind="music", notes="Dining room")
        self.calls = AudioChannel.objects.create(name="Order calls", kind="voice")
        self.songs = [Track.objects.create(file=f"music/{n}.mp3", title=n, artist="Juno Hale", duration=200) for n in ("Velvet Hour", "Ember")]
        self.playlist = library.new_playlist([t.id for t in self.songs])
        self.playlist.name = "Slow evenings"
        self.playlist.save()
        self.url = reverse("audio_music", args=[self.lobby.id])

    def test_staff_only(self):
        self.assertEqual(self.client.get(reverse("audio_index")).status_code, 302)
        customer = User.objects.create_user("customer", password="x")
        self.client.force_login(customer)
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_playing_a_playlist_queueing_and_the_overview(self):
        self.client.force_login(self.staff)
        p = self.client.get(reverse("audio_index")).context["p"]
        self.assertEqual(([s["key"] for s in p["sections"]], p["count"]), (["music", "voice"], "1 music · 1 voice"))
        self.assertEqual(p["sections"][0]["cards"][0]["s"]["pill"], "Idle")
        response = self.client.post(self.url, {"op": f"playnow:p{self.playlist.id}", "back": self.url + "?view=browse"}, follow=True)
        self.assertContains(response, "Playing Slow evenings.")
        m = self.client.get(self.url).context["m"]
        self.assertEqual((m["track"].title, m["from"], m["playing"]), ("Velvet Hour", "Playing from Slow evenings", True))
        self.client.post(self.url, {"op": f"playnext:t{self.songs[1].id}"})
        m = self.client.get(self.url).context["m"]
        self.assertEqual([q["t"].title for q in m["queue"]], ["Velvet Hour", "Ember", "Ember"])
        self.assertEqual([q["tag"] for q in m["queue"]], ["Now playing", "Next", ""])
        self.client.post(self.url, {"op": "volume", "value": "40"})
        self.assertEqual(AudioChannel.objects.get(pk=self.lobby.id).volume, 40)
        sheet = self.client.get(self.url, {"view": "browse", "sheet": f"song:{self.songs[0].id}"}).context
        self.assertEqual(([o[0] for o in sheet["m"]["sheet"]["opts"]], sheet["back"]), (["playnow", "playnext", "playlast"], self.url + "?view=browse"))
        p = self.client.get(reverse("audio_index"), {"type": "music"}).context["p"]
        self.assertEqual((len(p["sections"]), p["sections"][0]["cards"][0]["s"]["pill"]), (1, "Playing"))
        self.assertEqual(self.client.get(reverse("audio_index"), {"q": "zzz"}).context["p"]["sections"], [])
        # a bad "back" never sends anyone off the site
        self.assertEqual(self.client.post(self.url, {"op": "toggle", "back": "https://evil.example/"}).url, self.url)

    def test_voice_page_who_is_talking_and_the_last_hour(self):
        from unittest import mock
        self.client.force_login(self.staff)
        voice.log(self.calls.id, {"kind": "call", "text": "Order for Priya S. is ready.", "url": "/media/calls/a.mp3"})
        voice.log(self.calls.id, {"kind": "voice", "name": "Marco Bellini", "first": "Marco", "initials": "MB", "len": 6})
        v = self.client.get(reverse("audio_voice", args=[self.calls.id])).context["v"]
        self.assertEqual([r["kind"] for r in v["rows"]], ["voice", "call"])
        self.assertEqual(v["last_call"]["url"], "/media/calls/a.mp3")
        from django.core.cache import cache
        cache.set(voice.who_key(self.calls.id), {"name": "Aisha Okafor", "first": "Aisha", "initials": "AO", "since": 0}, 15)
        context = self.client.get(reverse("audio_voice", args=[self.calls.id])).context
        self.assertEqual((context["v"]["rows"][0]["what"], context["v"]["status"]["head"]), ("Talking now…", "Aisha Okafor is talking"))
        self.assertTrue(context["rail"]["groups"][1]["items"][0]["live"])
        with mock.patch.object(voice, "broadcast") as sent:
            self.client.post(reverse("audio_voice", args=[self.calls.id]), {"op": "chime"})
        sent.assert_not_called()  # not over someone talking
        cache.delete(voice.who_key(self.calls.id))
        with mock.patch.object(voice, "broadcast") as sent:
            self.client.post(reverse("audio_voice", args=[self.calls.id]), {"op": "chime"})
        self.assertTrue(sent.call_args[0][1]["chime"])
        self.assertRedirects(self.client.get(reverse("audio_talk", args=[self.calls.id])), reverse("audio_voice", args=[self.calls.id]))

    def test_now_playing_widget_shows_the_channel(self):
        from django.test import RequestFactory
        from screens import providers
        request = RequestFactory().get("/")
        request.screen_audio = [{"id": "lobby", "widget": "music_channel", "params": {"channel": self.lobby.id}}]
        self.assertIsNone(providers.now_playing(request, {"channel": ""})["track"])
        music.control(self.lobby, "playnow", ids=[t.id for t in self.songs])
        data = providers.now_playing(request, {"channel": "lobby"})
        self.assertEqual((data["track"].title, data["next"].title, data["playing"], data["length"]), ("Velvet Hour", "Ember", True, "3:20"))


class VoiceRelayTests(TestCase):
    """audio/voice.py: push-to-talk over a WebSocket, one talker at a time, relayed to everyone else on the channel."""

    def test_talking_listening_busy_and_clips(self):
        import asyncio
        from django.core.cache import cache
        from pavilion import realtime
        from . import voice
        cache.clear()
        broker = realtime.LocalBroker()
        names = iter([None, voice.person(User(first_name="Dana", last_name="Wu")), voice.person(User(username="alex")), None])  # a screen, two staff, a customer

        async def who(scope, channel_id):
            return True, next(names)

        class Socket:
            def __init__(self):
                self.inbox, self.outbox = asyncio.Queue(), asyncio.Queue()

            async def receive(self):
                return await self.inbox.get()

            async def send(self, message):
                await self.outbox.put(message)

            async def next(self, kind="websocket.send"):
                while True:
                    message = await asyncio.wait_for(self.outbox.get(), 2)
                    if message["type"] == kind:
                        return message

            def say(self, **message):
                self.inbox.put_nowait({"type": "websocket.receive", **message})

        async def run():
            sockets = [Socket() for _n in range(4)]
            tasks = []
            for s in sockets:
                s.inbox.put_nowait({"type": "websocket.connect"})
                tasks.append(asyncio.ensure_future(voice.voice_socket({"headers": []}, s.receive, s.send, 7)))
                await s.next("websocket.accept")
            screen, dana, alex, guest = sockets
            await asyncio.sleep(0.05)
            dana.say(text=json.dumps({"type": "start"}))
            self.assertEqual(json.loads((await dana.next())["text"]), {"type": "talking"})
            self.assertEqual(json.loads((await screen.next())["text"]), {"type": "start", "who": "Dana Wu", "first": "Dana"})
            dana.say(bytes=b"opus-packet")
            self.assertEqual((await screen.next())["bytes"], b"opus-packet")
            alex.say(text=json.dumps({"type": "start"}))
            self.assertEqual(json.loads((await alex.next())["text"])["type"], "start")  # hears Dana start...
            alex_msgs = []
            while True:
                message = await alex.next()
                alex_msgs.append(message)
                if "text" in message and json.loads(message["text"])["type"] == "busy":
                    break
            guest.say(text=json.dumps({"type": "start"}))
            while json.loads((await guest.next()).get("text") or "{}").get("type") != "denied":
                pass
            dana.say(text=json.dumps({"type": "stop"}))
            while json.loads((await screen.next()).get("text") or "{}").get("type") != "stop":
                pass
            self.assertTrue(dana.outbox.empty() or all("bytes" not in m for m in list(dana.outbox._queue)))  # no echo
            voice.broadcast(7, {"type": "clip", "url": "/media/calls/a.mp3"})
            while True:
                message = json.loads((await screen.next()).get("text") or "{}")
                if message.get("type") == "clip":
                    self.assertEqual(message["url"], "/media/calls/a.mp3")
                    break
            for s in sockets:
                s.inbox.put_nowait({"type": "websocket.disconnect"})
            await asyncio.gather(*tasks)

        with mock.patch.object(voice, "_who", who), mock.patch.object(voice, "get_broker", return_value=broker):
            asyncio.run(run())
        self.assertEqual(broker._subscribers, set())
        self.assertIsNone(cache.get(voice.floor_key(7)))  # the channel is free again
        self.assertEqual([(e["kind"], e["first"]) for e in voice.recent(7)], [("voice", "Dana")])  # who talked, not what was said

    def test_the_route(self):
        import asyncio
        from pavilion.asgi import application
        sent = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            sent.append(message)

        asyncio.run(application({"type": "websocket", "path": "/ws/nope"}, receive, send))
        self.assertEqual(sent, [{"type": "websocket.close", "code": 4404}])
        with mock.patch("audio.voice.voice_socket") as voice_socket:
            async def fake(*args):
                sent.append(args[3])
            voice_socket.side_effect = fake
            asyncio.run(application({"type": "websocket", "path": "/ws/voice/12"}, receive, send))
        self.assertEqual(sent[-1], 12)



class OrderCallTests(TestCase):
    """audio/calls.py: an order turning ready is spoken on the voice channels screens picked for it."""

    def test_ready_orders_are_called_on_the_picked_channels(self):
        from types import SimpleNamespace
        from pos_server.models import Order
        from pos_server.signals import order_ready
        from screens.models import Screen
        calls = AudioChannel.objects.create(name="Order calls", kind="voice")
        quiet = AudioChannel.objects.create(name="Kitchen", kind="voice")
        Screen.objects.create(name="Board", slug="board-calls", layout={"widget": "clock"},
                              audio=[{"id": "c1", "widget": "voice_channel", "params": {"channel": calls.id}},
                                     {"id": "c2", "widget": "voice_channel", "params": {"channel": quiet.id}}],
                              popups=[{"widget": "order_ready", "params": {"channel": "c1"}},
                                      {"widget": "announcement", "params": {"channel": "c2"}}])
        Screen.objects.create(name="Silent", slug="silent", layout={"widget": "clock"},
                              audio=[{"id": "c1", "widget": "voice_channel", "params": {"channel": quiet.id}}],
                              popups=[{"widget": "order_ready", "params": {"channel": "c1", "speak": False}}])
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media),                 mock.patch("misc_tools.speech.speech_mp3", return_value=b"ID3mp3") as speech,                 mock.patch("audio.voice.broadcast") as broadcast:
            order_ready.send(sender=Order, order=SimpleNamespace(channel="web", name="Priya Singh", id=142))
            speech.assert_called_once_with("Order for Priya S. is ready.", chime=True)
            self.assertEqual([c.args[0] for c in broadcast.call_args_list], [calls.id])  # not the silent screen's
            clip = broadcast.call_args.args[1]
            self.assertEqual(clip["type"], "clip")
            self.assertTrue(default_storage.exists(clip["url"].split("/media/", 1)[1]))
            from .calls import speak
            speak("Closing in ten minutes", "announcement")
            self.assertEqual(broadcast.call_args.args[0], quiet.id)

    def test_nothing_is_made_when_no_screen_wants_it(self):
        from .calls import speak
        with mock.patch("misc_tools.speech.speech_mp3") as speech:
            speak("Hello", "order_ready")
        speech.assert_not_called()


class KitchenAudioTests(TestCase):
    """audio/kds.py: the order marking screen plays one music and one voice channel from its address and talks on the
    voice one; the register's Talk sheet talks and reads typed messages out; the admin's Devices page builds the link."""

    def setUp(self):
        self.music = AudioChannel.objects.create(name="Dining room", kind="music")
        self.voice = AudioChannel.objects.create(name="Kitchen", kind="voice")
        self.gone = AudioChannel.objects.create(name="Old", kind="voice", archived=True)

    def test_lanes_from_the_address(self):
        from . import kds
        out = kds.lanes({"audio-music": str(self.music.id), "audio-voice": str(self.voice.id), "audio-duck": "35"})
        self.assertEqual([lane["kind"] for lane in out["lanes"]], ["voice", "music"])  # the voice always comes first
        self.assertEqual(out["lanes"][1]["keep"], 35)
        self.assertEqual(out["lanes"][1]["now"], reverse("audio_now", args=[self.music.id]))
        self.assertEqual(out["voice"], {"id": self.voice.id, "name": "Kitchen", "ws": f"/ws/voice/{self.voice.id}"})
        self.assertEqual(kds.lanes({"audio-music": str(self.music.id), "audio-voice": "x", "audio-duck": "500"})["lanes"][0]["keep"], 100)
        self.assertEqual(kds.lanes({"audio-voice": str(self.voice.id), "audio-music": str(self.music.id), "audio-duck": "500"})["lanes"][1]["keep"], 100)
        self.assertEqual(kds.lanes({"audio-voice": str(self.voice.id), "audio-music": str(self.music.id)})["lanes"][1]["keep"], kds.DEFAULT_DUCK)
        # archived channels, or the wrong kind, play nothing
        self.assertEqual(kds.lanes({"audio-voice": str(self.gone.id), "audio-music": str(self.voice.id)})["lanes"], [])
        self.assertEqual(kds.query(self.music.id, None, 50), [("audio-music", str(self.music.id))])
        self.assertEqual(kds.query(3, 4, -5), [("audio-music", "3"), ("audio-voice", "4"), ("audio-duck", "0")])

    def test_order_marking_plays_and_talks(self):
        cook = crew(User.objects.create_user("cook", password="x", is_staff=True), "app.marking")
        self.client.force_login(cook)
        plain = self.client.get(reverse("order_marking")).content.decode()
        self.assertNotIn("screen-audio", plain)
        self.assertNotIn("talk-ptt", plain)
        page = self.client.get(reverse("order_marking"), {"audio-music": self.music.id, "audio-voice": self.voice.id,
                                                          "audio-duck": 10}).content.decode()
        self.assertIn('id="screen-audio"', page)
        self.assertIn('id="talk-ptt"', page)
        self.assertIn("pos_server/kds-audio.js", page)
        music_only = self.client.get(reverse("order_marking"), {"audio-music": self.music.id}).content.decode()
        self.assertIn('id="screen-audio"', music_only)
        self.assertNotIn('id="talk-ptt"', music_only)  # nothing to talk on

    def test_who_may_talk(self):
        from django.conf import settings
        from importlib import import_module
        store = import_module(settings.SESSION_ENGINE).SessionStore()

        def who(user):
            store["_auth_user_id"] = str(user.pk)
            store.save()
            scope = {"headers": [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={store.session_key}".encode())]}
            return voice._who.func(scope, self.voice.id)
        cook = crew(User.objects.create_user("cook", password="x", is_staff=True, first_name="Dana"), "app.marking")
        self.assertEqual(who(cook)[1]["first"], "Dana")
        cashier = crew(User.objects.create_user("cashier", password="x", is_staff=True), "app.register")
        self.assertIsNotNone(who(cashier)[1])
        nobody = crew(User.objects.create_user("baker", password="x", is_staff=True), "app.cookery")
        self.assertEqual(who(nobody), (True, None))  # listens, can't talk
        self.assertEqual(voice._who.func({"headers": []}, self.gone.id), (False, None))

    def test_register_talk_sheet(self):
        cashier = crew(User.objects.create_user("cashier", password="x", is_staff=True))
        self.client.force_login(cashier)
        response = self.client.get(reverse("pos"))
        boot = response.context["boot"]
        self.assertEqual(boot["voiceChannels"], [{"id": self.voice.id, "name": "Kitchen", "ws": f"/ws/voice/{self.voice.id}"}])
        notes = AudioChannel.objects.create(name="Kitchen notes", kind="text", speak=True, speak_on=self.voice, say_name=False)
        from screens.models import Screen
        Screen.objects.create(name="Board", slug="board-reg", layout={"widget": "clock"},
                              popups=[{"widget": "announcement", "params": {"channels": [notes.id]}}])
        boot = self.client.get(reverse("pos")).context["boot"]
        self.assertEqual(boot["textChannels"], [{"id": notes.id, "name": "Kitchen notes", "send": reverse("audio_text_send", args=[notes.id]),
                                                 "speaksOn": "Kitchen", "sayName": False, "screens": 1}])
        page = response.content.decode()
        self.assertIn('id="talk-sheet"', page)
        self.assertIn('id="talk-speaker"', page)  # the register plays its voice channel (it can be turned off)
        sheet = page[page.index('id="screens-sheet"'):page.index('id="talk-sheet"')]
        self.assertNotIn("message-form", sheet)  # messages left the Screen & terminal sheet

    def test_devices_page_builds_the_kitchen_link(self):
        from urllib.parse import parse_qs, urlsplit

        from pos_server.models import EligibleDevice, Station
        Station.objects.get_or_create(code="grill", defaults={"name": "Grill"})
        Station.objects.get_or_create(code="bar", defaults={"name": "Bar"})
        device = EligibleDevice.objects.create(name="Kitchen TV")
        owner = User.objects.create_superuser("owner", password="x")
        self.client.force_login(owner)
        response = self.client.get(reverse("admin_devices"), {"sel": device.id, "kf": ["grill"], "km": self.music.id,
                                                              "kv": self.voice.id, "kd": 30, "kr": 12, "kp": "0"})
        url = response.context["x"]["kds"]["url"]
        parts = urlsplit(url)
        self.assertEqual(parts.path, reverse("order_marking"))
        self.assertEqual(parse_qs(parts.query), {"device-token": [str(device.token)], "filter": ["grill"], "auto-ready": ["12"],
                                                 "audio-music": [str(self.music.id)], "audio-voice": [str(self.voice.id)],
                                                 "audio-duck": ["30"]})
        self.assertContains(response, "Kitchen display link")
        codes = list(Station.objects.filter(archived=False).values_list("code", flat=True))
        every = self.client.get(reverse("admin_devices"), {"sel": device.id, "kf": codes}).context["x"]["kds"]["url"]
        self.assertEqual(parse_qs(urlsplit(every).query), {"device-token": [str(device.token)]})  # every station: no filter


def _audio_post(draft):
    """The admin Audio channels form as posted, for a draft."""
    out = {"count": len(draft["rows"]), "sel": draft["sel"], "filter": draft["filter"]}
    for k, r in enumerate(draft["rows"]):
        out.update({f"ch-{k}-{key}": ("1" if r[key] else "") if isinstance(r[key], bool) else r[key]
                    for key in ("id", "name", "kind", "notes", "speak", "speak_on", "say_name", "chime")})
    return out


class TextChannelTests(TestCase):
    """audio/text.py: typed messages on text channels, shown by announcement pop-ups that tick them and read out on
    the channel's voice channel (with the sender's name, or not)."""

    def setUp(self):
        self.intercom = AudioChannel.objects.create(name="Intercom", kind="voice")
        self.notes = AudioChannel.objects.create(name="Kitchen notes", kind="text", speak=True, speak_on=self.intercom, say_name=True)
        self.counter = AudioChannel.objects.create(name="Front counter", kind="text", speak=True, speak_on=self.intercom, say_name=False)
        self.quiet = AudioChannel.objects.create(name="Notes", kind="text")
        self.andrew = crew(User.objects.create_user("andrew", password="x", is_staff=True, first_name="Andrew", last_name="D"), "app.register")

    def test_post_keeps_shows_and_reads_out(self):
        from . import text
        with mock.patch("audio.calls.speak") as speak, mock.patch("screens.popups.record") as record:
            message = text.post(self.notes, "  We're out of   oat milk ", self.andrew)
            self.assertEqual(message.text, "We're out of oat milk")
            self.assertEqual(message.by_name, "Andrew D")
            speak.assert_called_once_with("Andrew says: We're out of oat milk", channels=[self.intercom.id], chime=True)
            record.assert_called_once_with("announcement", {"text": "We're out of oat milk", "by": "Andrew", "channel": self.notes.id})
            speak.reset_mock()
            text.post(self.counter, "Buns are out", self.andrew)
            speak.assert_called_once_with("Buns are out", channels=[self.intercom.id], chime=True)  # no name on this one
            speak.reset_mock()
            AudioChannel.objects.filter(pk=self.counter.pk).update(chime=False)
            self.counter.refresh_from_db()
            text.post(self.counter, "Buns are out", self.andrew)
            speak.assert_called_once_with("Buns are out", channels=[self.intercom.id], chime=False)  # no chime either
            speak.reset_mock()
            text.post(self.quiet, "Just a note", self.andrew)
            speak.assert_not_called()  # not read out
            self.assertIsNone(text.post(self.quiet, "   ", self.andrew))
            self.assertIsNone(text.post(self.intercom, "Hi", self.andrew))  # not a text channel
        self.assertEqual(self.notes.messages.count(), 1)

    def test_send_from_the_register_and_the_audio_app(self):
        url = reverse("audio_text_send", args=[self.counter.id])
        customer = User.objects.create_user("guest", password="x")
        self.client.force_login(customer)
        self.assertEqual(self.client.post(url, json.dumps({"text": "Hi"}), content_type="application/json").status_code, 403)
        self.client.force_login(self.andrew)
        with mock.patch("audio.calls.speak"):
            answer = self.client.post(url, json.dumps({"text": "Buns are out"}), content_type="application/json")
            self.assertEqual(answer.json(), {"ok": True, "spoken": True, "channel": "Front counter"})
            self.assertEqual(self.client.post(url, json.dumps({"text": ""}), content_type="application/json").status_code, 400)
            self.assertEqual(self.client.post(reverse("audio_text_send", args=[self.intercom.id]), json.dumps({"text": "x"}),
                                              content_type="application/json").status_code, 404)
            staff = crew(User.objects.create_user("lead", password="x", is_staff=True, first_name="Dana"), "app.audio")
            self.client.force_login(staff)
            page = reverse("audio_text", args=[self.counter.id])
            self.assertRedirects(self.client.post(page, {"text": "Can someone grab ice?"}), page)
        response = self.client.get(page)
        self.assertContains(response, "Buns are out")
        self.assertContains(response, "Can someone grab ice?")
        self.assertContains(response, "Read out on Intercom")
        self.assertContains(self.client.get(reverse("audio_index"), {"type": "text"}), "Kitchen notes")

    def test_admin_text_channel_settings(self):
        from admin_portal import audio as admin_audio
        from screens.models import Screen
        draft = admin_audio.draft_of()
        row = next(r for r in draft["rows"] if r["id"] == self.quiet.id)
        row.update(speak=True, speak_on="")
        self.assertTrue(admin_audio.problems(draft))  # reads out, but on nothing
        row["speak_on"] = self.intercom.id
        row["say_name"] = False
        self.assertEqual(admin_audio.problems(draft), [])
        admin_audio.save(draft)
        self.quiet.refresh_from_db()
        self.assertEqual((self.quiet.speak, self.quiet.speak_on_id, self.quiet.say_name), (True, self.intercom.id, False))
        # archiving the voice channel stops them reading out; archiving a text channel takes it off pop-ups
        board = Screen.objects.create(name="Board", slug="board-text", layout={"widget": "clock"},
                                      popups=[{"widget": "announcement", "params": {"channels": [self.notes.id, self.counter.id]}}])
        draft = admin_audio.draft_of()
        draft["sel"] = next(i for i, r in enumerate(draft["rows"]) if r["id"] == self.intercom.id)
        admin_audio.apply_op(draft, "archive", {})
        draft["sel"] = next(i for i, r in enumerate(draft["rows"]) if r["id"] == self.notes.id)
        admin_audio.apply_op(draft, "archive", {})
        admin_audio.save(draft)
        self.assertFalse(AudioChannel.objects.filter(speak_on=self.intercom).exists())
        board.refresh_from_db()
        self.assertEqual(board.popups[0]["params"]["channels"], [self.counter.id])
        self.client.force_login(User.objects.create_superuser("owner", password="x"))
        page = self.client.post(reverse("admin_audio"), {**{k: v for k, v in _audio_post(admin_audio.draft_of()).items()},
                                                          "op": f"pick:{next(i for i, r in enumerate(admin_audio.draft_of()['rows']) if r['id'] == self.counter.id)}"})
        self.assertContains(page, "Board")  # where the text channel shows
        self.assertNotContains(page, 'class="au-rank')  # no priority badge for a text channel

    def test_screen_editor_ticks_text_channels(self):
        from django.http import QueryDict

        from admin_portal import screens as editor
        state = {"draft": {"name": "Board", "layout": {"widget": "clock"}, "popups": [{"widget": "announcement", "params": {}}], "audio": []}}
        post = QueryDict(mutable=True)
        post.update({"editing": "pop:0", "p-channels-checks": "1"})
        post.setlist("p-channels", [str(self.notes.id), str(self.counter.id)])
        editor.from_post(state, post, {})
        self.assertEqual(state["draft"]["popups"][0]["params"]["channels"], [self.notes.id, self.counter.id])
        post.setlist("p-channels", [])  # untick everything
        editor.from_post(state, post, {})
        self.assertNotIn("channels", state["draft"]["popups"][0]["params"])  # back to the default: none
        from screens import registry
        field = editor._field("channels", registry.popups()["announcement"].params["channels"], [self.notes.id],
                              editor.source_options(state["draft"]))
        self.assertEqual(field["control"], "checks")
        self.assertIn((self.counter.id, "Front counter"), field["options"])

    def test_old_announcement_pop_ups_move_to_a_text_channel(self):
        from importlib import import_module

        from django.apps import apps

        from screens.models import Screen
        calls = AudioChannel.objects.create(name="Order calls", kind="voice")
        board = Screen.objects.create(name="Board", slug="board-old", layout={"widget": "clock"},
                                      audio=[{"id": "c1", "widget": "voice_channel", "params": {"channel": calls.id}}],
                                      popups=[{"widget": "announcement", "params": {"channel": "c1", "style": "full"}}])
        import_module("audio.migrations.0007_announcements_to_text_channel").forwards(apps, None)
        made = AudioChannel.objects.get(name="Announcements")
        self.assertEqual((made.kind, made.speak, made.speak_on_id, made.say_name), ("text", True, calls.id, False))
        board.refresh_from_db()
        self.assertEqual(board.popups[0]["params"], {"style": "full", "channels": [made.id]})


class TextChannelTargetingTests(TestCase):
    """A text channel's message is read out only on its own voice channel: a screen showing the message speaks it only
    when its Audio tab plays that channel."""

    def test_only_the_named_voice_channel_hears_it(self):
        from . import text
        calls = AudioChannel.objects.create(name="Order calls", kind="voice")
        announcements = AudioChannel.objects.create(name="Announcements", kind="voice")
        staff = AudioChannel.objects.create(name="Staff announcements", kind="text", speak=True, speak_on=announcements, say_name=False)
        quiet = AudioChannel.objects.create(name="Notes", kind="text")
        heard = AudioChannel.objects.create(name="Counter", kind="text", speak=True, speak_on=calls)
        user = crew(User.objects.create_user("andrew", password="x", is_staff=True), "app.register")
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media), \
                mock.patch("misc_tools.speech.speech_mp3", return_value=b"ID3mp3") as speech, \
                mock.patch("audio.voice.broadcast") as broadcast:
            text.post(staff, "Closing in ten minutes", user)
        self.assertEqual([c.args[0] for c in broadcast.call_args_list], [announcements.id])  # never Order calls
        speech.assert_called_once_with("Closing in ten minutes", chime=True)

    def test_admin_chime_toggle(self):
        from admin_portal import audio as admin_audio
        voice = AudioChannel.objects.create(name="Intercom", kind="voice")
        notes = AudioChannel.objects.create(name="Kitchen notes", kind="text", speak=True, speak_on=voice)
        draft = admin_audio.draft_of()
        draft["sel"] = next(i for i, r in enumerate(draft["rows"]) if r["id"] == notes.id)
        self.assertTrue(draft["rows"][draft["sel"]]["chime"])
        admin_audio.apply_op(draft, "tog:chime", {})
        admin_audio.save(draft)
        notes.refresh_from_db()
        self.assertFalse(notes.chime)
