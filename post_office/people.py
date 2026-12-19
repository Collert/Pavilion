"""
Pavilion's people in Post Office's lists (Post Office's INTEGRATION.md §3), what listmonk's lists were for:

- "<store> orders and account" (`CUSTOMERS`, an app list): everyone with an account, for receipts, order updates
  and the store's other emails (people turn those off on Post Office's preferences page; essential ones, like
  password resets, still come). Never for marketing.
- "<store> staff" (`STAFF`, an app list): staff, for the Team emails and staff invites.
- The marketing list (`StoreSettings.post_office_news_list`, a campaign list picked or made on the Email page's Post
  Office card, such as "Culinary events" that people also join from a signup form): customers who switched on "News
  and offers" are on it by email (when they did is the consent), and the "News and offers" push channel rides on it
  (push.py), so a campaign to it reaches each person by email, as a notification, or both, as they chose. Event
  announcements go to it (post_office/campaigns.py). Someone already on it is the same person, on it once.

Unticking News and offers in Pavilion takes their email off the marketing list (`leave_news`); a sync only ever adds
(so it never undoes a signup made elsewhere), and the profile page reads the list back (`news_state`), so an
unsubscribe in Post Office shows there.

Everyone is synced in the background after Post Office connects and from the Email page; one person after commit when
their account, staff status, language or News and offers change (users/models.py signals). Nothing here ever raises
into a request.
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
NEWS_WORDING = "Send me news and offers: new menus, events and specials."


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
    key = f"post_office:app_lists:{found.pk}:4"  # 4: named "orders and account"; both push channels
    store = StoreSettings.load().name or "Pavilion"
    if not force and cache.get(key) == store:
        return
    _call("PUT", f"lists/{CUSTOMERS}", {"kind": "app", "name": f"{store} orders and account",
                                       "description": "Receipts, order updates and account emails"})
    _call("PUT", f"lists/{STAFF}", {"kind": "app", "name": f"{store} staff", "description": "The team"})
    from . import push
    from .emails import PostOfficeError
    try:
        push.register(force=True)  # the push channels (push.py): news on the marketing list, orders and account on CUSTOMERS
    except PostOfficeError:
        # The lists are there, which is all an email needs: a push channel Post Office won't take mustn't stop email.
        logger.warning("Couldn't set up the push channels in Post Office; trying again in ten minutes", exc_info=True)
        cache.set(key, store, 600)
        return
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


def wants_news(user) -> bool:
    profile = getattr(user, "customer_profile", None)
    return profile is not None and profile.newsletter


def sync_user(user):
    """Put one person on the lists they belong on now. Raises PostOfficeError."""
    ident = external_id(user)
    if not user.is_active or not user.email:
        forget(user.pk)
        return
    ensure_lists()
    member = _member(user)
    _call("PUT", f"lists/{CUSTOMERS}/members/{ident}", member)
    if user.is_staff:
        _call("PUT", f"lists/{STAFF}/members/{ident}", member)
    else:
        _call("DELETE", f"lists/{STAFF}/members/{ident}")
    news = news_list()
    if news and wants_news(user):  # only a yes is sent here: leave_news sends the no
        _call("PUT", f"lists/{news}/members/{ident}", {**member, "channels": ["email"], "consent": _consent(user)})
    from . import push
    push.sync_member(user)


def forget(user_pk):
    """Someone whose account is gone or switched off: off the store's lists and the marketing list."""
    ident = external_id(user_pk)
    for slug in (CUSTOMERS, STAFF, news_list()):
        if slug:
            _call("DELETE", f"lists/{slug}/members/{ident}")
    from .push import _secrets
    for audience in _secrets():
        _call("DELETE", f"push-apps/{audience}/members/{ident}")


def leave_news(user):
    """They switched News and offers off in Pavilion: their email leaves the marketing list (a Telegram they joined
    with in Post Office stays; their devices stop through push.sync_member)."""
    news = news_list()
    if news:
        _call("DELETE", f"lists/{news}/members/{external_id(user)}?channel=email")


def news_state(user) -> str | None:
    """"on" or "off" for News and offers as the marketing list has it (they may have unsubscribed, or joined, in
    Post Office), or None when it can't say (not connected, no list, not reachable)."""
    news = news_list()
    if connections.connection() is None or not news:
        return None
    try:
        on = (_call("GET", f"lists/{news}/members/{external_id(user)}").get("channels") or {}).get("email") == "on"
    except Exception:  # never let Post Office break the page
        logger.warning("Couldn't ask Post Office about %s's news", user.pk, exc_info=True)
        return None
    return "on" if on else "off"


def offered(force=False) -> list:
    """The campaign lists the Email page offers as the marketing list: [{"slug", "name", "owner", "members"}]. Raises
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
    """A new campaign list for news and offers, named `name`. Returns its slug. Raises PostOfficeError."""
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
