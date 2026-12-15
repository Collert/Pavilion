"""
Push notifications with Post Office (Post Office's INTEGRATION.md §4). Post Office never talks to phones: Pavilion
offers it two push channels and delivers what it sends to them. Push is a channel of a list, not a list of its own:

- "News and offers" (`NEWS`) rides on the marketing list (people.news_list(), picked on the Email page), so a campaign
  to it reaches people's devices too. Without a marketing list there's no channel.
- "Orders and account" (`UPDATES`) rides on the orders-and-account list (people.CUSTOMERS). Pavilion sends those
  notifications itself (online_store/order_push.py); the channel is there so the person's push box on that list in
  Post Office is a real switch for them. New events reach devices as part of the event campaign to the marketing list.

Two switches decide whether a notification rings. Which devices: each store device's own switches on the account's
Notifications page (`order_updates`, `news_updates`). Whether at all: the person's push box for that list in Post
Office, theirs alone. So:

- `register()` sets both channels up with the building key (`PUT push-apps/<audience>` naming the list, with
  `ensure_lists` and again when another marketing list is picked) and keeps their secrets, encrypted on the
  connection as JSON by audience.
- `sync_member` tells Post Office whether the person has a device for each (`PUT`/`DELETE
  push-apps/<audience>/members/user_<pk>`), from `people.sync_user` and the PushSubscription signals. Post Office
  answers where their push box stands, kept as a `PushChoice`. Guests' devices aren't anyone's: they get no
  campaigns, and their order notifications don't depend on Post Office.
- `receive` (`POST /post-office/v1/push`, signed with that channel's secret) takes deliveries (a batch of
  {external_id, title, body, url}, each sent to that person's devices for the channel, in the background) and
  `"type": "preferences"` posts, their push box changed, kept as a `PushChoice`. `holding_back` lists who said no,
  and Pavilion's own order and event notifications skip their devices. The admin's "News campaigns" switch
  (push/kinds.py `campaigns`) turns campaign deliveries off.
"""
import hashlib
import hmac
import json
import logging

from django.core.cache import cache
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import connections

logger = logging.getLogger(__name__)

NEWS, UPDATES = "news", "updates"
AUDIENCE = NEWS  # the name people.forget uses
LABELS = {NEWS: "News and offers", UPDATES: "Orders and account"}
ENDPOINT = "/post-office/v1/push"
SEEN = "post_office:push:{}"  # cache: a batch already taken, its answer (two days)


def _lists() -> dict:
    """The list each channel rides on now ({} while there's nothing to ride on)."""
    from .people import CUSTOMERS, news_list
    out = {UPDATES: CUSTOMERS}
    if news_list():
        out[NEWS] = news_list()
    return out


def _secrets(found=None) -> dict:
    """{audience: secret}. A connection made before there were two channels kept one secret, News and offers'."""
    from payments import secrets
    found = found or connections.connection()
    if not found or not found.push_secret:
        return {}
    raw = secrets.decrypt(found.push_secret)
    try:
        value = json.loads(raw)
    except ValueError:
        return {NEWS: raw}
    return value if isinstance(value, dict) else {}


def register(force=False):
    """Set up (or update) Pavilion's push channels in Post Office and keep their secrets. Raises PostOfficeError."""
    from payments import secrets

    from .emails import call
    found = connections.connection()
    if found is None:
        return
    have = _secrets(found)
    wanted = _lists()
    if not force and set(wanted) <= set(have):
        return
    new = set(wanted) - set(have)
    for audience, slug in wanted.items():
        answer = call("PUT", f"push-apps/{audience}", {"label": LABELS[audience], "endpoint": ENDPOINT, "list": slug})
        if answer.get("secret"):
            have[audience] = str(answer["secret"])
    type(found).objects.filter(pk=found.pk).update(push_secret=secrets.encrypt(json.dumps(have)))
    if new:  # a channel that's new here: everyone who already has a device joins it
        from django.contrib.auth.models import User

        from push.models import PushSubscription

        from .people import later
        for user in User.objects.filter(push_subscriptions__app=PushSubscription.STORE, is_active=True).distinct():
            later(sync_member, user)


def devices(user_id, audience=NEWS):
    """A person's store devices for a channel: the ones with that switch on (News and offers, or Orders and account)."""
    from push.models import PushSubscription
    mine = PushSubscription.objects.filter(user_id=user_id, app=PushSubscription.STORE)
    return mine.filter(news_updates=True) if audience == NEWS else mine.filter(order_updates=True)


