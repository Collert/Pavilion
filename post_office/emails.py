"""
Sending Pavilion's email through Post Office (its INTEGRATION.md §1 and §2), the other way next to listmonk
(misc_tools/email.py picks which one sends).

Every transactional email in misc_tools/emails.py is a Post Office template keyed `pavilion.<key>`. Its content is the
same Django template listmonk gets (misc_tools/templates/emails/listmonk/<key>.html), rendered once per language that's
on with Jinja instead of Go (`go_stack` in the context makes the {% go %} tag write Jinja) and only the part between
the layout's <!--pv:content--> markers, since Post Office puts it in its own layout. The layout's stylesheet classes
become inline styles, as email needs. Staff can restyle them in Post Office; Pavilion's version stays as "Reset to
default" there.

The definitions are registered (PUT /templates) before sending whenever they changed since the last time (a hash in
the cache, so a deploy re-registers), and again if Post Office says it doesn't know a template.
Each email goes to one of Pavilion's app lists (post_office/people.py): the Team emails and staff invites to the staff
list, the rest to the customers list. Emails people can't turn off (`Kind.always`: confirming an email, password
resets, staff invites) are "essential", so they come even to someone who turned that list's emails off in Post Office.
Marketing emails go out as Post Office campaigns (post_office/campaigns.py).
"""
import hashlib
import json
import logging
import re
import uuid

import requests
from django.conf import settings
from django.core.cache import cache
from django.template.loader import render_to_string
from django.utils import translation

from misc_tools.emails import BY_KEY, KINDS
from misc_tools.listmonk import ListmonkError
from misc_tools.templatetags.listmonk import BraceMapping, JinjaData

from . import connections

logger = logging.getLogger(__name__)
TIMEOUT = 15
PREFIX = "pavilion."

# Example data Post Office shows in its editor ("Sample order"); fields not listed get a sample from their label.
SAMPLES = {
    "name": "Olena", "number": "0142", "when": "Dec 14, 6:40 PM", "link": "https://example.org/link", "store": "",
    "address": "12 Alder Street", "amount": "$9.00", "total": "$42.00", "reason": "Out of stock", "customer": "Olena Kovalenko",
    "title": "Parish lunch", "message": "Looking forward to it.", "note": "Please call when you arrive.",
    "items": [{"qty": 2, "name": "Borscht", "total": "$18.00"}, {"qty": 1, "name": "Varenyky", "total": "$12.00"}],
    "totals": [{"label": "Subtotal", "value": "$30.00"}, {"label": "Tax", "value": "$1.50"}, {"label": "Total", "value": "$31.50"}],
    "changes": ["12 more varenyky", "Pickup at 11:30 instead of 12:00"],
    "shifts": ["Mon, Dec 15 · 9:00 AM – 5:00 PM · Cashier"],
}
LIST_FIELDS = {"items": ("qty", "name", "total"), "totals": ("label", "value"), "changes": (), "shifts": ()}

# The stylesheet of misc_tools/templates/emails/listmonk/_layout.html, as inline styles.
TAG_STYLES = {"h1": "font-size:24px;line-height:1.25;margin:0 0 12px", "p": "margin:0 0 14px",
              "td": "padding:5px 0;border-bottom:1px solid #EEF2EF"}
CLASS_STYLES = {
    "pv-btn": "display:inline-block;padding:12px 22px;border-radius:999px;background:#F4A93B;color:#14261F;font-weight:700;text-decoration:none",
    "pv-box": "padding:12px 14px;border-radius:12px;background:#F1F4F2;margin:0 0 14px",
    "pv-table": "width:100%;border-collapse:collapse;margin:0 0 14px",
    "pv-right": "text-align:right",
    "pv-muted": "color:#5B6A62;font-size:13px",
}
_TAG = re.compile(r"<(h1|p|td|table|a|div|span)(\s[^>]*)?>")
_CLASS = re.compile(r'\sclass="([^"]*)"')


class PostOfficeError(ListmonkError):
    """Post Office refused or couldn't be reached. A ListmonkError, so callers catching misc_tools.email.EmailError
    catch it too. `code` is Post Office's error code."""

    def __init__(self, message, status=None, code=""):
        super().__init__(message, status)
        self.code = code


def _inline(html: str) -> str:
    def one(match):
        tag, attrs = match.group(1), match.group(2) or ""
        styles = [TAG_STYLES[tag]] if tag in TAG_STYLES else []
        found = _CLASS.search(attrs)
        if found:
            styles += [CLASS_STYLES[c] for c in found.group(1).split() if c in CLASS_STYLES]
            attrs = _CLASS.sub("", attrs)
        return f'<{tag}{attrs} style="{";".join(styles)}">' if styles else f"<{tag}{attrs}>"
    return _TAG.sub(one, html)


