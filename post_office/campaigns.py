"""
Marketing emails through Post Office (its INTEGRATION.md §2b). Pavilion registers its two event emails as Post Office
campaign templates, pavilion.event_open and pavilion.event_closed (definitions(): blocks in every language that's on,
registered with the transactional emails by emails.register), so staff restyle them in Post Office's visual editor.
Saving a new event on the admin's Events page starts a campaign from the right one (announce), to the marketing list
picked on the Email page (people.py), sent straight away by email and as a notification (the template has a short
notification too). The event goes as the campaign's data: its title, description,
place and link as they are, and its dates and words in each language under "by_language", so each reader gets theirs.
"""
import datetime
import logging

from django.conf import settings
from django.urls import reverse
from django.utils import dateformat, translation
from django.utils.translation import gettext

from misc_tools.emails import BY_KEY

from . import people
from .emails import PREFIX, call

logger = logging.getLogger(__name__)
KINDS = ("event_open", "event_closed")


def _variables(kind) -> dict:
    """What each placeholder is, with an example, for Post Office's editor."""
    out = {
        "title": {"label": gettext("Event name"), "sample": gettext("Choir night")},
        "date": {"label": gettext("Date"), "sample": "Saturday, December 20"},
        "times": {"label": gettext("Hours"), "sample": "5:00 PM – 9:00 PM"},
        "description": {"label": gettext("Description"), "sample": gettext("Carols, tea and the bakery's poppy seed roll.")},
        "month": {"label": gettext("Month"), "sample": dateformat.format(datetime.date(2026, 12, 20), "M")},
        "day": {"label": gettext("Day of the month"), "sample": "20"},
        "channels": {"label": gettext("Dine-in, pickup or delivery"), "sample": gettext("Dine-in") + ", " + gettext("Pickup")},
        "chips": {"label": gettext("Dine-in, pickup or delivery, one a line"),
                  "sample": "✓ " + gettext("Dine-in") + "\n✓ " + gettext("Pickup")},
        "link": {"label": gettext("Link to the store"), "sample": "https://example.org/store/"},
    }
    if kind == "event_open":
        out["where"] = {"label": gettext("Where"), "sample": "Parish hall\n12 Alder Street"}
    else:
        out["affected"] = {"label": gettext("What’s closed"), "sample": gettext("What’s closed")}
        out["note"] = {"label": gettext("Note"), "sample": gettext("Everything else runs as usual.")}
    return out


def _blocks(kind, store) -> list:
    """The email as Post Office blocks, written in the active language: the look of listmonk's event emails
    (misc_tools/email_templates.py LOOKS), a banner over the event's title, date, what's open or closed and a button."""
    from misc_tools.email_templates import LOOKS
    look = LOOKS[kind]
    if kind == "event_open":
        banner = {"eyebrow": "✦ " + gettext("Extra hours"), "title": gettext("Come by, we’re open for something special"),
                  "text": gettext("%(store)s is opening its doors for an event. Here’s everything you need to know.")
                  % {"store": store}}
    else:
        banner = {"eyebrow": gettext("Change of hours"), "title": gettext("We’re closed for a little while"),
                  "text": gettext("A heads-up from %(store)s, so you can plan ahead and don’t make the trip for nothing.")
                  % {"store": store}}
    blocks = [
        {"type": "banner", **banner, "color": look["hero"], "accent": look["accent"], "font": "serif"},
        {"type": "heading", "text": "{title}", "font": "serif"},
        {"type": "date", "month": "{month}", "day": "{day}", "title": "{date}", "text": "{times}", "color": look["accent"]},
        {"type": "text", "text": "{description}", "when": "description"},
    ]
    if kind == "event_open":
        blocks += [
            {"type": "chips", "label": gettext("Open for"), "items": "{chips}", "color": look["soft"]},
            {"type": "card", "title": gettext("Where"), "text": "{where}", "when": "where", "color": look["soft"]},
            {"type": "button", "text": gettext("See the menu") + " →", "href": "{link}", "color": look["accent"]},
        ]
    else:
        blocks += [
            {"type": "chips", "label": "{affected}", "items": "{chips}", "color": look["soft"]},
            {"type": "card", "title": "", "text": "{note}", "when": "note", "color": look["soft"]},
            {"type": "button", "text": gettext("See our hours") + " →", "href": "{link}", "color": look["hero"]},
        ]
    return blocks


