"""Post Office connecting to Pavilion (Post Office's INTEGRATION.md §0): the consent page, the code traded for the key,
and the connection on the Email page."""
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from payments import secrets
from users.models import GroupInfo

from . import connections
from .models import ConnectCode, PostOfficeConnection

CALLBACK = "https://post.maplegrove.example/settings/buildings/callback/"
API = "https://post.maplegrove.example/api/v1/"


def member(username, perms):
    user = User.objects.create_user(username, password="x", is_staff=True)
    group = Group.objects.create(name=f"{username}'s group")
    GroupInfo.objects.create(group=group, perms=perms)
    user.groups.add(group)
    return user


class ConnectTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        self.query = {"callback": CALLBACK, "state": "st-1", "name": "Maple Grove Community Centre",
                      "post_office": "https://post.maplegrove.example"}

    def approve(self):
        self.client.force_login(self.owner)
        response = self.client.post("/post-office/authorize", {**self.query, "op": "approve"})
        return parse_qs(urlsplit(response["Location"]).query)

    def trade(self, code, api_url=API, key="po_bld_secret"):
        return self.client.post("/post-office/v1/token", json.dumps({
            "code": code, "api_key": key, "api_url": api_url, "name": "Maple Grove Community Centre",
            "post_office": "https://post.maplegrove.example"}), content_type="application/json")

    def test_discovery_says_where_to_approve(self):
        data = self.client.get("/.well-known/post-office").json()
        self.assertEqual((data["kind"], data["authorize_url"], data["token_url"]),
                         ("pavilion", "/post-office/authorize", "/post-office/v1/token"))

    def test_signed_out_people_sign_in_and_come_back(self):
        response = self.client.get("/post-office/authorize", self.query)
        target = urlsplit(response["Location"])
        self.assertEqual(target.path, reverse("login_view"))
        self.assertTrue(parse_qs(target.query)["next"][0].startswith("/post-office/authorize?"))

    def test_the_consent_page_names_who_is_asking(self):
        self.client.force_login(self.owner)
        response = self.client.get("/post-office/authorize", self.query)
        self.assertContains(response, "post.maplegrove.example")
        self.assertContains(response, "Maple Grove Community Centre")
        self.assertContains(response, 'value="approve"')

    def test_approve_then_the_key_is_kept_encrypted(self):
        answer = self.approve()
        self.assertEqual(answer["state"], ["st-1"])
        self.assertEqual(PostOfficeConnection.objects.count(), 0)
        response = self.trade(answer["code"][0])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["kind"], "pavilion")
        connection = PostOfficeConnection.objects.get()
        self.assertNotIn("po_bld_secret", connection.api_key)
        self.assertEqual(secrets.decrypt(connection.api_key), "po_bld_secret")
        self.assertEqual(connections.current(), (API, "po_bld_secret"))
        self.assertEqual((connection.name, connection.connected_by), ("Maple Grove Community Centre", self.owner))
        self.assertContains(self.client.get(reverse("admin_email")), "post.maplegrove.example")

    def test_a_code_works_once_in_time_and_only_for_the_approved_host(self):
        code = self.approve()["code"][0]
        self.assertEqual(self.trade(code, api_url="https://elsewhere.example/api/v1/").json()["error"]["code"], "invalid_code")
        self.assertEqual(self.trade(code).status_code, 200)
        self.assertEqual(self.trade(code).json()["error"]["code"], "invalid_code")
        late = self.approve()["code"][0]
        ConnectCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.trade(late).status_code, 400)
        self.assertEqual(self.trade("made-up").status_code, 400)
        self.assertEqual(self.client.post("/post-office/v1/token", "[]", content_type="application/json").status_code, 400)

    def test_a_new_connection_replaces_the_old_one(self):
        self.trade(self.approve()["code"][0], key="po_bld_first")
        self.trade(self.approve()["code"][0], key="po_bld_second")
        self.assertEqual(PostOfficeConnection.objects.count(), 1)
        self.assertEqual(connections.current()[1], "po_bld_second")

    def test_cancel_goes_back_with_access_denied(self):
        self.client.force_login(self.owner)
        response = self.client.post("/post-office/authorize", {**self.query, "op": "cancel"})
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query), {"error": ["access_denied"], "state": ["st-1"]})
        self.assertFalse(ConnectCode.objects.exists())

    def test_a_bad_callback_shows_an_error_and_never_redirects(self):
        self.client.force_login(self.owner)
        for callback in ("", "javascript:alert(1)", "/relative", "ftp://post.example/cb"):
            self.assertEqual(self.client.get("/post-office/authorize", {**self.query, "callback": callback}).status_code, 400)
            self.assertEqual(self.client.post("/post-office/authorize", {**self.query, "callback": callback, "op": "approve"}).status_code, 400)
        self.assertFalse(ConnectCode.objects.exists())

    def test_only_people_who_can_edit_the_email_page_approve(self):
        viewer = member("viewer", ["app.admin", "admin.email.view"])
        self.client.force_login(viewer)
        self.assertEqual(self.client.get("/post-office/authorize", self.query).status_code, 403)
        self.assertEqual(self.client.post("/post-office/authorize", {**self.query, "op": "approve"}).status_code, 403)
        self.assertFalse(ConnectCode.objects.exists())
        editor = member("editor", ["app.admin", "admin.email.view", "admin.email.edit"])
        self.client.force_login(editor)
        self.assertEqual(self.client.get("/post-office/authorize", self.query).status_code, 200)

    def test_disconnecting_on_the_email_page(self):
        self.trade(self.approve()["code"][0])
        self.client.post(reverse("admin_email"), {"op": "post_office_disconnect"})
        self.assertFalse(PostOfficeConnection.objects.exists())
        self.assertIsNone(connections.current())

    @override_settings(SETUP_REDIRECT=True)
    def test_the_token_answers_json_before_first_time_setup(self):
        User.objects.all().delete()
        self.assertEqual(self.client.get("/.well-known/post-office").status_code, 200)
        self.assertEqual(self.client.post("/post-office/v1/token", "{}", content_type="application/json").status_code, 400)