def keep_choice(user_id, audience, state):
    from .models import PushChoice
    if state in ("on", "off") and audience in LABELS:
        PushChoice.objects.update_or_create(user_id=user_id, audience=audience, defaults={"on": state == "on"})


def holding_back(audience):
    """The people who unticked this channel's push box in Post Office (a values queryset of user ids). Nobody while
    Post Office isn't connected."""
    from .models import PushChoice
    if connections.connection() is None:
        return PushChoice.objects.none().values("user_id")
    return PushChoice.objects.filter(audience=audience, on=False).values("user_id")


def choices(user) -> dict:
    """{audience: on} for the account's Notifications page, while Post Office is connected."""
    from .models import PushChoice
    if connections.connection() is None:
        return {}
    return dict(PushChoice.objects.filter(user=user).values_list("audience", "on"))


def sync_member(user):
    """Tell Post Office whether this person has a device for each channel, and keep where their push box stands.
    Raises PostOfficeError."""
    from .emails import call
    from .people import _member, external_id
    if connections.connection() is None:
        return
    register()
    ident = external_id(user)
    for audience in _secrets():
        if user.is_active and user.email and devices(user.pk, audience).exists():
            answer = call("PUT", f"push-apps/{audience}/members/{ident}", _member(user))
            keep_choice(user.pk, audience, answer.get("push"))
        else:
            call("DELETE", f"push-apps/{audience}/members/{ident}")


def _user_id(external_id):
    prefix, _sep, pk = str(external_id or "").partition("_")
    return int(pk) if prefix == "user" and pk.isdigit() else None


def _audience_for(request) -> str | None:
    """Which channel's secret signed this request (None: none of them)."""
    sent = request.headers.get("X-PostOffice-Signature", "")
    for audience, secret in _secrets().items():
        expected = "sha256=" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, sent):
            return audience
    return None


@csrf_exempt
@require_POST
def receive(request):
    """A batch of notifications from a Post Office campaign, or a person's push box changing. Answers who Pavilion
    took and who it couldn't serve."""
    from push import kinds, send
    if not _secrets():
        return JsonResponse({"error": "Push isn't set up with Post Office."}, status=403)
    signed_for = _audience_for(request)
    if signed_for is None:
        return JsonResponse({"error": "The signature doesn't match."}, status=401)
    try:
        payload = json.loads(request.body)
        audience = payload.get("audience")
        key = str(payload.get("idempotency_key") or "")[:200]
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Expected JSON."}, status=400)
    if audience != signed_for:
        return JsonResponse({"error": "Unknown audience."}, status=400)
    if payload.get("type") == "preferences":
        people = payload.get("people") or []
        for row in people[:500] if isinstance(people, list) else []:
            user_id = _user_id((row or {}).get("external_id")) if isinstance(row, dict) else None
            if user_id:
                keep_choice(user_id, audience, row.get("push"))
        return JsonResponse({"ok": True})
    messages = payload.get("messages") or []
    if not isinstance(messages, list):
        return JsonResponse({"error": "No messages list."}, status=400)
    if key:
        seen = cache.get(SEEN.format(key))
        if seen is not None:
            return JsonResponse(seen)  # the same batch again: nobody is notified twice
    accepted, rejected, jobs = [], [], []
    on = kinds.enabled("campaigns")
    for item in messages[:500]:
        ident = str((item or {}).get("external_id") or "") if isinstance(item, dict) else ""
        user_id = _user_id(ident)
        subs = list(devices(user_id, audience)) if on and user_id else []
        if not subs:
            rejected.append(ident)
            continue
        accepted.append(ident)
        built = {"title": str(item.get("title") or "")[:120], "body": str(item.get("body") or "")[:300],
                 "url": str(item.get("url") or "") or reverse("store_home"), "tag": f"po-{key}"[:64]}
        jobs.append((subs, built))
    answer = {"accepted": accepted, "rejected": rejected}
    if key:
        cache.set(SEEN.format(key), answer, 2 * 24 * 3600)
    for subs, built in jobs:
        send.pooled(lambda subs=subs, built=built: send.send_now(subs, lambda: built))
    return JsonResponse(answer)
