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
    """Stands in for requests.request: records calls, answers 200 (or an error for the first `fail` calls)."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], list(fail or [])

    def __call__(self, method, url, json=None, timeout=None, headers=None):
        from unittest import mock
        self.calls.append({"method": method, "url": url, "body": json, "headers": headers})
        if self.fail and method == "POST":
            status, code = self.fail.pop(0)
            return mock.Mock(status_code=status, json=lambda: {"error": {"code": code, "message": "No such template"}})
        answer = {"created": 26, "updated": 0, "kept": 0} if method == "PUT" else {"id": "msg_1", "channels": ["email"]}
        return mock.Mock(status_code=200, json=lambda: answer)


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
        self.assertFalse(any(d["key"].endswith(("event_open", "event_closed")) for d in defs))  # campaigns stay in listmonk
        for d in defs:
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
        put, post = fake.calls
        self.assertEqual((put["method"], put["url"]), ("PUT", API + "templates"))
        self.assertEqual((post["method"], post["url"]), ("POST", API + "messages"))
        self.assertEqual(post["headers"]["Authorization"], "Bearer po_bld_secret")
        body = post["body"]
        self.assertEqual(body["template"], "pavilion.order_ready")
        self.assertEqual(body["to"], {"email": "olena@example.org", "language": "en"})
        self.assertEqual(body["data"]["number"], "0142")
        self.assertTrue(body["idempotency_key"])
        self.send(fake)
        self.assertEqual([c["method"] for c in fake.calls], ["PUT", "POST", "POST"])  # templates sent once while unchanged

    def test_a_known_person_is_sent_with_their_id(self):
        User.objects.create_user("olena", "olena@example.org", "x", first_name="Olena")
        fake = FakePostOffice()
        self.send(fake)
        to = fake.calls[-1]["body"]["to"]
        self.assertEqual((to["external_id"], to["first_name"]), (f"user_{User.objects.get(username='olena').pk}", "Olena"))

    def test_an_unknown_template_is_registered_again_and_retried(self):
        fake = FakePostOffice(fail=[(404, "unknown_template")])
        self.assertTrue(self.send(fake))
        self.assertEqual([c["method"] for c in fake.calls], ["PUT", "POST", "PUT", "POST"])

    def test_other_refusals_reach_the_caller(self):
        from misc_tools.email import EmailError
        with self.assertRaises(EmailError):
            self.send(FakePostOffice(fail=[(422, "invalid")]))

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
