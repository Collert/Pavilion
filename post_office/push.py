"""
Push notifications from Post Office campaigns (Post Office's INTEGRATION.md §4). Post Office never talks to phones:
Pavilion offers it one push channel, "News and offers" (`AUDIENCE`), and delivers what Post Office sends to it.
Push is a channel, not a list: it rides on the marketing list (people.news_list(), the one picked on the Email page),
next to email, so a campaign to that list reaches people's devices too.

- `register()` sets the channel up with the building key (`PUT push-apps/news` naming the marketing list, with
  `ensure_lists` and again when the Email page picks another list, which moves its members there) and keeps the
  secret Post Office answers, encrypted on the connection. Without a marketing list there's nothing to ride on.
- A signed-in customer is a member while News and offers is on in their account (`Customer.newsletter`, the one
  marketing switch) and they have a store device; `sync_member` tells Post Office (`PUT`/`DELETE
  push-apps/news/members/user_<pk>`), from `people.sync_user` and when a device changes (push/models.py signals).
  Guests' devices aren't anyone's, so they get no campaigns.
- `receive` is the delivery endpoint (`POST /post-office/v1/push`): a signed batch of {external_id, title, body,
  url}; each goes to that person's store devices, in the background. The admin's "News campaigns" switch
  (push/kinds.py `campaigns`) turns it off.

Order and event updates never go through Post Office: Pavilion sends them itself (push/send.py).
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

AUDIENCE = "news"
LABEL = "News and offers"
ENDPOINT = "/post-office/v1/push"
SEEN = "post_office:push:{}"  # cache: a batch already taken, its answer (two days)


def register(force=False):
    """Set up (or update) Pavilion's push channel in Post Office and keep its secret. Raises PostOfficeError."""
    from payments import secrets

    from .emails import call
    from .people import news_list
    found = connections.connection()
    news = news_list()
    if found is None or not news or (found.push_secret and not force):
        return
    answer = call("PUT", f"push-apps/{AUDIENCE}", {"label": LABEL, "endpoint": ENDPOINT, "list": news})
    secret = str(answer.get("secret") or "")
    if secret:
        type(found).objects.filter(pk=found.pk).update(push_secret=secrets.encrypt(secret))


def _secret() -> str:
    from payments import secrets
    found = connections.connection()
    return secrets.decrypt(found.push_secret) if found and found.push_secret else ""


def devices(user_id):
    """A person's store devices, while News and offers is on in their account."""
    from push.models import PushSubscription
    return PushSubscription.objects.filter(user_id=user_id, app=PushSubscription.STORE, user__customer_profile__newsletter=True)


def sync_member(user):
    """Tell Post Office whether this person takes News and offers on a device. Raises PostOfficeError."""
    from .emails import call
    from .people import _member, external_id
    found = connections.connection()
    if found is None:
        return
    register()
    found.refresh_from_db()
    if not found.push_secret:  # no marketing list yet: no channel to be a member of
        return
    ident = external_id(user)
    if user.is_active and user.email and devices(user.pk).exists():
        call("PUT", f"push-apps/{AUDIENCE}/members/{ident}", _member(user))
    else:
        call("DELETE", f"push-apps/{AUDIENCE}/members/{ident}")


def _user_id(external_id):
    prefix, _sep, pk = str(external_id or "").partition("_")
    return int(pk) if prefix == "user" and pk.isdigit() else None


@csrf_exempt
@require_POST
def receive(request):
    """A batch of notifications from a Post Office campaign. Answers who Pavilion took and who it couldn't serve."""
    from push import kinds, send
    secret = _secret()
    if not secret:
        return JsonResponse({"error": "Push isn't set up with Post Office."}, status=403)
    expected = "sha256=" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("X-PostOffice-Signature", "")):
        return JsonResponse({"error": "The signature doesn't match."}, status=401)
    try:
        payload = json.loads(request.body)
        messages = payload.get("messages") or []
        key = str(payload.get("idempotency_key") or "")[:200]
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Expected JSON."}, status=400)
    if not isinstance(messages, list) or payload.get("audience") != AUDIENCE:
        return JsonResponse({"error": "Unknown audience or no messages list."}, status=400)
    if key:
        seen = cache.get(SEEN.format(key))
        if seen is not None:
            return JsonResponse(seen)  # the same batch again: nobody is notified twice
    accepted, rejected, jobs = [], [], []
    on = kinds.enabled("campaigns")
    for item in messages[:500]:
        ident = str((item or {}).get("external_id") or "") if isinstance(item, dict) else ""
        user_id = _user_id(ident)
        subs = list(devices(user_id)) if on and user_id else []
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