def _notification(kind) -> dict:
    """The short form, for News and offers on people's phones (and Telegram), in the active language."""
    if kind == "event_open":
        return {"text": gettext("*{title}*: we’re open {date}, {times}."), "button_label": gettext("See the menu"),
                "button_url": "{link}"}
    return {"text": gettext("*{title}*: we’re closed {date}, {times}."), "button_label": gettext("See our hours"),
            "button_url": "{link}"}


def definitions() -> list:
    """The two event emails as Post Office campaign templates."""
    from .emails import _store, languages
    out = []
    for kind in KINDS:
        email = BY_KEY[kind]
        content = {}
        for lang in languages():
            with translation.override(lang):
                subject = str(email.subject) % {"title": "{title}", "store": _store()}
                content[lang] = {"email": {"subject": subject, "blocks": _blocks(kind, _store())},
                                 "notification": _notification(kind)}
        with translation.override(settings.LANGUAGE_CODE):
            out.append({"key": PREFIX + kind, "kind": "campaign", "name": str(email.label), "fires": str(email.when),
                        "variables": _variables(kind), "content": content})
    return out


def _bold(text) -> str:
    return text.replace("<strong>", "*").replace("</strong>", "*")


def _in_language(e) -> dict:
    """The event's words and dates in the active language (the same sentences as listmonk's event email)."""
    from misc_tools.templatetags.listmonk import long_day, short_day
    names = {"dine": gettext("Dine-in"), "pickup": gettext("Pickup"), "delivery": gettext("Delivery")}
    if e["multi"]:
        date = f"{short_day(e['start'])} – {short_day(e['end'])}"
    else:
        date = long_day(e["start"])
    if e["all_day"]:
        times = gettext("Closed all day, every day") if e["multi"] else gettext("Closed all day")
    elif e["multi"]:
        times = gettext("%(times)s, each day") % {"times": e["times"]}
    else:
        times = e["times"]
    mark = "✓ " if e["open"] else "✕ "
    out = {"date": str(date), "times": times, "month": dateformat.format(e["start"], "M"),
           "channels": ", ".join(names[k] for k in e["channels"]),
           "chips": "\n".join(mark + names[k] for k in e["channels"])}
    if not e["open"]:
        out["affected"] = gettext("What’s closed") if e["everything"] else gettext("What’s paused")
        if e["back"]:
            note = _bold(gettext("We’re back to our usual hours on <strong>%(day)s</strong>.") % {"day": long_day(e["back"])})
        elif e["everything"]:
            note = gettext("Outside those hours we’re open as usual.")
        else:
            note = gettext("Everything else runs as usual.")
        if e["ahead"]:
            note += " " + gettext("You can still order ahead online for when we’re open.")
        out["note"] = note
    return out


def data(event, base) -> dict:
    """The campaign's data: the event's own words as they are, dates and words in every language that's on."""
    from events.announce import details
    e = details(event)
    by_language = {}
    for lang, _name in settings.LANGUAGES:
        with translation.override(lang):
            by_language[lang] = _in_language(e)
    where = "\n".join(part for part in (e["place"], e["address"]) if part) if e["open"] else ""
    return {"title": e["title"], "description": e["desc"], "where": where, "day": str(e["start"].day),
            "link": base + reverse("menu" if e["open"] else "store_home"), "by_language": by_language}


def announce(event, base, name):
    """Start the campaign for `event` on the marketing list picked on the Email page: each person gets it by email,
    as a notification on their devices, or both, as they chose. Returns Post Office's answer (None without a
    marketing list). Raises PostOfficeError."""
    from events.announce import kind_of
    news = people.news_list()
    if not news:  # no marketing list picked on the Email page: nobody to send it to
        logger.warning("No marketing list in Post Office, so %s wasn't sent", name)
        return None
    lists = [news]
    return call("POST", "campaigns", {"template": PREFIX + kind_of(event), "name": name[:200], "lists": lists,
                                      "channels": ["email", "push"],
                                      "data": data(event, base), "send": "now",
                                      "idempotency_key": f"pavilion-event-{event.pk}-{event.start_date.isoformat()}"})
