"""
Pavilion's people in Post Office's lists (Post Office's INTEGRATION.md §3), what listmonk's lists were for:

- "<store> customers" (`CUSTOMERS`, an app list): everyone with an account, for receipts and the store's other
  emails (people turn those off on Post Office's preferences page; essential ones, like password resets, still
  come). It is also where news goes: customers who ticked "Monthly menu email" said yes to news there (when they
  ticked it is the consent), and the "News and offers" push channel rides on it (push.py), so a campaign staff send
  to it reaches each customer by email, as a notification, or both, as they chose. Event announcements go to it
  (post_office/campaigns.py). An unsubscribe in Post Office stops news but never the store's own emails, and wins
  over an older tick, so a sync never brings news back to someone who left; ticking it again in Pavilion does.
- "<store> staff" (`STAFF`, an app list): staff, for the Team emails and staff invites.
- An extra list (`StoreSettings.post_office_news_list`, optional, a campaign list picked or made on the Email page's
  Post Office card, such as one non-customers join in Post Office): customers who ticked the menu email are put on
  it too, and event announcements go to it as well.

Everyone is synced in the background after Post Office connects and from the Email page; one person after commit when
their account, staff status, language or menu-email choice changes (users/models.py signals). Nothing here ever
raises into a request.
"""
import logging
import threading

from django.core.cache import cache
from django.db import close_old_connections, transaction
from django.utils.text import slugify

from . import connections

logger = logging.getLogger(__name__)

CUSTOMERS, STAFF = "pavilion-customers", "pavilion-staff"
SYNC = "post_office:sync"  # cache: {"state": running|done|failed, "count", "error"} for the Email page
LISTS = "post_office:lists"  # cache: the lists Post Office offers (GET /lists), ten seconds
NEWS_WORDING = "Send me the monthly menu email (new dishes, seasonal menus and events)."


def external_id(user_or_pk) -> str:
    return f"user_{getattr(user_or_pk, 'pk', user_or_pk)}"


def _call(method, path, payload=None):
    from .emails import call
    return call(method, path, payload)


def news_list() -> str:
    from admin_portal.models import StoreSettings
    return StoreSettings.load().post_office_news_list


def ensure_lists(force=False):
    """Make Pavilion's two app lists in Post Office (named after the store) once per connection."""
    from admin_portal.models import StoreSettings
    found = connections.connection()
    if found is None:
        return
    key = f"post_office:app_lists:{found.pk}:2"  # 2: the push channel moved onto the customers list
    store = StoreSettings.load().name or "Pavilion"
    if not force and cache.get(key) == store:
        return
    _call("PUT", f"lists/{CUSTOMERS}", {"kind": "app", "name": f"{store} customers",
                                       "description": "Everyone with an account in the online store"})
    _call("PUT", f"lists/{STAFF}", {"kind": "app", "name": f"{store} staff", "description": "The team"})
    from . import push
    push.register(force=True)  # the News and offers push channel (push.py), on the customers list
    cache.set(key, store, None)


def _member(user) -> dict:
    from users.models import language_of
    out = {"email": user.email, "language": language_of(user)}
    if user.first_name:
        out["first_name"] = user.first_name[:150]
    if user.last_name:
        out["last_name"] = user.last_name[:150]
    return out


def _consent(user) -> dict:
    profile = getattr(user, "customer_profile", None)
    when = (profile.newsletter_at if profile else None) or user.date_joined
    return {"wording": NEWS_WORDING, "given_at": when.isoformat()}


def sync_user(user):
    """Put one person on the lists they belong on now. Raises PostOfficeError."""
    ident = external_id(user)
    if not user.is_active or not user.email:
        forget(user.pk)
        return
    ensure_lists()
    member = _member(user)
    profile = getattr(user, "customer_profile", None)
    ticked = profile is not None and profile.newsletter
    # News on the customers list: only a yes is sent here (leave_news sends the no), so a sync never undoes an
    # unsubscribe made in Post Office after the tick.
    _call("PUT", f"lists/{CUSTOMERS}/members/{ident}", {**member, "news": True, "consent": _consent(user)} if ticked else member)
    if user.is_staff:
        _call("PUT", f"lists/{STAFF}/members/{ident}", member)
    else:
        _call("DELETE", f"lists/{STAFF}/members/{ident}")
    news = news_list()
    if news and ticked:
        _call("PUT", f"lists/{news}/members/{ident}", {**member, "channels": ["email"], "consent": _consent(user)})
    from . import push
    push.sync_member(user)


