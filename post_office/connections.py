"""
Connecting to Post Office (Post Office's INTEGRATION.md §0) and reading the connection afterwards.

Post Office's Settings send an admin to the consent page (views.authorize); Approve hands Post Office a one-time code
(new_code), and Post Office posts it back with the building key it made for Pavilion (redeem). The key is kept
encrypted; `current()` gives (api_url, key) to whatever calls Post Office.
"""
import secrets as tokens
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone

from payments import secrets

from .models import ConnectCode, PostOfficeConnection, hash_token

KIND = "pavilion"


class InvalidCode(Exception):
    """A wrong, used or expired code, or a key for another host than the one approved."""


def instance_name() -> str:
    from admin_portal.models import StoreSettings
    return StoreSettings.load().name


def http_url(value, max_length=1000) -> str:
    """`value` if it's an http(s) address with a host, else ""."""
    value = str(value or "").strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    return value if parts.scheme in ("http", "https") and parts.hostname and len(value) <= max_length else ""


def new_code(user, name, callback) -> str:
    code = tokens.token_urlsafe(32)
    ConnectCode.objects.create(code_hash=hash_token(code), name=str(name or "")[:120], host=urlsplit(callback).netloc.lower()[:255],
                               created_by=user if user and user.is_authenticated else None)
    ConnectCode.objects.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()  # old ones don't pile up
    return code


@transaction.atomic
def redeem(code, api_key, api_url, name="", base_url="") -> PostOfficeConnection:
    """Trade a code for the connection, replacing any earlier one. Raises InvalidCode."""
    now = timezone.now()
    row = ConnectCode.objects.filter(code_hash=hash_token(str(code or "")), used_at__isnull=True, expires_at__gt=now).first() if code else None
    if row is None or urlsplit(api_url).netloc.lower() != row.host:
        raise InvalidCode()
    # claimed with a conditional update, so two calls with the same code can't both win
    if not ConnectCode.objects.filter(pk=row.pk, used_at__isnull=True).update(used_at=now):
        raise InvalidCode()
    PostOfficeConnection.objects.all().delete()
    parts = urlsplit(api_url)
    from .people import sync_all_later
    sync_all_later()  # everyone with an account onto Pavilion's lists, after this commits
    return PostOfficeConnection.objects.create(
        name=(str(name or "").strip() or row.name or "Post Office")[:120],
        base_url=(http_url(base_url, 300) or f"{parts.scheme}://{parts.netloc}")[:300], api_url=api_url[:300],
        api_key=secrets.encrypt(str(api_key)), connected_by=row.created_by, connected_at=now)


def connect_url(post_office, here, back) -> str:
    """Where the Email page's Connect button sends the browser: Post Office's Connect form with this Pavilion's address
    filled in, which comes back to `back` (Post Office's INTEGRATION.md §0d)."""
    from urllib.parse import urlencode
    return post_office.rstrip("/") + "/settings/buildings/connect/?" + urlencode({"address": here, "return_to": back})


def connection():
    return PostOfficeConnection.objects.first()


def current():
    """(api_url, key) of the connected Post Office, or None."""
    found = connection()
    key = secrets.decrypt(found.api_key) if found else ""
    return (found.api_url, key) if key else None


def disconnect():
    """Forget the key. Post Office still lists Pavilion until someone disconnects it there."""
    PostOfficeConnection.objects.all().delete()