def _store():
    from admin_portal.models import StoreSettings
    return StoreSettings.load().name


def languages() -> list:
    return [code for code, _name in settings.LANGUAGES]


def render(key, lang) -> dict:
    """Email `key` in `lang` as Post Office content: {"subject", "html"}."""
    kind, store = next(k for k in KINDS if k.key == key), _store()
    with translation.override(lang):
        page = render_to_string(f"emails/listmonk/{key}.html", {"tx": JinjaData(), "store": store, "lang": lang, "go_stack": []})
        subject = str(kind.subject) % BraceMapping(store)
    body = page.split("<!--pv:content-->", 1)[-1].split("<!--pv:/content-->", 1)[0]
    return {"subject": subject, "html": _inline(body.strip())}


def _variables(kind) -> dict:
    out = {}
    for field, label in kind.fields:
        spec = {"label": str(label)}
        if field in LIST_FIELDS:
            spec["list"] = {f: {} for f in LIST_FIELDS[field]}
        sample = SAMPLES.get(field, _store() if field == "store" else str(label))
        spec["sample"] = sample or _store()
        out[field] = spec
    return out


def definitions() -> list:
    """Every email as a Post Office template definition: the transactional ones, then the event campaigns
    (campaigns.py)."""
    out = []
    langs = languages()
    for kind in KINDS:
        if kind.campaign:
            continue
        with translation.override(settings.LANGUAGE_CODE):
            name, fires = str(kind.label), str(kind.when)
        out.append({"key": PREFIX + kind.key, "name": name, "fires": fires, "variables": _variables(kind),
                    "essential": kind.always, "content": {lang: {"email": render(kind.key, lang)} for lang in langs}})
    from . import campaigns
    return out + campaigns.definitions()


def call(method, path, payload=None):
    """Post Office's API with the building key. Returns the answer's JSON. Raises PostOfficeError."""
    found = connections.current()
    if found is None:
        raise PostOfficeError("Pavilion isn’t connected to Post Office.")
    api_url, key = found
    try:
        response = requests.request(method, api_url.rstrip("/") + "/" + path.lstrip("/"), json=payload, timeout=TIMEOUT,
                                    headers={"Authorization": f"Bearer {key}", "User-Agent": "Pavilion"})
    except requests.RequestException as e:
        raise PostOfficeError(f"Couldn’t reach Post Office: {e}") from e
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code >= 400:
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, dict) else {}
        raise PostOfficeError(error.get("message") or f"Post Office answered {response.status_code}.",
                              response.status_code, error.get("code", ""))
    return data


def register(force=False) -> dict | None:
    """Put Pavilion's templates in Post Office if they changed since last time (or `force`). Returns its answer
    ({"created", "updated", "kept"}), or None when nothing needed sending."""
    found = connections.connection()
    if found is None:
        return None
    defs = definitions()
    digest = hashlib.sha256(json.dumps(defs, sort_keys=True, default=str).encode()).hexdigest()
    key = f"post_office:templates:{found.pk}"
    if not force and cache.get(key) == digest:
        return None
    answer = call("PUT", "templates", {"templates": defs})
    cache.set(key, digest, None)
    return answer


def list_for(kind) -> str:
    """The app list an email belongs to: the team's emails go to the staff list, the rest to the customers list."""
    from .people import CUSTOMERS, STAFF
    return STAFF if kind == "staff_invite" or BY_KEY[kind].group == "team" else CUSTOMERS


def send(kind, to, data, language, user=None) -> dict:
    """Send email `kind` to `to` through Post Office. Raises PostOfficeError."""
    from .people import ensure_lists
    register()
    ensure_lists()
    recipient = {"email": to, "language": language}
    if user is not None:
        recipient["external_id"] = f"user_{user.pk}"
        if user.first_name:
            recipient["first_name"] = user.first_name
    payload = {"template": PREFIX + kind, "list": list_for(kind), "to": recipient, "data": data,
               "idempotency_key": uuid.uuid4().hex}
    try:
        return call("POST", "messages", payload)
    except PostOfficeError as e:
        if e.code == "unknown_template":
            register(force=True)  # someone removed it in Post Office, or the cache was wrong
        elif e.code == "unknown_list":
            ensure_lists(force=True)
        else:
            raise
        return call("POST", "messages", payload)
