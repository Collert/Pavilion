import uuid

from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.urls import reverse

from pos_server.devices import DEVICE_COOKIE, set_device_cookie
from pos_server.models import EligibleDevice
from users.testing import crew


@override_settings(ENFORCE_DEVICE_CHECK=False)
class AppSwitcherTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = crew(User.objects.create_user("dana", password="x", is_staff=True, first_name="Dana"))
        cls.boss = User.objects.create_user("boss", password="x", is_staff=True, is_superuser=True)
        cls.customer = User.objects.create_user("cust", password="x")

    def test_staff_only(self):
        url = reverse("app_switcher_index")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_links_to_feedback(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("app_switcher_index"))
        self.assertEqual(str(response.context["apps"][-1]["title"]), "Give feedback")
        self.assertContains(response, 'href="https://hamlet.software/feedback" target="_blank"')

    def test_apps_by_role(self):
        self.client.force_login(self.staff)
        titles = [str(app["title"]) for app in self.client.get(reverse("app_switcher_index")).context["apps"]]
        self.assertIn("Order marking", titles)
        self.assertNotIn("Admin", titles)

    def test_apps_come_from_groups(self):
        from users.testing import crew
        nobody = User.objects.create_user("new", password="x", is_staff=True)
        self.client.force_login(nobody)
        titles = [str(app["title"]) for app in self.client.get(reverse("app_switcher_index")).context["apps"]]
        # everyone clocks in, gets the apps, has a profile and can give feedback
        self.assertEqual(titles, ["Time clock", "Downloads", "My profile", "Give feedback"])
        self.assertContains(self.client.get(reverse("crafting")), "Ask a manager", status_code=403)
        crew(nobody, "app.cookery")
        titles = [str(app["title"]) for app in self.client.get(reverse("app_switcher_index")).context["apps"]]
        self.assertEqual(titles, ["Cookery", "Time clock", "Downloads", "My profile", "Give feedback"])
        self.assertEqual(self.client.get(reverse("crafting")).status_code, 200)
        self.client.force_login(self.boss)
        titles = [str(app["title"]) for app in self.client.get(reverse("app_switcher_index")).context["apps"]]
        self.assertIn("Admin", titles)

    def test_barely_touches_the_database(self):
        self.client.force_login(self.staff)
        self.client.get(reverse("app_switcher_index"))  # a session's first page also notes its language (users/middleware.py)
        with self.assertNumQueries(3):  # the session, the user and their groups' permissions
            response = self.client.get(reverse("app_switcher_index"))
        self.assertContains(response, "Dana")
        self.assertContains(response, "This device")

        device = EligibleDevice.objects.create(name="Front counter", token=uuid.uuid4())
        signed = set_device_cookie(HttpResponse(), device.token).cookies[DEVICE_COOKIE].value
        self.client.cookies[DEVICE_COOKIE] = signed
        with self.assertNumQueries(4):  # plus the device's name
            response = self.client.get(reverse("app_switcher_index"))
        self.assertContains(response, "Front counter")


@override_settings(ENFORCE_DEVICE_CHECK=False)
class RailFooterTests(TestCase):
    """Every staff screen ends its rail the same way: Apps, Lock (register screens), the clock."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = crew(User.objects.create_user("dana", password="x", is_staff=True))

    def positions(self, name):
        self.client.force_login(self.staff)
        html = self.client.get(reverse(name)).content.decode()
        nav = html[html.index('class="rail"'):html.index("</nav>")]
        return {key: nav.find(marker) for key, marker in [
            ("apps", f'href="{reverse("app_switcher_index")}"'),
            ("lock", f'action="{reverse("register_lock")}"'),
            ("clock", 'id="rail-time"'),
        ]}

    def test_register_screens_have_lock_between_apps_and_clock(self):
        for name in ("pos", "cash_drawer"):
            at = self.positions(name)
            self.assertTrue(0 <= at["apps"] < at["lock"] < at["clock"], (name, at))

    def test_kitchen_display_has_apps_and_clock(self):
        at = self.positions("order_marking")
        self.assertEqual(at["lock"], -1)
        self.assertTrue(0 <= at["apps"] < at["clock"])


@override_settings(ENFORCE_DEVICE_CHECK=False)
class DownloadsTests(TestCase):
    """The Downloads page: the Android app's newest release (from GitHub, cached) and the web apps' install guides."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = crew(User.objects.create_user("dana", password="x", is_staff=True, first_name="Dana"))
        cls.customer = User.objects.create_user("cust", password="x")

    def setUp(self):
        from django.core.cache import cache
        from payments import pos_app
        cache.delete(pos_app.VERSION_CACHE)

    def test_staff_only_and_on_the_launcher(self):
        url = reverse("app_downloads")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.staff)
        apps = self.client.get(reverse("app_switcher_index")).context["apps"]
        self.assertIn(url, [app["url"] for app in apps])

    def test_the_newest_apk_with_install_steps(self):
        from unittest import mock
        release = [{"tag_name": "android-v1.2.0", "draft": False, "prerelease": False, "body": "Fixes",
                    "published_at": "2026-12-09T18:00:00Z", "html_url": "https://github.com/x/y/releases/tag/android-v1.2.0",
                    "assets": [{"name": "pavilion-pos-1.2.0.apk", "size": 150_000_000,
                                "browser_download_url": "https://github.com/x/y/releases/download/android-v1.2.0/pavilion-pos-1.2.0.apk"}]}]
        self.client.force_login(self.staff)
        with mock.patch("payments.pos_app.requests.get") as get:
            get.return_value = mock.Mock(raise_for_status=lambda: None, json=lambda: release)
            response = self.client.get(reverse("app_downloads"))
            self.client.get(reverse("pos_app_version"))
        self.assertEqual(get.call_count, 1)  # one cached lookup for the page and version.json
        self.assertContains(response, 'href="https://github.com/x/y/releases/download/android-v1.2.0/pavilion-pos-1.2.0.apk" download')
        self.assertContains(response, "Version 1.2.0")
        self.assertContains(response, "<strong>testserver</strong>")  # the address to type in the app
        self.assertContains(response, 'src="data:image/svg+xml', count=3)  # the APK, courier and store codes
        self.assertContains(response, reverse("delivery_orders"))
        self.assertContains(response, reverse("store_install"))

    def test_no_release_yet(self):
        from unittest import mock
        self.client.force_login(self.staff)
        with mock.patch("payments.pos_app.requests.get") as get:
            get.return_value = mock.Mock(raise_for_status=lambda: None, json=lambda: [])
            response = self.client.get(reverse("app_downloads"))
        self.assertContains(response, "No version has been released yet")
        self.assertNotContains(response, "Download the APK")
        self.assertContains(response, 'src="data:image/svg+xml', count=2)
