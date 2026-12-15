"""
Telling customers about a new event by email (the Email page's Events group, misc_tools/emails.py): saving a new event
on the admin's Events page that hasn't ended sends a Post Office campaign to the newsletter list (post_office/
campaigns.py) when Post Office sends Pavilion's email, else a listmonk campaign, event_open for extra hours and event_closed
for a closure, to the customers list and the lists picked for that email (misc_tools.email.send_campaign). Pavilion
writes the campaign's content and subject in every language that's on (listmonk picks each subscriber's), from
misc_tools/templates/emails/listmonk/event_content.html. It's sent after the save commits, in the background.
"""
import datetime
import logging

from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext

from misc_tools import email, listmonk
from misc_tools.email_templates import LOOKS, campaign_languages
from misc_tools.emails import BY_KEY
from misc_tools.templatetags.listmonk import by_language

from .hours import text as clock
from .models import Event, StoreHours

logger = logging.getLogger(__name__)


def kind_of(event) -> str:
    return "event_open" if event.kind == Event.OPEN else "event_closed"


def plain(text) -> str:
    """Customer-facing text that listmonk mustn't read as its own code."""
    return (text or "").replace("{{", "{ {").replace("}}", "} }").strip()


def details(event) -> dict:
    from admin_portal.store_info import full_address
    all_day = event.kind == Event.CLOSED and event.all_day
    everything = event.closes_everything()
    return {
        "open": event.kind == Event.OPEN, "title": plain(event.title), "desc": plain(event.description),
        "start": event.start_date, "end": event.end_date, "multi": event.end_date != event.start_date,
        "all_day": all_day, "times": "" if all_day else f"{clock(event.opens)} – {clock(event.closes)}",
        "channels": [key for key, on in (("dine", event.dine_in), ("pickup", event.pickup), ("delivery", event.delivery)) if on],
        "everything": everything, "back": event.end_date + datetime.timedelta(days=1) if all_day and everything else None,
        "ahead": event.kind == Event.CLOSED and StoreHours.load().ahead,
        "place": plain(event.location_title), "address": plain(event.location_address) or full_address(),
    }


def campaign(event, base) -> dict:
    """{"kind", "name", "subject", "body"}: the campaign for `event`; `base` is the site's address (https://host)."""
    from admin_portal.models import StoreSettings
    kind, store, langs = kind_of(event), StoreSettings.load().name, campaign_languages()
    e = details(event)
    body = render_to_string("emails/listmonk/event_content.html", {"e": e, "look": LOOKS[kind], "langs": langs, "base": base})

    def subject(lang):
        with translation.override(lang):
            return str(BY_KEY[kind].subject) % {"title": e["title"], "store": store}
    with translation.override(langs[-1]):
        name = name_of(event)
    return {"kind": kind, "title": e["title"], "name": name, "subject": by_language(subject, langs), "body": body}


def name_of(event) -> str:
    """The campaign's name, as the team sees it in listmonk or Post Office."""
    return gettext("Event: %(title)s (%(day)s)") % {"title": plain(event.title), "day": event.start_date.isoformat()}


def announce_later(events, request):
    """After this transaction, in the background: a campaign for each new event that hasn't ended, through whichever
    service sends Pavilion's email (Post Office: post_office/campaigns.py; listmonk: send_campaign)."""
    via = email.service()
    if via is None:
        return []
    today = timezone.localdate()
    base = request.build_absolute_uri("/").rstrip("/")
    fresh = [e for e in events if e.end_date >= today and email.enabled(kind_of(e))]
    if via == "post_office":
        jobs = [{"event": e, "name": name_of(e), "title": plain(e.title)} for e in fresh]
    else:
        jobs = [campaign(e, base) for e in fresh]

    def job():
        from post_office import campaigns as post_office
        for c in jobs:
            try:
                if via == "post_office":
                    post_office.announce(c["event"], base, c["name"])
                else:
                    email.send_campaign(c["kind"], c["name"], c["subject"], c["body"])
            except listmonk.ListmonkError:  # PostOfficeError is one too
                logger.warning("Couldn't send the email about %s", c["name"], exc_info=True)

    if jobs:
        from django.db import transaction
        transaction.on_commit(lambda: listmonk._background(job))
    return jobs


def notify_later(events) -> int:
    """Push "Event updates" (push/kinds.py) about each new event that hasn't ended to the store devices with News and
    offers on (not while Post Office sends event campaigns, which carry the notification), after this transaction and in the background. Returns how many events it's about."""
    from django.urls import reverse
    from django.utils.formats import date_format
    from push import kinds, send
    from push.models import PushSubscription
    if not kinds.enabled("event_updates"):
        return 0
    from misc_tools.email import service
    from post_office.people import news_list
    if service() == "post_office" and news_list():
        return 0  # the event's campaign to the marketing list carries the notification (post_office/campaigns.py)
    today = timezone.localdate()
    fresh = [e for e in events if e.end_date >= today]
    from post_office.push import NEWS, holding_back
    subs = list(PushSubscription.objects.filter(app=PushSubscription.STORE, news_updates=True)
                .exclude(user_id__in=holding_back(NEWS)))
    if not fresh or not subs:
        return 0
    from online_store.app import _icon_url
    icon = _icon_url()
    for event in fresh:
        def build(event=event):
            day = date_format(event.start_date, "l, F j")
            if event.end_date != event.start_date:
                day = f"{day} – {date_format(event.end_date, 'l, F j')}"
            if event.kind == Event.OPEN:
                body = f"{day} · {clock(event.opens)} – {clock(event.closes)}"
            elif event.all_day:
                body = gettext("Closed %(day)s") % {"day": day}
            else:
                body = gettext("Closed %(day)s, %(from)s – %(to)s") % {"day": day, "from": clock(event.opens), "to": clock(event.closes)}
            return {"title": event.title, "body": body, "url": reverse("store_home"), "tag": f"event-{event.pk}", "icon": icon}
        send.notify(subs, build)
    return len(fresh)
