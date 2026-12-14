"""
Marketing emails through Post Office (its INTEGRATION.md §2b): saving a new event on the admin's Events page sends
event_open or event_closed (misc_tools/emails.py, the Events group) as a Post Office campaign to the newsletter list
picked on the Email page (post_office/people.py), sent straight away. Pavilion writes it in every language that's on
from the same content listmonk's campaign uses (misc_tools/templates/emails/listmonk/event_content.html), one language
at a time; Post Office adds its layout, the unsubscribe footer and click counts, and gives each reader their language.
"""
import logging

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import translation

from misc_tools.email_templates import LOOKS
from misc_tools.emails import BY_KEY

from . import people
from .emails import call

logger = logging.getLogger(__name__)


def _no_code(text) -> str:
    """Post Office reads {{ }} and {% %} as its own code and {name} in subjects as a field; customer text has neither."""
    return (text or "").replace("{", "&#123;").replace("}", "&#125;")


def content(event, base) -> dict:
    """The event's email in every language that's on: {"<lang>": {"email": {"subject", "html"}}}."""
    from admin_portal.models import StoreSettings
    from events.announce import details, kind_of
    kind, store = kind_of(event), StoreSettings.load().name
    e = details(event)
    out = {}
    for lang, _name in settings.LANGUAGES:
        with translation.override(lang):
            html = render_to_string("emails/listmonk/event_content.html", {"e": e, "look": LOOKS[kind], "langs": [lang], "base": base})
            subject = str(BY_KEY[kind].subject) % {"title": e["title"], "store": store}
        out[lang] = {"email": {"subject": subject.replace("{", "(").replace("}", ")"),
                               "html": _no_code(html.replace("@TrackLink", "")).strip()}}
    return out


def announce(event, base, name):
    """Start the campaign for `event`. Returns Post Office's answer, or None when there's no newsletter list to send
    it to. Raises PostOfficeError."""
    news = people.news_list()
    if not news:
        logger.info("Event email not sent: no Post Office newsletter list is picked on the Email page (%s)", name)
        return None
    return call("POST", "campaigns", {"name": name[:200], "lists": [news], "content": content(event, base), "send": "now",
                                      "idempotency_key": f"pavilion-event-{event.pk}-{event.start_date.isoformat()}"})
