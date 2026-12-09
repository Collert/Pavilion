"""
What the Pavilion POS Android app (android/, docs/pos-bridge.md) asks of the server:

- square_credentials: what Square's Mobile Payments SDK needs to authorize on the phone (the store's OAuth access token
  and location). Only for signed-in register staff on a registered device, only over HTTPS, never cached.
- version_json: the newest release of the app, so it can offer to update itself (it's sideloaded, not on Play).
  Read from the repository's GitHub Releases (tags android-v1.2.3, each with an APK), cached for a few minutes.
"""
import logging
import re

import requests
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from pos_server.devices import device_required
from pos_server.register import register_staff_required

from . import square
from .models import SquareConnection
from .square_oauth import access_token, environment

logger = logging.getLogger(__name__)

APP_ID = "pavilion-pos"  # the app checks this when someone types a server address
VERSION_CACHE = "pos-app:version"
TAG = re.compile(r"^android-v(\d+)\.(\d+)\.(\d+)$")


def version_code(name: str) -> int:
    """1.2.3 → 10203: how android/app/build.gradle.kts numbers a version, so newer is always bigger."""
    major, minor, patch = (int(n) for n in name.split("."))
    return major * 10000 + minor * 100 + patch


def square_credentials_for_app():
    """(credentials dict, None) or (None, message). The connected account's token (refreshed when it's close to running
    out), else in the sandbox only, SQUARE_ACCESS_TOKEN: Square allows personal tokens in the sandbox, not production."""
    connection = SquareConnection.current()
    if connection:
        token, location, expires = access_token(connection), connection.location_id, connection.expires_at
    elif environment() == "sandbox" and settings.SQUARE_ACCESS_TOKEN:
        token, location, expires = settings.SQUARE_ACCESS_TOKEN, settings.SQUARE_LOCATION_ID or "", None
    else:
        return None, _("Connect Square on the admin's Payments page first.")
    if not settings.SQUARE_APPLICATION_ID or not token or not location:
        return None, _("Square isn't fully set up: pick a location on the admin's Payments page.")
    return {"provider": "square", "applicationId": settings.SQUARE_APPLICATION_ID, "accessToken": token, "locationId": location,
            "environment": environment(), "currency": square.CURRENCY, "expiresAt": expires.isoformat() if expires else None}, None


@never_cache
@register_staff_required
@device_required
def square_credentials(request):
    """GET: {provider, applicationId, accessToken, locationId, environment, currency, expiresAt} for the app's SDK."""
    if request.method != "GET":
        return JsonResponse({"message": "GET only"}, status=405)
    if not (request.is_secure() or settings.DEBUG):
        return JsonResponse({"message": _("Pavilion only hands out payment credentials over HTTPS.")}, status=403)
    credentials, problem = square_credentials_for_app()
    if problem:
        return JsonResponse({"message": problem}, status=503)
    return JsonResponse(credentials)


def latest_release() -> dict:
    """
    The newest android-v* release on GitHub with an APK: {versionCode, versionName, apkUrl, notes, size (bytes),
    published (ISO time), page (the release's GitHub page)}, or {}.
    """
    repo = getattr(settings, "POS_APP_GITHUB_REPO", "")
    if not repo:
        return {}
    response = requests.get(f"https://api.github.com/repos/{repo}/releases", params={"per_page": 30}, timeout=5,
                            headers={"Accept": "application/vnd.github+json"})
    response.raise_for_status()
    best = {}
    for release in response.json():
        match = TAG.match(release.get("tag_name") or "")
        apk = next((a for a in release.get("assets") or [] if a.get("name", "").endswith(".apk")), None)
        if release.get("draft") or release.get("prerelease") or not match or not apk:
            continue
        name = ".".join(match.groups())
        if version_code(name) > best.get("versionCode", 0):
            best = {"versionCode": version_code(name), "versionName": name, "apkUrl": apk["browser_download_url"],
                    "notes": (release.get("body") or "")[:2000], "size": apk.get("size") or 0,
                    "published": release.get("published_at") or "", "page": release.get("html_url") or ""}
    return best


def cached_release() -> dict:
    """latest_release(), asking GitHub at most every 10 minutes (every minute while it fails)."""
    release = cache.get(VERSION_CACHE)
    if release is None:
        try:
            release = latest_release()
            cache.set(VERSION_CACHE, release, 600)
        except (requests.RequestException, ValueError):
            logger.warning("Couldn't read the POS app's releases", exc_info=True)
            release = {}
            cache.set(VERSION_CACHE, release, 60)
    return release


@never_cache
def version_json(request):
    """GET /pos-app/version.json: public (the app reads it before anyone signs in, and to check a typed address)."""
    return JsonResponse({"app": APP_ID, "versionCode": 0, **cached_release()})
