import uuid
from datetime import datetime

from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

import segno

from pos_server.devices import DEVICE_COOKIE, staff_required
from pos_server.models import EligibleDevice
from users.access import can

# Tiles on the app switcher: (url name, title, description, icon path, icon background, icon colour, the
# users/access.py app code a group must give, or None: everyone)
APPS = [
    ("pos", _("Register"), _("Ring up orders and take payment"),
     "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z", "#F4A93B", "#14261F", "app.register"),
    ("order_marking", _("Order marking"), _("See station tickets and move them along"),
     "M6 3h12v18l-3-2-3 2-3-2-3 2z M9 8h6 M9 12h6 M9 16h3", "#1F4A3A", "#FFFFFF", "app.marking"),
    ("crafting", _("Cookery"), _("Craft components and run transforms"),
     "M7 14.5h10V20H7z M7 14.5a4 4 0 0 1-1.3-7.8A4.6 4.6 0 0 1 12 4a4.6 4.6 0 0 1 6.3 2.7A4 4 0 0 1 17 14.5 M10 17.5h4",
     "#FDEBD0", "#8A4B00", "app.cookery"),
    ("component_availability", _("Availability"), _("Turn items off or keep selling past zero"),
     "M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18z M8 12h8 M12 8v8", "#DCEBE2", "#1F4A3A", "app.availability"),
    ("cash_drawer", _("Cash drawer"), _("Open, count and close the till"),
     "M3 6h18v12H3z M12 9.4a2.6 2.6 0 1 0 0 5.2a2.6 2.6 0 1 0 0-5.2z", "#14261F", "#F4A93B", "app.drawer"),
    ("delivery_orders", _("Deliveries"), _("Courier app: take delivery orders to the door"),
     "M8 9h12l-1 11H9z M11 9V7.5a3 3 0 0 1 6 0V9 M2 12h4 M3 16h4", "#E6ECE8", "#1F4A3A", "app.courier"),
    ("screens", _("Screens"), _("Status boards and signage built from widgets"),
     "M4 5h16 M4 10h16 M4 15h10 M4 20h7", "#FBE9E5", "#8E2914", "app.screens"),
    ("audio_index", _("Channels"), _("Music, talk and messages for the team"),
     "M4 10v4h4l5 4V6L8 10z M16 9a4 4 0 0 1 0 6 M18.5 6.5a7.5 7.5 0 0 1 0 11", "#EDE7F8", "#7A5AC8", "app.audio"),
    ("time_clock", _("Time clock"), _("Clock in, take a break, clock out"),
     "M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18z M12 7v5l3 2", "#FFF3DD", "#8A4B00", None),
    ("app_downloads", _("Downloads"), _("Get Pavilion's apps on phones and tablets"),
     "M12 3v12 M7 10l5 5 5-5 M5 21h14", "#E1F0E8", "#1F4A3A", None),
    ("account_profile", _("My profile"), _("Your name, contact details and language"),
     "M12 8a3.5 3.5 0 1 0 0-.01 M5 20c0-4 3-6.5 7-6.5s7 2.5 7 6.5", "#EAF0F8", "#2C4E7C", None),
    ("admin_home", _("Admin"), _("Menus, staff, stations and reports"),
     "M12 9a3 3 0 1 0 0 6a3 3 0 1 0 0-6z M12 2v3 M12 19v3 M2 12h3 M19 12h3 M4.9 4.9l2.1 2.1 M17 17l2.1 2.1 M4.9 19.1 7 17 M17 7l2.1-2.1",
     "#F1F4F2", "#14261F", "app.admin"),
]

# The last tile, for everyone: bugs and feature requests go to Hamlet, the project Pavilion is part of.
FEEDBACK = {
    "url": "https://hamlet.software/feedback", "external": True,
    "title": _("Give feedback"), "desc": _("Report a bug or request a feature"),
    "path": "M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-7l-5 4v-4H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z M8 10h8 M8 13h5",
    "bg": "#E3EEF2", "fg": "#1F5566",
}


def device_name(request):
    """This device's name if it's registered (one indexed lookup), else None."""
    token = request.get_signed_cookie(DEVICE_COOKIE, default=None)
    try:
        token = uuid.UUID(str(token)) if token else None
    except ValueError:
        return None
    return EligibleDevice.objects.filter(token=token).values_list("name", flat=True).first() if token else None


@staff_required
def index(request):
    """
    The app launcher. Deliberately light: besides the signed-in user, the only query is the device's name.
    "Today so far" comes from this browser tab's sessionStorage (pos_server/static/pos_server/device-stats.js).
    """
    user = request.user
    apps = [{"url": reverse(name), "title": title, "desc": desc, "path": path, "bg": bg, "fg": fg}
            for name, title, desc, path, bg, fg, code in APPS if code is None or can(user, code)]
    apps.append(FEEDBACK)
    return render(request, "app_switcher/index.html", {
        "apps": apps,
        "device_name": device_name(request),
        "first_name": user.first_name or user.username,
    })


def qr(url):
    """An SVG QR code (an <img> src) for a link, in Pavilion's ink."""
    return segno.make(url, error="m").svg_data_uri(scale=6, border=2, dark="#14261F", light="#FFFFFF")


@staff_required
def downloads(request):
    """
    Pavilion's apps and how to install them: the Android POS app (the newest GitHub release's APK, read through
    payments.pos_app, cached), the courier app and the store app (both web apps installed from the browser).
    """
    from payments.pos_app import cached_release

    release = dict(cached_release())
    if release.get("published"):
        try:
            release["published"] = datetime.fromisoformat(release["published"].replace("Z", "+00:00"))
        except ValueError:
            release["published"] = None
    origin = request.build_absolute_uri("/").rstrip("/")
    courier = request.build_absolute_uri(reverse("delivery_orders"))
    store = request.build_absolute_uri(reverse("store_install"))
    return render(request, "app_switcher/downloads.html", {
        "release": release,
        "apk_qr": qr(release["apkUrl"]) if release.get("apkUrl") else None,
        "server": origin.split("://", 1)[-1],
        "courier_url": courier, "courier_qr": qr(courier),
        "store_url": store, "store_qr": qr(store),
    })