class FakePostOffice:
    """Stands in for requests.request: records calls and answers like Post Office (an error for the first `fail`
    POSTs). `lists` is what GET /lists answers, `members` what GET .../members/<id> answers by list."""

    def __init__(self, fail=None, lists=None, members=None, link="https://post.maplegrove.example/p/tok", news=None, push=None):
        self.calls, self.fail = [], list(fail or [])
        self.lists, self.members, self.link, self.news = lists or [], members or {}, link, news or {}
        self.push = push or {}  # {audience: "on"/"off"}: where a push member's box stands

    def __call__(self, method, url, json=None, timeout=None, headers=None):
        from unittest import mock
        self.calls.append({"method": method, "url": url, "body": json, "headers": headers})
        path = url[len(API):]
        if self.fail and method == "POST":
            status, code = self.fail.pop(0)
            return mock.Mock(status_code=status, json=lambda: {"error": {"code": code, "message": "No such thing"}})
        if method == "GET" and path == "lists":
            answer = {"lists": self.lists}
        elif method == "GET" and "/members/" in path:
            answer = {"channels": self.members.get(path.split("/")[1], {}), "news": self.news.get(path.split("/")[1], {})}
        elif method == "GET" and path.endswith("preferences-link"):
            answer = {"url": self.link}
        elif method == "POST" and path == "campaigns":
            answer = {"id": "cmp_1", "state": "scheduled", "problems": []}
        elif method == "PUT" and path.startswith("push-apps/") and "/members/" not in path:
            audience = path.split("/")[1]
            answer = {"audience": audience, "label": json["label"], "secret": ("s" if audience == "news" else "u") * 43,
                      "list": json.get("list")}
        elif method == "PUT" and path.startswith("push-apps/"):
            answer = {"push": self.push.get(path.split("/")[1], "on")}
        elif method == "PUT":
            answer = {"created": 26, "updated": 0, "kept": 0}
        elif method == "DELETE":
            return mock.Mock(status_code=204, json=mock.Mock(side_effect=ValueError))
        else:
            answer = {"id": "msg_1", "channels": ["email"]}
        return mock.Mock(status_code=200, json=lambda: answer)

    def paths(self, method=None):
        return [(c["method"], c["url"][len(API):]) for c in self.calls if method in (None, c["method"])]

    def calls_to(self, slug):
        return [(c["method"], c["url"][len(API):]) for c in self.calls if f"lists/{slug}/" in c["url"]]


