"""
Sending Pavilion's email through listmonk's transactional API (https://listmonk.app/docs/apis/transactional/).

Each email (misc_tools/emails.py) has a listmonk template per language the store has on, put there from the admin's
Email page (misc_tools/listmonk.py: install) and kept in misc_tools.models.EmailTemplate. `send` picks the template
in the recipient's language: the one given, else their account's (users.Preference), else the language of the
page that sent it, falling back to the store's default and then any. Data is available in templates as
{{ .Tx.Data.<key> }}; "store" (the store's name) is always there.

Post Office (Hamlet's messaging app, post_office/emails.py) sends them instead when it's connected and picked on the
Email page (StoreSettings.email_service, Post Office by default); `service()` says which one sends. Without either
connected nothing is sent and the email is logged, so local development works offline. An email turned off on the
Email page isn't sent either.

Marketing emails (misc_tools/emails.py: `campaign`) go out with `send_campaign` instead: a listmonk campaign to the
customers list and the lists picked on the Email page, never the users list.
"""
import logging

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext as _

from . import listmonk
from .emails import BY_KEY
from .listmonk import ListmonkError

logger = logging.getLogger(__name__)
EmailError = ListmonkError  # what callers catch


def enabled(kind) -> bool:
    from .models import EmailSwitch
    entry = BY_KEY[kind]
    if entry.always:
        return True
    switch = EmailSwitch.objects.filter(kind=kind).first()
    return switch.enabled if switch else entry.default_on


def language_for(to, language=None, user=None, fallback=None) -> str:
    """The language to write to `to` in (see the module docstring). `fallback` instead of the page's language, for
    emails staff send to someone Pavilion doesn't know (their language isn't the staff member's)."""
    from django.contrib.auth.models import User

    from users.models import enabled_language, language_of
    if enabled_language(language):
        return enabled_language(language)
    if user is None and to:
        user = User.objects.filter(email__iexact=to).select_related("preference").first()
    if user is not None and getattr(getattr(user, "preference", None), "language", ""):
        return language_of(user)
    return enabled_language(fallback or translation.get_language()) or settings.LANGUAGE_CODE


def template_for(kind, lang):
    from .models import EmailTemplate
    rows = dict(EmailTemplate.objects.filter(kind=kind).values_list("language", "template_id"))
    return rows.get(lang) or rows.get(settings.LANGUAGE_CODE) or next(iter(rows.values()), None)


def service(store=None) -> str | None:
    """Which service sends Pavilion's email: "post_office" or "listmonk", the one picked on the Email page if it's
    connected, else whichever is; None when neither is."""
    from admin_portal.models import StoreSettings
    from post_office import connections as post_office
    store = store or StoreSettings.load()
    connected = [name for name, ok in (("post_office", post_office.connection() is not None),
                                       ("listmonk", listmonk.is_configured())) if ok]
    if store.email_service in connected:
        return store.email_service
    return connected[0] if connected else None


def not_sent() -> str:
    """Why `send` answered False, for the person who asked for the email."""
    if service() is None:
        return _("Email isn’t set up yet (connect Post Office or listmonk on the Email page), so nothing was sent.")
    return _("That email is turned off on the Email page, so nothing was sent.")


def failed(error) -> str:
    """`send` raised `error`: what to tell the person, naming the service that sends (not always listmonk)."""
    return _("%(service)s couldn’t send the email: %(error)s") % {
        "service": {"post_office": "Post Office", "listmonk": "listmonk"}.get(service(), _("Email")), "error": error}


def send(kind, to, data, language=None, user=None, fallback=None):
    """
    Send one email of `kind` to the address `to`. Returns True when Post Office or listmonk took it, False when it
    wasn't sent (neither is connected, or the email is turned off). Raises EmailError when the service refuses or
    can't be reached. `language` or `user` say who it's for (see language_for).
    """
    if kind not in BY_KEY:
        raise ValueError(f"Unknown email kind: {kind}")
    from admin_portal.models import StoreSettings
    store = StoreSettings.load()
    data = {"store": store.name, **data}
    via = service(store)
    if via is None:
        logger.info("Email not sent (neither Post Office nor listmonk is connected): %s to %s with %s", kind, to, data)
        return False
    if not enabled(kind):
        logger.info("Email not sent (turned off on the Email page): %s to %s", kind, to)
        return False
    lang = language_for(to, language, user, fallback)
    if via == "post_office":
        from django.contrib.auth.models import User

        from post_office import emails as post_office
        if user is None and to:
            user = User.objects.filter(email__iexact=to).first()
        post_office.send(kind, to, data, lang, user)
        return True
    template = template_for(kind, lang)
    if template is None:
        listmonk.install(keys=[kind])  # its templates aren't in listmonk yet
        template = template_for(kind, lang)
    if template is None:
        raise EmailError(f"listmonk has no template for {kind}. Install Pavilion’s templates on the Email page.")
    payload = {"subscriber_emails": [to], "subscriber_mode": "fallback",  # also to addresses that aren't subscribers
               "template_id": template, "data": data, "content_type": "html"}
    sender = listmonk.config()["from"]
    if sender:
        payload["from_email"] = sender
    try:
        listmonk.api("POST", "/tx", payload)
    except ListmonkError as e:
        if e.status != 400:
            raise
        listmonk.add_address(to)  # older listmonk only sends to subscribers: make one, then try again
        listmonk.api("POST", "/tx", payload)
    return True


def campaign_lists(kind) -> list:
    """The listmonk lists a marketing email goes to: the customers list, then the ones picked for it (the users list
    never gets campaigns: nobody may unsubscribe from it)."""
    from .models import EmailSwitch
    lists = listmonk.ensure_lists()
    switch = EmailSwitch.objects.filter(kind=kind).first()
    picked = [i for i in (switch.lists if switch else []) if isinstance(i, int)]
    return list(dict.fromkeys([lists["customers"]] + [i for i in picked if i != lists["users"]]))


def send_campaign(kind, name, subject, body):
    """
    Send marketing email `kind` as a listmonk campaign with Pavilion's `body` (listmonk code, every language in it) in
    its template. Returns the campaign's id, or None when it wasn't sent (listmonk isn't connected, or the email is
    turned off). Raises EmailError when listmonk refuses or can't be reached.
    """
    from .models import EmailTemplate
    if not BY_KEY[kind].campaign:
        raise ValueError(f"Not a marketing email: {kind}")
    if not listmonk.is_configured():
        logger.info("Campaign not sent (listmonk isn't connected): %s, %s", kind, name)
        return None
    if not enabled(kind):
        logger.info("Campaign not sent (turned off on the Email page): %s, %s", kind, name)
        return None
    template = template_for(kind, EmailTemplate.ALL)
    if template is None:
        listmonk.install(keys=[kind])
        template = template_for(kind, EmailTemplate.ALL)
    if template is None:
        raise EmailError(f"listmonk has no template for {kind}. Install Pavilion’s templates on the Email page.")
    return listmonk.start_campaign(name, subject, body, template, campaign_lists(kind))
