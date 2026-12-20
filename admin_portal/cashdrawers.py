"""
Cash drawers (Settings): the physical things that hold the store's cash between shifts (pos_server.CashBox): a
till, a cash box with a key, even an envelope. They belong to no register: whoever opens a drawer on a register
picks one, or a temporary drawer. One form with Save, like Roles: the list, and the picked drawer's name, what it
usually opens with (optional; suggested as what to leave in it when a deposit is made) and what is in it now
(optional; Pavilion keeps it up to date from the counts and deposits, and people still count it when they open it).
Archiving takes a drawer off the register's list; its counts stay.

    request.session["admin_cash_drawers"] = {"rows": [{"id": 3 or "n1", "name", "standard": "200.00", "amount": "",
                                                       "was": ""}], "sel": id, "gone": [ids]}

Counts and deposits change what is in a drawer while this page is open, so `amount` is only written when it was
changed here: `was` is the saved amount the draft started from (an untouched one follows the drawer), and the form
posts the amount it showed (`amount_was`) so a stale page never puts an old amount back.
"""
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _, ngettext

from pos_server.cash import money_text
from pos_server.models import CashBox, CashDrawerSession

KEY = "admin_cash_drawers"
MAX_AMOUNT = Decimal("99999.99")


def _text(amount) -> str:
    return "" if amount is None else f"{amount:.2f}"


def _amount(text):
    """The Decimal of an amount typed in ("" = None). Raises ValueError."""
    text = (text or "").strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        value = Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ValueError(text)
    if not value.is_finite() or value < 0 or value > MAX_AMOUNT:
        raise ValueError(text)
    return value


def saved() -> list:
    return [{"id": b.id, "name": b.name, "standard": _text(b.standard_amount), "amount": _text(b.amount), "was": _text(b.amount)}
            for b in CashBox.objects.filter(archived=False)]


def state(session) -> dict:
    st = session.get(KEY)
    if not st:
        rows = saved()
        st = {"rows": rows, "sel": rows[0]["id"] if rows else None, "gone": []}
    else:  # amounts nobody touched here follow the drawers
        now = {r["id"]: r["amount"] for r in saved()}
        for r in st["rows"]:
            if r["id"] in now and r["amount"] == r["was"]:
                r["amount"] = r["was"] = now[r["id"]]
    return st


def selected(st):
    return next((r for r in st["rows"] if str(r["id"]) == str(st["sel"])), st["rows"][0] if st["rows"] else None)


def take_post(st, post):
    e = selected(st)
    if not e or post.get("editing") != str(e["id"]):
        return
    if "name" in post:
        e["name"] = post.get("name", "").strip()[:40]
    if "standard" in post:
        e["standard"] = post.get("standard", "").strip()[:12]
    if "amount" in post and post.get("amount", "").strip() != post.get("amount_was", "").strip():  # changed on this page
        e["amount"] = post.get("amount", "").strip()[:12]


def open_ids() -> set:
    return set(CashDrawerSession.objects.filter(closed_at__isnull=True, box__isnull=False).values_list("box_id", flat=True))


def apply_op(st, op) -> str:
    e = selected(st)
    name, _sep, arg = op.partition(":")
    if name == "pick":
        found = next((r for r in st["rows"] if str(r["id"]) == arg), None)
        if found:
            st["sel"] = found["id"]
    elif name == "new":
        new_id = f"n{timezone.now().strftime('%H%M%S%f')}"
        st["rows"].append({"id": new_id, "name": _("New cash drawer"), "standard": "", "amount": "", "was": ""})
        st["sel"] = new_id
    elif e and name == "archive":
        if e["id"] in open_ids():
            return _("%(name)s is open on a register. Close it there first.") % {"name": e["name"]}
        st["rows"] = [r for r in st["rows"] if r is not e]
        if isinstance(e["id"], int):
            st["gone"].append(e["id"])
        st["sel"] = st["rows"][0]["id"] if st["rows"] else None
        return _("%(name)s archived. Save to keep it.") % {"name": e["name"] or _("Cash drawer")}
    return ""


def problems(st) -> dict:
    out = {}
    names = [r["name"].lower() for r in st["rows"]]
    for r in st["rows"]:
        if not r["name"]:
            out[str(r["id"])] = _("Give the cash drawer a name.")
        elif names.count(r["name"].lower()) > 1:
            out[str(r["id"])] = _("Another cash drawer already has this name.")
        else:
            try:
                _amount(r["standard"])
                _amount(r["amount"])
            except ValueError:
                out[str(r["id"])] = _("Amounts are dollars and cents, like 200.00.")
    return out


def is_dirty(st) -> bool:
    return bool(st["gone"]) or st["rows"] != saved()


@transaction.atomic
def save(st):
    for position, r in enumerate(st["rows"]):
        fields = {"name": r["name"], "standard_amount": _amount(r["standard"]), "position": position}
        if r["amount"] != r["was"]:  # only when it was changed here: counts and deposits set it too
            fields["amount"] = _amount(r["amount"])
        if isinstance(r["id"], int):
            CashBox.objects.filter(pk=r["id"]).update(**fields)
        else:
            CashBox.objects.create(**fields)
    CashBox.objects.filter(pk__in=st["gone"]).update(archived=True)


def _about(box_id, open_on) -> str:
    """Where a saved drawer stands: open on a register, or when it was last counted."""
    if box_id in open_on:
        return _("Open on %(register)s now") % {"register": open_on[box_id]}
    last = CashDrawerSession.objects.filter(box_id=box_id, closed_at__isnull=False).order_by("-closed_at").first()
    if last is None:
        return _("Never opened on a register yet")
    return _("Last counted %(when)s: %(amount)s") % {"when": date_format(timezone.localtime(last.closed_at), "DATETIME_FORMAT"),
                                                    "amount": money_text(last.counted_amount)}


def page(st) -> dict:
    errs = problems(st)
    dirty = is_dirty(st)
    if errs:
        status, kind = next(iter(errs.values())), "bad"
    elif dirty:
        status, kind = _("Unsaved changes"), "dirty"
    else:
        status, kind = _("All changes saved"), ""
    open_on = {s.box_id: s.device.name if s.device else _("Register")
               for s in CashDrawerSession.objects.filter(closed_at__isnull=True, box__isnull=False).select_related("device")}
    e = selected(st)
    rows = []
    for r in st["rows"]:
        if r["id"] in open_on:
            sub = _("Open on %(register)s") % {"register": open_on[r["id"]]}
        elif r["amount"]:
            sub = _("%(amount)s in it") % {"amount": "$" + r["amount"]}
        else:
            sub = _("Not counted yet")
        rows.append({"r": r, "on": r is e, "name": r["name"] or _("Untitled cash drawer"), "sub": sub, "open": r["id"] in open_on})
    d = None
    if e:
        d = {"e": e, "key": str(e["id"]), "err": errs.get(str(e["id"]), ""), "open": e["id"] in open_on,
             "about": _about(e["id"], open_on) if isinstance(e["id"], int) else _("New: save it, then pick it when opening a drawer on a register.")}
    n = len(st["rows"])
    return {"st": st, "status": status, "status_kind": kind, "can_save": dirty and not errs, "rows": rows, "d": d,
            "foot": ngettext("%(n)d cash drawer", "%(n)d cash drawers", n) % {"n": n}}