@override_settings(LANGUAGES=[("en", "English"), ("uk", "Українська")])
class SendingTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        code = connections.new_code(self.owner, "Maple Grove", CALLBACK)
        connections.redeem(code, "po_bld_secret", API)

    def send(self, fake, kind="order_ready", to="olena@example.org"):
        from unittest import mock

        from misc_tools import email
        with mock.patch("post_office.emails.requests.request", fake):
            return email.send(kind, to, {"name": "Olena", "number": "0142", "address": "12 Alder Street"}, language="en")

    def test_every_email_renders_as_post_office_content(self):
        from post_office.emails import definitions
        defs = definitions()
        self.assertTrue(defs)
        events = [d for d in defs if d.get("kind") == "campaign"]
        self.assertEqual([d["key"] for d in events], ["pavilion.event_open", "pavilion.event_closed"])
        for d in events:  # blocks, so they open in Post Office's visual editor
            self.assertEqual(set(d["content"]), {"en", "uk"})
            blocks = d["content"]["uk"]["email"]["blocks"]
            self.assertEqual([b["type"] for b in blocks[:3]], ["banner", "heading", "date"])  # the old email's look
            self.assertEqual(blocks[1], {"type": "heading", "text": "{title}", "font": "serif"})
            self.assertTrue(all(b.get("color", "#000000").startswith("#") for b in blocks))
            self.assertTrue(all(b["type"] != "html" for b in blocks))
            self.assertIn("{title}", d["content"]["en"]["email"]["subject"])
            for lang in ("en", "uk"):  # a short form for News and offers on phones
                note = d["content"][lang]["notification"]
                self.assertIn("{title}", note["text"])
                self.assertEqual(note["button_url"], "{link}")
        for d in (d for d in defs if d.get("kind") != "campaign"):
            self.assertTrue(d["key"].startswith("pavilion."))
            self.assertEqual(set(d["content"]), {"en", "uk"})
            for content in d["content"].values():
                html = content["email"]["html"]
                self.assertNotIn("{{ .", html, d["key"])
                self.assertNotIn('class="pv-', html, d["key"])
                self.assertNotIn("<html", html, d["key"])
                self.assertEqual(html.count("{% for"), html.count("{% endfor %}"), d["key"])
                self.assertEqual(html.count("{% if"), html.count("{% endif %}"), d["key"])
        receipt = next(d for d in defs if d["key"] == "pavilion.receipt")
        self.assertIn("{% for item in items %}", receipt["content"]["en"]["email"]["html"])
        self.assertIn("{{ item.name }}", receipt["content"]["en"]["email"]["html"])
        self.assertIn("{number}", receipt["content"]["en"]["email"]["subject"])
        self.assertEqual(set(receipt["variables"]["items"]["list"]), {"qty", "name", "total"})

    def test_post_office_sends_when_connected(self):
        fake = FakePostOffice()
        self.assertTrue(self.send(fake))
        self.assertEqual(fake.paths(), [("PUT", "templates"), ("PUT", "lists/pavilion-customers"),
                                         ("PUT", "lists/pavilion-staff"), ("PUT", "push-apps/updates"),
                                         ("POST", "messages")])  # no marketing list: only the updates channel
        post = fake.calls[-1]
        self.assertEqual(post["headers"]["Authorization"], "Bearer po_bld_secret")
        body = post["body"]
        self.assertEqual((body["template"], body["list"]), ("pavilion.order_ready", "pavilion-customers"))
        self.assertEqual(body["to"], {"email": "olena@example.org", "language": "en"})
        self.assertEqual(body["data"]["number"], "0142")
        self.assertTrue(body["idempotency_key"])
        self.send(fake)
        self.assertEqual(len(fake.calls), 6)  # templates, lists and channels sent once while unchanged

    def test_team_emails_go_to_the_staff_list_and_account_emails_are_essential(self):
        from post_office.emails import definitions, list_for
        self.assertEqual(list_for("schedule_changed"), "pavilion-staff")
        self.assertEqual(list_for("staff_invite"), "pavilion-staff")
        self.assertEqual(list_for("receipt"), "pavilion-customers")
        essential = {d["key"] for d in definitions() if d.get("essential")}
        self.assertEqual(essential, {"pavilion.verify_email", "pavilion.email_change_confirm", "pavilion.email_change_notice",
                                     "pavilion.password_reset", "pavilion.staff_invite", "pavilion.test"})

    def test_a_missing_list_is_made_again_and_retried(self):
        fake = FakePostOffice(fail=[(404, "unknown_list")])
        self.assertTrue(self.send(fake))
        self.assertEqual([p for p in fake.paths() if p[1] not in ("templates", "push-apps/updates")],
                         [("PUT", "lists/pavilion-customers"), ("PUT", "lists/pavilion-staff"), ("POST", "messages"),
                          ("PUT", "lists/pavilion-customers"), ("PUT", "lists/pavilion-staff"), ("POST", "messages")])

    def test_a_known_person_is_sent_with_their_id(self):
        User.objects.create_user("olena", "olena@example.org", "x", first_name="Olena")
        fake = FakePostOffice()
        self.send(fake)
        to = fake.calls[-1]["body"]["to"]
        self.assertEqual((to["external_id"], to["first_name"]), (f"user_{User.objects.get(username='olena').pk}", "Olena"))

    def test_an_unknown_template_is_registered_again_and_retried(self):
        fake = FakePostOffice(fail=[(404, "unknown_template")])
        self.assertTrue(self.send(fake))
        self.assertEqual([p for p in fake.paths() if not p[1].startswith(("lists/", "push-apps/"))],
                         [("PUT", "templates"), ("POST", "messages"), ("PUT", "templates"), ("POST", "messages")])

    def test_other_refusals_reach_the_caller(self):
        from misc_tools.email import EmailError
        with self.assertRaises(EmailError):
            self.send(FakePostOffice(fail=[(422, "invalid")]))

    def test_an_email_still_goes_out_when_the_push_channels_cant_be_set_up(self):
        from unittest import mock

        class NoPush(FakePostOffice):
            def __call__(self, method, url, json=None, timeout=None, headers=None):
                if "push-apps/" in url:
                    self.calls.append({"method": method, "url": url, "body": json, "headers": headers})
                    return mock.Mock(status_code=500, json=lambda: {"error": {"code": "server_error", "message": "Push is down"}})
                return super().__call__(method, url, json, timeout, headers)

        fake = NoPush()
        with self.assertLogs("post_office.people", "WARNING"):
            self.assertTrue(self.send(fake, kind="password_reset"))
        self.assertEqual(fake.paths("POST"), [("POST", "messages")])
        self.assertTrue(self.send(fake, kind="gift_card"))  # and the channels aren't tried again with every email
        self.assertEqual(len([p for p in fake.paths("PUT") if p[1].startswith("push-apps/")]), 1)

    def test_the_admin_says_what_post_office_said_not_listmonk(self):
        from unittest import mock
        self.client.force_login(self.owner)
        jo = User.objects.create_user("jo", "jo@example.org", "x", first_name="Jo")
        session = self.client.session
        session["admin_customers"] = {}
        session.save()
        self.client.get(reverse("admin_customers"), {"sel": jo.pk})
        with mock.patch("post_office.emails.requests.request", FakePostOffice(fail=[(422, "invalid")])):
            page = self.client.post(reverse("admin_customers"), {"op": "reset", "sel": jo.pk}, follow=True)
        said = [str(m) for m in page.context["messages"]]
        self.assertEqual(said, ["Post Office couldn’t send the email: No such thing"])
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake):
            page = self.client.post(reverse("admin_customers"), {"op": "reset", "sel": jo.pk}, follow=True)
        self.assertEqual([str(m) for m in page.context["messages"]], ["Password reset link sent to jo@example.org."])
        sent = [c["body"] for c in fake.calls if c["url"].endswith("/messages")][0]
        self.assertEqual((sent["template"], sent["to"]["email"]), ("pavilion.password_reset", "jo@example.org"))

    def test_which_service_sends(self):
        from admin_portal.models import StoreSettings
        from misc_tools import email
        from unittest import mock
        store = StoreSettings.load()
        self.assertEqual(email.service(store), "post_office")
        with mock.patch("misc_tools.listmonk.is_configured", return_value=True):
            self.assertEqual(email.service(store), "post_office")
            store.email_service = "listmonk"
            self.assertEqual(email.service(store), "listmonk")
            connections.disconnect()
            store.email_service = "post_office"
            self.assertEqual(email.service(store), "listmonk")  # the one picked isn't connected: the other one
        self.assertIsNone(email.service(store))

    def test_a_turned_off_email_isnt_sent(self):
        from misc_tools.models import EmailSwitch
        EmailSwitch.objects.create(kind="order_ready", enabled=False)
        fake = FakePostOffice()
        self.assertFalse(self.send(fake))
        self.assertEqual(fake.calls, [])


class EmailPageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        self.client.force_login(self.owner)

    def test_post_office_comes_before_listmonk(self):
        page = self.client.get(reverse("admin_email")).content.decode()
        self.assertLess(page.index("Connect to Post Office"), page.index('aria-label="listmonk"'))

    def test_connect_sends_the_browser_to_post_office(self):
        response = self.client.post(reverse("admin_email"), {"op": "post_office_connect", "po_address": "post.maplegrove.example"})
        target = urlsplit(response["Location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", "https://post.maplegrove.example/settings/buildings/connect/")
        query = parse_qs(target.query)
        self.assertEqual(query["address"], ["http://testserver"])
        self.assertEqual(query["return_to"], ["http://testserver" + reverse("admin_email")])
        bad = self.client.post(reverse("admin_email"), {"op": "post_office_connect", "po_address": ""})
        self.assertEqual(bad["Location"], reverse("admin_email"))

    def test_coming_back_connected_says_so(self):
        code = connections.new_code(self.owner, "Maple Grove", CALLBACK)
        connections.redeem(code, "po_bld_secret", API)
        page = self.client.get(reverse("admin_email"), {"post_office": "connected"}, follow=True)
        self.assertContains(page, "Post Office is connected")
        self.assertContains(page, "Sending through Post Office")

    def test_picking_the_service(self):
        from admin_portal.models import StoreSettings
        self.client.post(reverse("admin_email"), {"op": "service:listmonk"})
        self.assertEqual(StoreSettings.load().email_service, "listmonk")
        self.client.post(reverse("admin_email"), {"op": "service:post_office"})
        self.assertEqual(StoreSettings.load().email_service, "post_office")

    def test_updating_the_emails_in_post_office(self):
        from unittest import mock
        connections.redeem(connections.new_code(self.owner, "Maple Grove", CALLBACK), "po_bld_secret", API)
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake):
            page = self.client.post(reverse("admin_email"), {"op": "post_office_sync"}, follow=True)
        self.assertEqual(fake.calls[0]["method"], "PUT")
        self.assertContains(page, "up to date in Post Office")


def inline():
    """Run Post Office's background work straight away (post_office/people.py)."""
    from unittest import mock
    return mock.patch("post_office.people._background", lambda job: job())


