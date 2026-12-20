"""
Cash deposits: the money taken out of counted drawers and sealed in an envelope for the bank.

- cash_deposits: every deposit, the ones still in the store first, and how much is waiting to be banked.
- cash_deposit_new: tick the counts that go into the envelope (several drawers can share one), say how much stays
  in each cash drawer (a temporary drawer keeps nothing), optionally count the envelope to be sure, and make it.
- cash_deposit: one deposit: its slip to print and tape on the envelope (the QR code on it opens this page, on a
  phone too: it needs the Cash drawer app, not a registered device), and marking it banked.

Which counts can be deposited (depositable): closed, not in a deposit yet, and still holding their cash: a
temporary drawer's from the last DEPOSIT_WINDOW_DAYS, and a cash drawer's (CashBox) latest count while it isn't open
again (once it has been reopened, its cash is in the new drawer). A deposit leaves `left` in each cash drawer, which
is what the drawer is expected to hold when it is next opened (CashBox.amount).
"""
import datetime
from decimal import Decimal

import segno
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Sum
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _, ngettext

from . import cash
from .cash import money_text
from .devices import app_required, device_required
from .models import CashBox, CashDeposit, CashDepositLine, CashDrawerSession
from .pricing import to_money
from .register import _difference_kind, _difference_text, current_device, register_staff_required, staff_name

DEPOSIT_WINDOW_DAYS = 14   # a temporary drawer's count can go into a deposit this long
DEPOSITS_PER_PAGE = 8


class DepositError(Exception):
    """Why a deposit can't be made, in words for the person making it."""


def depositable(lock=False) -> list:
    """The counts whose cash can go into a deposit now (see the module docstring), newest first."""
    closed = CashDrawerSession.objects.filter(closed_at__isnull=False, counted_amount__isnull=False)
    if lock:
        closed = closed.select_for_update(of=("self",))
    since = timezone.now() - datetime.timedelta(days=DEPOSIT_WINDOW_DAYS)
    ids = list(closed.filter(box__isnull=True, deposit_line__isnull=True, closed_at__gte=since).values_list("id", flat=True))
    for box in CashBox.objects.all():
        latest = box.sessions.order_by("-opened_at", "-id").first()
        if latest and latest.closed_at and latest.counted_amount is not None and not hasattr(latest, "deposit_line"):
            ids.append(latest.id)
    return list(closed.filter(pk__in=ids).select_related("device", "box", "closed_by").order_by("-closed_at"))


def suggested_left(session) -> Decimal:
    """What to leave in a count's drawer: the cash drawer's usual opening amount (never more than is in it);
    nothing for a temporary drawer."""
    if not session.box_id or session.box.standard_amount is None:
        return Decimal("0")
    return min(session.box.standard_amount, session.counted_amount)


@transaction.atomic
def make_deposit(user, picks, count=None) -> CashDeposit:
    """Make a deposit from `picks`, [(CashDrawerSession id, what stays in its drawer)]. `count` is the envelope's
    coins and notes when it was counted (its total is then what the deposit holds). Raises DepositError."""
    if not picks:
        raise DepositError(_("Tick the counts that go into this deposit."))
    can = {s.id: s for s in depositable(lock=True)}
    lines = []
    for session_id, left in picks:
        session = can.get(session_id)
        if session is None:
            raise DepositError(_("One of those counts can’t be deposited any more. Look at the list again."))
        if not session.box_id:
            left = Decimal("0")
        if left < 0 or left > session.counted_amount:
            raise DepositError(_("%(drawer)s can’t keep more than the %(counted)s counted in it.")
                               % {"drawer": session.place, "counted": money_text(session.counted_amount)})
        lines.append((session, left))
    expected = sum((s.counted_amount - left for s, left in lines), Decimal("0"))
    amount = cash.count_total(count) if count else expected
    if expected <= 0 or amount <= 0:
        raise DepositError(_("There’s nothing to deposit: everything stays in the drawers."))
    deposit = CashDeposit.objects.create(created_by=user, expected_amount=expected, amount=amount, count=count or {})
    for session, left in lines:
        CashDepositLine.objects.create(deposit=deposit, session=session, counted=session.counted_amount, left=left)
        if session.box_id:
            CashBox.objects.filter(pk=session.box_id).update(amount=left)
    return deposit


def _when(moment) -> str:
    when = timezone.localtime(moment)
    today = timezone.localdate()
    day = _("Today") if when.date() == today else date_format(when, "D, M j" if when.year == today.year else "M j, Y")
    return f"{day} · {date_format(when, 'TIME_FORMAT')}"


def deposit_row(deposit) -> dict:
    return {"id": deposit.id, "number": deposit.number, "when": _when(deposit.created_at),
            "by": staff_name(deposit.created_by) if deposit.created_by else "",
            "amount": money_text(deposit.amount), "banked": deposit.banked}


def waiting() -> dict:
    """What is sealed but not banked yet: how many envelopes and how much."""
    stats = CashDeposit.objects.filter(banked_at__isnull=True).aggregate(total=Sum("amount"))
    return {"count": CashDeposit.objects.filter(banked_at__isnull=True).count(), "total": money_text(stats["total"] or Decimal("0"))}


def _device_name(request):
    device = current_device(request)
    return device.name if device else _("Register")


@register_staff_required(app="app.drawer")
@device_required
def cash_deposits(request):
    """GET ?page=: the deposits, those still in the store first, then the banked ones, newest first."""
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    deposits = CashDeposit.objects.select_related("created_by").order_by(F("banked_at").desc(nulls_first=True), "-created_at", "-id")
    page = Paginator(deposits, DEPOSITS_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "pos_server/deposits.html", {
        "nav": "drawer", "device_name": _device_name(request), "page": page,
        "deposits": [deposit_row(d) for d in page.object_list],
        "waiting": waiting(), "can_make": bool(depositable()),
    })