def forget(user_pk):
    """Someone whose account is gone or switched off: off Pavilion's lists and the newsletter."""
    ident = external_id(user_pk)
    for slug in (CUSTOMERS, STAFF, news_list()):
        if slug:
            _call("DELETE", f"lists/{slug}/members/{ident}")
    found = connections.connection()
    if found is not None and found.push_secret:
        from .push import AUDIENCE
        _call("DELETE", f"push-apps/{AUDIENCE}/members/{ident}")


def leave_news(user):
    """They unticked the menu email in Pavilion: no more news in Post Office either (the store's own emails stay)."""
    ident = external_id(user)
    if user.is_active and user.email:
        _call("PUT", f"lists/{CUSTOMERS}/members/{ident}", {**_member(user), "news": False})
    news = news_list()
    if news:
        _call("DELETE", f"lists/{news}/members/{ident}")


def news_state(user) -> str | None:
    """"on" or "off" for the menu email as Post Office has it (they may have unsubscribed, or said yes, there), or
    None when it can't say (not connected, not reachable)."""
    if connections.connection() is None:
        return None
    ident = external_id(user)
    try:
        on = bool((_call("GET", f"lists/{CUSTOMERS}/members/{ident}").get("news") or {}).get("email"))
        news = news_list()
        if not on and news:
            on = (_call("GET", f"lists/{news}/members/{ident}").get("channels") or {}).get("email") == "on"
    except Exception:  # never let Post Office break the page
        logger.warning("Couldn't ask Post Office about %s's menu email", user.pk, exc_info=True)
        return None
    return "on" if on else "off"


def offered(force=False) -> list:
    """The campaign lists the Email page offers for the menu email: [{"slug", "name", "owner", "members"}]. Raises
    PostOfficeError."""
    found = None if force else cache.get(LISTS)
    if found is None:
        from django.utils.translation import get_language
        rows = _call("GET", "lists").get("lists") or []
        lang = (get_language() or "en").split("-")[0]
        found = []
        for row in rows:
            if row.get("kind") != "campaign":
                continue
            names = row.get("name") if isinstance(row.get("name"), dict) else {}
            name = names.get(lang) or names.get("en") or next(iter(names.values()), "") or row.get("slug")
            found.append({"slug": row.get("slug"), "name": name, "owner": row.get("owner"), "members": row.get("members")})
        cache.set(LISTS, found, 10)  # short: a list just made in Post Office shows up almost straight away
    return found


def make_news_list(name) -> str:
    """A new campaign list for the menu email, named `name`. Returns its slug. Raises PostOfficeError."""
    base = slugify(name)[:60] or "newsletter"
    taken = {row["slug"] for row in offered(force=True)}
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    _call("PUT", f"lists/{slug}", {"kind": "campaign", "name": name[:120]})
    cache.delete(LISTS)
    return slug


def people():
    from django.contrib.auth.models import User
    return User.objects.filter(is_active=True).exclude(email="").select_related("customer_profile", "preference")


def sync_all() -> int:
    ensure_lists(force=True)
    count = 0
    for user in people():
        sync_user(user)
        count += 1
    return count


def _background(job):
    def run():
        close_old_connections()
        try:
            job()
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def sync_all_later():
    """Everyone, in the background after this transaction; the Email page shows how it's going (SYNC)."""
    from .emails import PostOfficeError
    cache.set(SYNC, {"state": "running", "count": 0, "error": ""}, 60 * 60)

    def job():
        try:
            cache.set(SYNC, {"state": "done", "count": sync_all(), "error": ""}, 60 * 60)
        except PostOfficeError as e:
            cache.set(SYNC, {"state": "failed", "count": 0, "error": str(e)}, 60 * 60)

    transaction.on_commit(lambda: _background(job))


def later(job, *args):
    """Run `job(*args)` after this transaction, in the background, when Post Office is connected; failures are logged."""
    if connections.connection() is None:
        return

    def run():
        try:
            job(*args)
        except Exception:
            logger.warning("Couldn't update Post Office (%s)", job.__name__, exc_info=True)

    transaction.on_commit(lambda: _background(run))