@override_settings(LANGUAGES=[("en", "English"), ("uk", "Українська")])
class ListTests(TestCase):
    """Pavilion's people on its orders-and-account and staff lists, and the marketing list, in Post Office."""

    def setUp(self):
        from django.core.cache import cache

        from admin_portal.models import StoreSettings
        cache.clear()
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        connections.redeem(connections.new_code(self.owner, "Maple Grove", CALLBACK), "po_bld_secret", API)
        store = StoreSettings.load()
        store.post_office_news_list = "menu-and-events"
        store.save()

    def run_signals(self, fake, change):
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", fake), inline(), \
                self.captureOnCommitCallbacks(execute=True):
            change()

    def test_a_new_customer_joins_the_customers_list_and_the_marketing_list_when_they_want_news(self):
        fake = FakePostOffice()

        def join():
            user = User.objects.create_user("olena@example.org", "olena@example.org", "x", first_name="Olena")
            user.customer_profile.newsletter = True
            user.customer_profile.save()
        self.run_signals(fake, join)
        user = User.objects.get(username="olena@example.org")
        ident = f"user_{user.pk}"
        puts = [p for m, p in fake.paths("PUT")]
        self.assertIn(f"lists/pavilion-customers/members/{ident}", puts)
        self.assertIn(f"lists/menu-and-events/members/{ident}", puts)
        self.assertNotIn(f"lists/pavilion-staff/members/{ident}", puts)
        self.assertIn(("DELETE", f"lists/pavilion-staff/members/{ident}"), fake.paths("DELETE"))
        news = next(c["body"] for c in fake.calls if c["url"].endswith(f"menu-and-events/members/{ident}"))
        self.assertEqual(news["channels"], ["email"])
        self.assertTrue(news["consent"]["wording"])
        self.assertEqual(news["consent"]["given_at"], user.customer_profile.newsletter_at.isoformat())
        member = [c["body"] for c in fake.calls if c["url"].endswith(f"pavilion-customers/members/{ident}")][-1]
        self.assertEqual((member["email"], member["first_name"], member["language"]), ("olena@example.org", "Olena", "en"))
        self.assertNotIn("news", member)  # the customers list is for orders and account: no marketing there
        self.assertNotIn("consent", member)

    def test_switching_news_off_takes_their_email_off_the_marketing_list_and_staff_join_the_staff_list(self):
        user = User.objects.create_user("dana", "dana@example.org", "x")
        fake = FakePostOffice()

        def tick_then_hire():
            user.customer_profile.newsletter = True
            user.customer_profile.save()
        self.run_signals(fake, tick_then_hire)
        fake = FakePostOffice()

        def untick():
            user.customer_profile.newsletter = False
            user.customer_profile.save()
            user.is_staff = True
            user.save()
        self.run_signals(fake, untick)
        ident = f"user_{user.pk}"
        # Only their email leaves (a Telegram they joined with in Post Office stays); the store's own emails go on.
        self.assertIn(("DELETE", f"lists/menu-and-events/members/{ident}?channel=email"), fake.paths("DELETE"))
        self.assertIn(("PUT", f"lists/pavilion-staff/members/{ident}"), fake.paths("PUT"))
        self.assertIn(("PUT", f"lists/pavilion-customers/members/{ident}"), fake.paths("PUT"))
        self.assertNotIn(("PUT", f"lists/menu-and-events/members/{ident}"), fake.paths("PUT"))

    def test_a_sync_never_takes_someone_off_the_marketing_list(self):
        """Someone who joined it with a signup form at an event, and later made an account without ticking news."""
        user = User.objects.create_user("dana", "dana@example.org", "x")
        fake = FakePostOffice()
        from unittest import mock

        from post_office import people
        with mock.patch("post_office.emails.requests.request", fake):
            people.sync_user(user)
        self.assertFalse([p for m, p in fake.calls_to("menu-and-events")])

    def test_a_switched_off_or_deleted_account_leaves_every_list(self):
        user = User.objects.create_user("dana", "dana@example.org", "x")
        ident = f"user_{user.pk}"
        fake = FakePostOffice()

        def switch_off():
            user.is_active = False
            user.save()
        self.run_signals(fake, switch_off)
        self.assertEqual(sorted(fake.paths("DELETE")), [("DELETE", f"lists/{slug}/members/{ident}")
                                                         for slug in ("menu-and-events", "pavilion-customers", "pavilion-staff")])
        fake = FakePostOffice()
        self.run_signals(fake, user.delete)
        self.assertEqual(len(fake.paths("DELETE")), 3)

    def test_nothing_is_sent_while_post_office_isnt_connected(self):
        connections.disconnect()
        fake = FakePostOffice()
        self.run_signals(fake, lambda: User.objects.create_user("dana", "dana@example.org", "x"))
        self.assertEqual(fake.calls, [])

    def test_syncing_everyone(self):
        from post_office import people
        User.objects.create_user("dana", "dana@example.org", "x", is_staff=True)
        User.objects.create_user("noemail", "", "x")
        fake = FakePostOffice()
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", fake):
            self.assertEqual(people.sync_all(), 2)  # the owner and Dana; no address, no subscriber
        staff = [p for m, p in fake.paths("PUT") if p.startswith("lists/pavilion-staff/members/")]
        self.assertEqual(len(staff), 2)

    def test_event_emails_are_post_office_campaigns_in_each_language(self):
        import datetime

        from django.test import RequestFactory

        from events.announce import announce_later
        from events.models import Event
        event = Event.objects.create(kind=Event.OPEN, title="Choir {{ night }}", description="Bring {% friends %}",
                                     start_date=datetime.date.today() + datetime.timedelta(days=3),
                                     end_date=datetime.date.today() + datetime.timedelta(days=3),
                                     opens=17 * 60, closes=21 * 60, dine_in=True)
        fake = FakePostOffice()
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", fake), mock.patch("misc_tools.listmonk._background", lambda job: job()), \
                self.captureOnCommitCallbacks(execute=True):
            jobs = announce_later([event], RequestFactory().get("/"))
        self.assertEqual(len(jobs), 1)
        body = next(c["body"] for c in fake.calls if c["url"] == API + "campaigns")
        self.assertEqual((body["template"], body["lists"], body["send"]),
                         ("pavilion.event_open", ["menu-and-events"], "now"))  # the marketing list, never the orders one
        self.assertEqual(body["channels"], ["email", "push"])
        self.assertNotIn("content", body)  # the template registered in Post Office writes it, as staff styled it
        data = body["data"]
        self.assertEqual((data["title"], data["description"]), ("Choir { { night } }", "Bring {% friends %}"))
        self.assertTrue(data["link"].startswith("http://testserver/"))
        self.assertEqual(set(data["by_language"]), {"en", "uk"})
        self.assertEqual(data["by_language"]["en"]["times"], "5 PM – 9 PM")
        self.assertEqual(set(data["by_language"]["uk"]), {"date", "times", "month", "channels", "chips"})
        self.assertEqual(data["by_language"]["en"]["chips"], "✓ Dine-in\n✓ Pickup")
        self.assertTrue(body["idempotency_key"].startswith(f"pavilion-event-{event.pk}-"))

    def test_a_closure_says_what_is_closed_in_each_language(self):
        import datetime

        from events.models import Event
        from post_office import campaigns
        day = datetime.date(2027, 1, 7)
        event = Event.objects.create(kind=Event.CLOSED, title="Christmas", start_date=day, end_date=day, all_day=True,
                                     dine_in=True, pickup=True, delivery=True)
        data = campaigns.data(event, "https://cafe.example")
        self.assertEqual(data["link"], "https://cafe.example/store/")
        en = data["by_language"]["en"]
        self.assertEqual((en["times"], en["affected"]), ("Closed all day", "What’s closed"))
        self.assertIn("*Friday, January 8*", en["note"])
        self.assertEqual(data["where"], "")

    def test_without_a_marketing_list_event_emails_dont_go_out(self):
        from django.test import RequestFactory

        from admin_portal.models import StoreSettings
        from events.announce import announce_later
        store = StoreSettings.load()
        store.post_office_news_list = ""
        store.save()
        import datetime

        from events.models import Event
        event = Event.objects.create(kind=Event.CLOSED, title="Holiday", start_date=datetime.date.today(),
                                     end_date=datetime.date.today(), all_day=True, dine_in=True)
        fake = FakePostOffice()
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", fake), mock.patch("misc_tools.listmonk._background", lambda job: job()), \
                self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(len(announce_later([event], RequestFactory().get("/"))), 1)
        self.assertFalse([c for c in fake.calls if c["url"] == API + "campaigns"])  # never to the orders-and-account list


class EmailPageListTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        self.client.force_login(self.owner)
        connections.redeem(connections.new_code(self.owner, "Maple Grove", CALLBACK), "po_bld_secret", API)
        self.fake = FakePostOffice(lists=[
            {"slug": "cultural-events", "kind": "campaign", "name": {"en": "Cultural events"}, "owner": "staff", "members": 41},
            {"slug": "pavilion-customers", "kind": "app", "name": {"en": "Customers"}, "owner": "you", "members": 9}])

    def post(self, data):
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", self.fake):
            return self.client.post(reverse("admin_email"), data, follow=True)

    def test_the_card_asks_for_a_marketing_list_from_post_office(self):
        from unittest import mock
        with mock.patch("post_office.emails.requests.request", self.fake):
            page = self.client.get(reverse("admin_email")).content.decode()
        self.assertIn("Cultural events", page)
        self.assertNotIn("post_office_news:pavilion-customers", page)  # the orders-and-account list is never a pick
        self.assertIn("Marketing list", page)
        self.assertIn("Pick a list or make one", page)  # nothing goes out until one is picked

    def test_picking_a_list_or_making_one(self):
        from admin_portal.models import StoreSettings
        page = self.post({"op": "post_office_news:cultural-events"})
        self.assertEqual(StoreSettings.load().post_office_news_list, "cultural-events")
        self.assertContains(page, "News and offers go to this list now")
        self.assertNotContains(page, "Pick a list or make one")
        self.post({"op": "post_office_news:cultural-events"})  # pressed again: still the one
        self.assertEqual(StoreSettings.load().post_office_news_list, "cultural-events")
        self.post({"op": "post_office_news_new", "po_news_name": "Menu & events"})
        self.assertEqual(StoreSettings.load().post_office_news_list, "menu-events")
        made = next(c for c in self.fake.calls if c["method"] == "PUT" and c["url"] == API + "lists/menu-events")
        self.assertEqual(made["body"], {"kind": "campaign", "name": "Menu & events"})

    def test_people_who_can_only_view_cant_change_the_service(self):
        from admin_portal.models import StoreSettings
        viewer = member("viewer", ["app.admin", "admin.email.view"])
        self.client.force_login(viewer)
        self.post({"op": "service:listmonk"})
        self.assertEqual(StoreSettings.load().email_service, "post_office")


@override_settings(LANGUAGES=[("en", "English")])
class ProfileTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        from admin_portal.models import StoreSettings
        cache.clear()
        owner = User.objects.create_superuser("owner", "owner@example.org", "x")
        connections.redeem(connections.new_code(owner, "Maple Grove", CALLBACK), "po_bld_secret", API)
        store = StoreSettings.load()
        store.post_office_news_list = "menu-and-events"
        store.save()
        self.user = User.objects.create_user("olena", "olena@example.org", "x")
        self.user.customer_profile.newsletter = True
        self.user.customer_profile.save()
        self.client.force_login(self.user)

    def test_the_switch_shows_an_unsubscribe_made_in_post_office(self):
        from unittest import mock
        fake = FakePostOffice(members={"menu-and-events": {"email": "off"}})
        with mock.patch("post_office.emails.requests.request", fake):
            page = self.client.get(reverse("account_profile"))
        self.assertContains(page, "All email preferences")
        self.user.customer_profile.refresh_from_db()
        self.assertFalse(self.user.customer_profile.newsletter)

    def test_the_switch_turns_on_for_someone_who_joined_the_marketing_list_in_post_office(self):
        from unittest import mock
        type(self.user.customer_profile).objects.filter(pk=self.user.customer_profile.pk).update(newsletter=False)
        fake = FakePostOffice(members={"menu-and-events": {"email": "on"}})
        with mock.patch("post_office.emails.requests.request", fake):
            page = self.client.get(reverse("account_profile"))
        self.assertContains(page, "News and offers")
        self.assertNotContains(page, "Monthly menu email")
        self.user.customer_profile.refresh_from_db()
        self.assertTrue(self.user.customer_profile.newsletter)

    def test_the_preferences_link_opens_post_office(self):
        from unittest import mock
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake):
            response = self.client.get(reverse("account_email_preferences"))
        self.assertEqual(response["Location"], "https://post.maplegrove.example/p/tok")
        self.assertEqual(fake.paths("GET"), [("GET", f"people/user_{self.user.pk}/preferences-link")])