def _new_form(request, ticked, left, count):
    """The Make a deposit form: each count that can be deposited, ticked or not, with what stays in its drawer."""
    counts = []
    for s in depositable():
        counts.append({
            "id": s.id, "place": s.place, "when": _when(s.closed_at),
            "by": staff_name(s.closed_by) if s.closed_by else "",
            "register": (s.device.name if s.device else _("Register")) if s.box_id else "",
            "counted": money_text(s.counted_amount), "counted_cents": int(s.counted_amount * 100),
            "box": bool(s.box_id), "on": s.id in ticked,
            "left": left.get(s.id, f"{suggested_left(s):.2f}"),
            "difference": _difference_text(s.difference), "kind": _difference_kind(s.difference),
        })
    return render(request, "pos_server/deposit_new.html", {
        "nav": "drawer", "device_name": _device_name(request), "counts": counts,
        "count_groups": cash.count_fields(count), "counting": bool(count),
    })


@register_staff_required(app="app.drawer")
@device_required
def cash_deposit_new(request):
    """
    GET ?count=<id>: the form, with that count ticked (the drawer screen links here after closing).
    POST counts=<id>... left_<id>=<amount> n<cents>=<quantity>...: makes the deposit and opens it, ready to print.
    """
    if request.method == "GET":
        ticked = {int(request.GET["count"])} if request.GET.get("count", "").isdigit() else set()
        return _new_form(request, ticked, {}, {})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    ticked = {int(v) for v in request.POST.getlist("counts") if v.isdigit()}
    left = {i: request.POST.get(f"left_{i}", "").strip() for i in ticked}
    count = {}
    try:
        count = cash.count_from_post(request.POST)
        picks = [(i, to_money(left[i] or "0")) for i in sorted(ticked)]
        deposit = make_deposit(request.user, picks, count)
    except DepositError as error:
        messages.error(request, str(error))
    except Exception:  # an amount that isn't one (OrderError, ValueError, ArithmeticError)
        messages.error(request, _("Enter valid amounts."))
    else:
        messages.success(request, _("Deposit #%(number)s made. Print its slip and tape it on the envelope.") % {"number": deposit.number})
        return redirect("cash_deposit", pk=deposit.pk)
    return _new_form(request, ticked, left, count)


def slip(request, deposit) -> dict:
    """What a deposit's slip says (and its page shows)."""
    from admin_portal.models import StoreSettings
    notes, coins = cash.count_split(deposit.count)
    lines = []
    for line in deposit.lines.select_related("session__box", "session__device"):
        text = money_text(line.counted)
        if line.left:
            text = _("%(counted)s − %(left)s kept") % {"counted": money_text(line.counted), "left": money_text(line.left)}
        lines.append({"place": line.session.place, "text": text, "amount": money_text(line.amount), "session": line.session_id,
                      "when": _when(line.session.closed_at)})
    url = request.build_absolute_uri(reverse("cash_deposit", args=[deposit.pk]))
    diff = deposit.difference
    return {
        "id": deposit.id, "number": deposit.number, "store": StoreSettings.load().name,
        "amount": money_text(deposit.amount),
        "date": date_format(timezone.localtime(deposit.created_at), "DATETIME_FORMAT"),
        "by": staff_name(deposit.created_by) if deposit.created_by else "",
        "lines": lines,
        "notes": money_text(notes) if deposit.count else "", "coins": money_text(coins) if deposit.count else "",
        "counted_rows": cash.count_rows(deposit.count),
        "expected": money_text(deposit.expected_amount),
        "difference": _difference_text(diff) if diff else "", "kind": _difference_kind(diff),
        "banked": deposit.banked,
        "banked_text": (_("Banked %(when)s by %(who)s") % {"when": date_format(timezone.localtime(deposit.banked_at), "DATETIME_FORMAT"),
                                                         "who": staff_name(deposit.banked_by) if deposit.banked_by else _("someone")})
        if deposit.banked else "",
        "qr": segno.make(url, error="m").svg_data_uri(scale=4, border=0, dark="#000000", light="#FFFFFF"),
    }


@app_required("app.drawer")
def cash_deposit(request, pk):
    """
    GET: a deposit and its slip. POST op=bank | unbank: it went to the bank (or didn't after all).
    No registered device needed: the slip's QR code is scanned with whatever phone is at hand.
    """
    deposit = CashDeposit.objects.select_related("created_by", "banked_by").filter(pk=pk).first()
    if deposit is None:
        raise Http404
    if request.method == "POST":
        op = request.POST.get("op")
        if op == "bank" and not deposit.banked:
            deposit.banked_at, deposit.banked_by = timezone.now(), request.user
            deposit.save(update_fields=["banked_at", "banked_by"])
            messages.success(request, _("Deposit #%(number)s is banked.") % {"number": deposit.number})
        elif op == "unbank" and deposit.banked:
            deposit.banked_at = deposit.banked_by = None
            deposit.save(update_fields=["banked_at", "banked_by"])
            messages.success(request, _("Deposit #%(number)s is back in the store.") % {"number": deposit.number})
        return redirect("cash_deposit", pk=deposit.pk)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    return render(request, "pos_server/deposit.html", {
        "nav": "drawer", "d": slip(request, deposit),
        "drawers": ngettext("%(n)d drawer", "%(n)d drawers", deposit.lines.count()) % {"n": deposit.lines.count()},
    })