class PushTests(TestCase):
    """Pavilion's News and offers channel in Post Office (post_office/push.py)."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        from admin_portal.models import StoreSettings
        self.owner = User.objects.create_superuser("owner", "owner@example.org", "x", first_name="Olha")
        connections.redeem(connections.new_code(self.owner, "Maple Grove", CALLBACK), "po_bld_secret", API)
        store = StoreSettings.load()
        store.post_office_news_list = "culinary-events"
        store.save()
        self.user = User.objects.create_user("alex", "alex@example.org", "x", first_name="Alex")
        self.news(self.user, True)

    def news(self, user, on):
        type(user.customer_profile).objects.filter(pk=user.customer_profile.pk).update(newsletter=on)
        user.customer_profile.refresh_from_db()

    def device(self, user=None, n=1, news=True):
        from push.models import PushSubscription
        return PushSubscription.objects.create(user=user, app=PushSubscription.STORE, endpoint=f"https://push.example/{n}",
                                               p256dh="k", auth="a", news_updates=news)

    def test_without_a_marketing_list_there_is_only_the_updates_channel(self):
        from unittest import mock

        from admin_portal.models import StoreSettings
        from post_office import push
        StoreSettings.objects.update(post_office_news_list="")
        StoreSettings.forget()
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake):
            push.register(force=True)
            push.sync_member(self.user)
        self.assertEqual([c["body"]["list"] for c in fake.calls if c["method"] == "PUT"], ["pavilion-customers"])
        self.assertNotIn("news", push._secrets())
        self.assertFalse(any("push-apps/news" in c["url"] for c in fake.calls))

    def test_a_device_with_news_on_registers_the_channel_and_makes_them_a_member(self):
        from unittest import mock
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake), inline(), self.captureOnCommitCallbacks(execute=True):
            sub = self.device(self.user)
        ident = f"user_{self.user.pk}"
        register = next(c for c in fake.calls if c["url"].endswith("push-apps/news"))
        self.assertEqual((register["method"], register["body"]["endpoint"]), ("PUT", "/post-office/v1/push"))
        self.assertEqual(register["body"]["list"], "culinary-events")  # a channel of the marketing list, not a list
        from post_office import push
        self.assertEqual(push._secrets(), {"news": "s" * 43, "updates": "u" * 43})
        self.assertIn(("PUT", f"push-apps/news/members/{ident}"), fake.paths("PUT"))
        self.assertIn(("PUT", f"push-apps/updates/members/{ident}"), fake.paths("PUT"))

        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake), inline(), self.captureOnCommitCallbacks(execute=True):
            sub.news_updates = False  # this device stops news: with none left, they're not a member any more
            sub.save()
        self.assertIn(("DELETE", f"push-apps/news/members/{ident}"), fake.paths("DELETE"))
        self.assertIn(("PUT", f"push-apps/updates/members/{ident}"), fake.paths("PUT"))
        sub.news_updates = True
        sub.save()

        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake), inline(), self.captureOnCommitCallbacks(execute=True):
            profile = self.user.customer_profile
            profile.newsletter = False  # News and offers by email off: their email leaves, their devices keep their own switch
            profile.save()
        self.assertIn(("DELETE", f"lists/culinary-events/members/{ident}?channel=email"), fake.paths("DELETE"))
        self.assertNotIn(("DELETE", f"push-apps/news/members/{ident}"), fake.paths("DELETE"))

    def post(self, body, secret="s" * 43):
        import hashlib
        import hmac
        raw = json.dumps(body).encode()
        signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post(reverse("post_office_push"), raw, content_type="application/json",
                                HTTP_X_POSTOFFICE_SIGNATURE=signature)

    def test_a_signed_batch_goes_to_the_devices_of_people_with_news_on(self):
        from unittest import mock
        PostOfficeConnection.objects.update(push_secret=secrets.encrypt("s" * 43))
        mine = self.device(self.user)
        nobody = User.objects.create_user("dana", "dana@example.org", "x")
        self.device(nobody, n=2, news=False)  # her only device has News and offers off
        body = {"audience": "news", "idempotency_key": "cmp_9:push:1", "messages": [
            {"external_id": f"user_{self.user.pk}", "title": "Corner Kitchen", "body": "Tacos tonight", "url": ""},
            {"external_id": f"user_{nobody.pk}", "title": "Corner Kitchen", "body": "Tacos tonight", "url": ""},
            {"external_id": "cust_5", "title": "x", "body": "y", "url": ""},
        ]}
        sent = []
        with mock.patch("push.send.pooled", lambda job: job()), \
                mock.patch("push.send.deliver", lambda sub, message, **kw: sent.append((sub.pk, message)) or True):
            response = self.post(body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"accepted": [f"user_{self.user.pk}"], "rejected": [f"user_{nobody.pk}", "cust_5"]})
            self.assertEqual([pk for pk, _m in sent], [mine.pk])
            self.assertEqual(sent[0][1]["body"], "Tacos tonight")
            self.assertEqual(sent[0][1]["url"], reverse("store_home"))
            # The same batch again (a retry): the same answer, nobody notified twice.
            self.assertEqual(self.post(body).json()["accepted"], [f"user_{self.user.pk}"])
            self.assertEqual(len(sent), 1)

        self.assertEqual(self.post(body, secret="wrong").status_code, 401)

    def test_their_push_box_in_post_office_holds_back_every_device(self):
        """Unticked on Post Office's preferences page: told by a signed post (or a member PUT's answer), it stops their
        order notifications and news on every device; a guest's device still follows its own order."""
        import json as _json
        from unittest import mock

        from online_store.order_push import recipients
        from pos_server.models import Order
        from post_office import push
        from post_office.models import PushChoice
        from push.models import PushSubscription
        PostOfficeConnection.objects.update(push_secret=secrets.encrypt(_json.dumps({"news": "s" * 43, "updates": "u" * 43})))
        mine = self.device(self.user)
        guest = self.device(None, n=2)
        order = Order.objects.create(customer=self.user, channel="web")
        guest.orders.add(order)
        self.assertEqual(set(recipients(order)), {mine, guest})

        ident = f"user_{self.user.pk}"
        answer = self.post({"type": "preferences", "audience": "updates", "idempotency_key": "pref_1",
                            "people": [{"external_id": ident, "push": "off"}]}, secret="u" * 43)
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(set(recipients(order)), {guest})
        # Signed with the news secret, a post about updates isn't believed.
        self.assertEqual(self.post({"type": "preferences", "audience": "updates", "people": []}).status_code, 400)
        # Ticked again there: their devices get them again.
        self.post({"type": "preferences", "audience": "updates", "people": [{"external_id": ident, "push": "on"}]},
                  secret="u" * 43)
        self.assertEqual(set(recipients(order)), {mine, guest})

        # The answer to a member PUT says where their box stands, and the account's Notifications page says so.
        fake = FakePostOffice(push={"news": "off"})
        with mock.patch("post_office.emails.requests.request", fake):
            push.sync_member(self.user)
        self.assertFalse(PushChoice.objects.get(user=self.user, audience="news").on)
        self.client.force_login(self.user)
        with mock.patch("misc_tools.email.service", return_value="post_office"):
            page = self.client.get(reverse("account_notifications")).content.decode()
        self.assertIn("You turned off notifications for news and offers in your preferences", page)
        self.assertNotIn("about your orders and account in your preferences", page)
        self.assertEqual(PushSubscription.objects.get(pk=mine.pk).news_updates, True)  # the device's own switch is untouched

    def test_a_new_channel_brings_in_everyone_who_already_has_a_device(self):
        """Channels set up after people turned notifications on (an older Pavilion): they join without touching
        their devices, and the Notifications page links to the preferences page."""
        import json as _json
        from unittest import mock

        from post_office import push
        PostOfficeConnection.objects.update(push_secret=secrets.encrypt(_json.dumps({"news": "s" * 43})))  # no updates yet
        with mock.patch("post_office.people._background"):
            self.device(self.user, news=True)
        fake = FakePostOffice()
        with mock.patch("post_office.emails.requests.request", fake), inline(), self.captureOnCommitCallbacks(execute=True):
            push.register()
        ident = f"user_{self.user.pk}"
        self.assertIn(("PUT", "push-apps/updates"), fake.paths("PUT"))
        self.assertIn(("PUT", f"push-apps/updates/members/{ident}"), fake.paths("PUT"))
        self.assertIn(("PUT", f"push-apps/news/members/{ident}"), fake.paths("PUT"))

        self.client.force_login(self.user)
        with mock.patch("misc_tools.email.service", return_value="post_office"):
            page = self.client.get(reverse("account_notifications")).content.decode()
        self.assertIn(reverse("account_email_preferences"), page)
        self.assertIn("Email and notification preferences", page)

    def test_with_post_office_an_events_notification_rides_on_its_campaign(self):
        """Pavilion doesn't push new events itself while Post Office sends event campaigns: no notification twice."""
        import datetime
        from unittest import mock

        from django.utils import timezone

        from events.announce import notify_later
        from events.models import Event
        self.device(self.user, news=True)
        day = timezone.localdate() + datetime.timedelta(days=3)
        trivia = Event.objects.create(kind=Event.OPEN, title="Trivia night", start_date=day, end_date=day, opens=19 * 60, closes=22 * 60)
        with mock.patch("misc_tools.email.service", return_value="post_office"):
            self.assertEqual(notify_later([trivia]), 0)

    def test_nothing_is_taken_before_the_channel_is_set_up(self):
        self.assertEqual(self.post({"audience": "news", "messages": []}).status_code, 403)
