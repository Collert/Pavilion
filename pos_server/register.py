"""
The register (POS), its lock screen and its cash drawer.

- register: the sales screen. GET renders it with the menu catalog; POST places an order.
- register_quote: prices the cart while it is rung up (pos_server.pricing), so the screen never computes
  discounts or tax itself.
- register_lock: staff pick their name and type a 4-digit PIN to sign in on a registered device.
- cash_drawer: open the drawer with a starting amount, pay cash in/out, count it and close it.
- drawer_counts: every closed drawer of every register, with its report to print again.

A device's drawer is the open CashDrawerSession for its EligibleDevice (or for "no device" when the device
check is off, as in dev). Cash payments need an open drawer.
"""
import json
import logging
import secrets
from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.contrib.auth import login, logout
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import urlencode
from django.utils.translation import gettext as _, pgettext

from gift_cards.models import GiftCard
from pavilion import throttle
from payments import square
from payments.models import SquareTerminal, TerminalCheckout
from users.access import can

from . import approvals, cash

from .devices import DEVICE_COOKIE, device_required, no_access, safe_next_url, token_is_registered
from .models import (CashBox, CashDrawerSession, CashMovement, EligibleDevice, Menu, Order, OrderPayment, OrderStation,
                     RegisterSignIn, Station)
from .orders import OrderError, create_order
from .pricing import (ALLERGENS, DishKit, combo_queryset, dish_queryset, offers_for_register, price_cart, tax_rate,
                      to_cents, to_money)

logger = logging.getLogger(__name__)

PIN_ATTEMPTS = 5          # wrong PINs allowed per staff member and device ...
PIN_LOCKOUT_SECONDS = 60  # ... before they have to wait this long
RECENT_ON_LOCK_SCREEN = 3  # the lock screen lists this many of the device's latest users
BROWSER_COOKIE = "pavilion_register"  # this browser's id for the lock screen's list when it isn't a registered device
BROWSER_COOKIE_MAX_AGE = 60 * 60 * 24 * 365


def current_device(request):
    """The registered device making the request, or None (e.g. in dev with the device check off)."""
    token = request.get_signed_cookie(DEVICE_COOKIE, default=None)
    if token and token_is_registered(token):
        return EligibleDevice.objects.filter(token=token).first()
    return None


def sign_in_place(request, device):
    """Where this register's sign-ins are kept: (device, "") for a registered device, else (None, this browser's id),
    made on first use and saved by remember_browser(), so one computer's lock screen never lists another's people."""
    if device:
        return device, ""
    browser = getattr(request, "_register_browser", None) or request.get_signed_cookie(BROWSER_COOKIE, default="")
    if not browser:
        browser = request._register_browser = secrets.token_hex(16)
    return None, browser


def remember_browser(request, response):
    """Save the browser id sign_in_place() just made."""
    if getattr(request, "_register_browser", None):
        response.set_signed_cookie(BROWSER_COOKIE, request._register_browser, max_age=BROWSER_COOKIE_MAX_AGE,
                                   httponly=True, samesite="Lax", secure=not settings.DEBUG)
    return response


def record_sign_in(request, device, user):
    """Put the person on this register's lock screen."""
    place, browser = sign_in_place(request, device)
    RegisterSignIn.record(place, user, browser)


def open_drawer(device):
    return CashDrawerSession.objects.filter(device=device, closed_at__isnull=True).first()


def register_staff_required(view=None, *, app="app.register"):
    """Staff whose groups give them this app (the register, or the cash drawer). On the register, signing in happens
    on the lock screen, so send people there."""
    if view is None:
        return lambda v: register_staff_required(v, app=app)

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_staff:
            return view(request, *args, **kwargs) if can(request.user, app) else no_access(request, app)
        if request.method == "GET" and "text/html" in request.headers.get("Accept", "text/html"):
            return redirect(f'{reverse("register_lock")}?{urlencode({"next": request.get_full_path()})}')
        return JsonResponse({"message": _("Sign in on the register first.")}, status=401)
    return wrapper


def can_manual_discount(user) -> bool:
    return can(user, "act.discount")


def staff_cards_in(body):
    """The staff cards the register put on the order ({"staffCards": [numbers]}), and the numbers that aren't one."""
    from gift_cards import staff_cards
    numbers = body.get("staffCards") or []
    if not isinstance(numbers, list):
        raise ValueError
    cards = [(str(n), staff_cards.find(n)) for n in numbers[:4]]
    return [c for _n, c in cards if c], [n for n, c in cards if not c]


def staff_card_json(card, cart, problem):
    """What the register shows about a staff card on the order (money in cents)."""
    from gift_cards import staff_cards
    t = card.type
    out = {"number": card.number, "last4": card.number[-4:], "type": t.name, "kind": t.kind, "color": t.color,
           "holder": staff_cards.holder(card), "ownOnly": t.own_only, "error": problem}
    if t.kind == t.BALANCE:
        out["balance"] = to_cents(staff_cards.refill(card).balance)
        out["payable"] = to_cents(staff_cards.payable(card, cart, cart.total)) if cart and not problem else 0
    return out


def discount_approvals(request):
    """For pricing: a typed-in discount a manager signed off for this cashier (pos_server/approvals.py)."""
    return lambda manual: approvals.check(manual, request.user)


def staff_name(user) -> str:
    return user.first_name or user.username


def money_text(amount) -> str:
    return f"${amount:,.2f}"


# ---------- catalog ----------

def register_catalog(menu):
    """Everything the register needs to show and customize the active menu. Money is in cents."""
    if menu is None:
        return with_gift_cards({"sections": [], "items": [], "dishes": {}, "combos": {}})
    stations = list(Station.objects.filter(archived=False))
    dishes = list(dish_queryset().filter(menu=menu, visible_in_menu=True).order_by("station__position", "id"))
    combos = list(combo_queryset().filter(menu=menu, active=True, archived=False).order_by("id"))
    in_combos = {option.dish_id for combo in combos for slot in combo.slots.all() for option in slot.options.all()}
    all_dishes = {dish.id: dish for dish in dishes}
    all_dishes.update(dish_queryset().in_bulk(in_combos - set(all_dishes)))

    items = [{"key": f"d{dish.id}", "type": "dish", "id": dish.id, "section": dish.station.code, "title": dish.title,
              "price": to_cents(dish.price), "available": dish.available} for dish in dishes]
    for combo in combos:
        station = combo.section_station() or (stations[0] if stations else None)
        # Each choice with something to choose is a step when the combo is added
        ask = next((slot for slot in combo.slots.all() if len(slot.options.all()) > (1 if slot.required else 0)), None)
        items.append({"key": f"c{combo.id}", "type": "combo", "id": combo.id, "section": station.code if station else "",
                      "title": combo.title, "price": to_cents(combo.standard_price()), "available": combo.available,
                      "ask": _("Choose a %(slot)s") % {"slot": ask.title.lower()} if ask else None})
    position = {station.code: index for index, station in enumerate(stations)}
    items.sort(key=lambda item: (position.get(item["section"], 99), item["type"] == "combo"))
    used = {item["section"] for item in items}

    def dish_json(dish):
        return {"id": dish.id, "title": dish.title, "price": to_cents(dish.price), "available": dish.available,
                "station": dish.station.code, "kit": DishKit(dish).as_json()}

    def condiments(combo):
        return [{"id": e.id, "title": e.label, "price": to_cents(e.price), "max": e.max_count, "available": e.available}
                for e in combo.extras.all()]

    return with_gift_cards({
        "sections": [{"code": s.code, "name": s.heading} for s in stations if s.code in used],
        "items": items,
        "dishes": {dish_id: dish_json(dish) for dish_id, dish in all_dishes.items()},
        "combos": {combo.id: {
            "id": combo.id, "title": combo.title, "pricing": combo.pricing, "price": to_cents(combo.price),
            "percentOff": float(combo.percent_off),
            "slots": [{
                "id": slot.id, "title": slot.title, "picks": slot.picks, "required": slot.required,
                "options": [{"dish": o.dish_id, "price": to_cents(o.price), "default": o.is_default} for o in slot.options.all()],
            } for slot in combo.slots.all()],
            "condiments": condiments(combo),
        } for combo in combos},
    })


def with_gift_cards(catalog):
    """Add the Gift cards tab: a tile per amount of each design sold on the register (gift_cards.GiftCardDesign),
    and "Other amount" for designs that take one. Tiles are items of type "gift"."""
    from gift_cards.models import GiftCardDesign
    designs = GiftCardDesign.on_sale("register")
    if not designs:
        return catalog
    catalog["sections"].append({"code": "giftcards", "name": _("Gift cards")})
    for d in designs:
        look = {"design": d.id, "color": d.color, "ink": d.ink, "image": d.image.url if d.image else "", "message": d.message}
        for amount in sorted(int(a) for a in d.amounts):
            catalog["items"].append({"key": f"g{d.id}-{amount}", "type": "gift", "id": d.id, "section": "giftcards", "title": d.name,
                                     "price": amount * 100, "available": True, **look})
        if d.custom:
            catalog["items"].append({"key": f"g{d.id}-other", "type": "gift", "id": d.id, "section": "giftcards", "title": d.name,
                                     "price": None, "available": True, "min": d.min_amount * 100, "max": d.max_amount * 100, **look})
    return catalog


def drawer_line(device, user, drawer):
    parts = [device.name if device else _("Register"), staff_name(user)]
    parts.append(_("Drawer opened with %(amount)s") % {"amount": money_text(drawer.opening_amount)} if drawer else _("Drawer closed"))
    return " · ".join(parts)


@register_staff_required
@device_required
def register(request):
    """GET: the register. POST: place the order in the body (see place_order)."""
    if request.method == "POST":
        return place_order(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    live = Menu.live_menus()
    menu = register_menu(request, live)
    device = current_device(request)
    record_sign_in(request, device, request.user)
    drawer = open_drawer(device)
    next_number = (Order.objects.aggregate(last=Max("id"))["last"] or 0) + 1
    from admin_portal.models import StoreSettings
    from audio.models import AudioChannel
    return remember_browser(request, render(request, "pos_server/register.html", {
        "nav": "register",
        "store_name": StoreSettings.load().name,
        "menu": menu,
        "menus": live,
        "can_switch_menu": len(live) > 1,
        "drawer_line": drawer_line(device, request.user, drawer),
        "boot": {
            "catalog": register_catalog(menu),
            "offers": offers_for_register(),
            "allergens": ALLERGENS,
            "taxRate": str(tax_rate()),
            "canManual": can_manual_discount(request.user),
            "approvers": [{"id": s.id, "name": s.display_name} for s in approvals.approvers()],
            "storeName": StoreSettings.load().name,
            "cashier": staff_name(request.user),
            "drawerOpen": drawer is not None,
            "orderNumber": next_number,
            "urls": {
                "quote": reverse("register_quote"),
                "approve": reverse("register_approve"),
                "register": reverse("pos"),
                "card": reverse("register_card"),
                "catalog": reverse("register_catalog"),
                "drawer": reverse("cash_drawer"),
                "cardStatus": reverse("register_card_status", args=["CHECKOUT"]),
                "terminal": reverse("register_terminal"),
                "giftCard": "/gift-cards/card-api/",
                "screenPair": reverse("screens_pair"),
                "screenSummary": reverse("screen_summary", args=["CODE"]),
            },
            # the Talk sheet's channels: voice ones to talk on (audio/talk.js), text ones to send messages to
            "voiceChannels": [{"id": c.id, "name": c.name, "ws": f"/ws/voice/{c.id}"} for c in AudioChannel.objects.filter(
                kind=AudioChannel.VOICE, archived=False).order_by("name")],
            "textChannels": text_channels_for_register(),
            "hasTerminal": square.has_terminal(current_device(request)),  # without one, card payments go to the phone
        },
    }))


def text_channels_for_register() -> list:
    """The Talk sheet's text channels: where each message goes (read out on a voice channel, and how many screens'
    announcement pop-ups show it)."""
    from audio.models import AudioChannel
    from screens.models import Screen
    shown = {}
    for screen in Screen.objects.exclude(popups=[]):
        for spec in screen.popups or []:
            if isinstance(spec, dict) and spec.get("widget") == "announcement":
                for cid in (spec.get("params") or {}).get("channels") or []:
                    shown[cid] = shown.get(cid, 0) + 1
    out = []
    for c in AudioChannel.objects.filter(kind=AudioChannel.TEXT, archived=False).select_related("speak_on").order_by("name"):
        speaks = c.speak_on.name if c.speak and c.speak_on and not c.speak_on.archived else ""
        out.append({"id": c.id, "name": c.name, "send": reverse("audio_text_send", args=[c.id]), "speaksOn": speaks,
                    "sayName": c.say_name, "screens": shown.get(c.id, 0)})
    return out


@register_staff_required
@device_required
def catalog(request):
    """The catalog again, refetched by the register when stock changes."""
    return JsonResponse(register_catalog(register_menu(request)))


def register_menu(request, live=None):
    """
    The menu this register rings up from: the one picked on it (kept in the session) while it's live, else the
    top live menu. None when no menu is live.
    """
    live = Menu.live_menus() if live is None else live
    picked = request.session.get("register_menu")
    return next((m for m in live if m.id == picked), live[0] if live else None)


def _read_cart(request):
    body = json.loads(request.body)
    return body, body.get("lines"), body.get("orderDiscount") or None


def _gift_sales(body):
    """The gift cards being bought, as pricing takes them (amounts come in cents)."""
    out = []
    for sale in body.get("giftSales") or []:
        if not isinstance(sale, dict):
            raise TypeError
        out.append({"design": sale.get("design"), "amount": dollars_of(sale.get("amount")), "to": sale.get("to", ""),
                    "email": sale.get("email", ""), "message": sale.get("message", ""), "from": sale.get("from", "")})
    return out


QUOTE_LIMIT, QUOTE_WINDOW = 10, 2  # quotes per register per window (seconds)


def dollars_of(cents):
    return str(Decimal(int(cents)) / 100)


@register_staff_required
@device_required
def quote(request):
    """Price the cart being rung up. 400 with a message if a line can't be sold; 429 with `retryAfter` (seconds)
    when this register asks too often (pavilion/throttle.py; register.js keeps one quote in flight)."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    device = current_device(request)
    ok, wait = throttle.allow("quote", f"d{device.id}" if device else throttle.client_key(request), QUOTE_LIMIT, QUOTE_WINDOW)
    if not ok:
        return throttle.too_many(request, wait)
    try:
        _body, lines, order_discount = _read_cart(request)
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"message": _("The cart is malformed.")}, status=400)
    try:
        cards, unknown = staff_cards_in(_body)
        _gift_sales(_body)
    except (ValueError, TypeError):
        return JsonResponse({"message": _("The cart is malformed.")}, status=400)
    from gift_cards import staff_cards
    problems = {c.pk: staff_cards.problem(c, "store") for c in cards}
    usable = [c for c in cards if not problems[c.pk]]
    try:
        cart = price_cart(lines or [], order_discount=order_discount, channel="store", to_go=bool(_body.get("toGo")),
                          can_manual=can_manual_discount(request.user), approve=discount_approvals(request), strict=False,
                          staff_cards=usable, gift_sales=_gift_sales(_body))
    except OrderError as e:
        return JsonResponse({"message": str(e)}, status=400)
    data = cart.as_json()
    if cart.staff_error:  # the cards together, or a discount card with nothing to cover
        for c in usable:
            problems[c.pk] = problems[c.pk] or cart.staff_error
    data["staffCards"] = [staff_card_json(c, cart, problems[c.pk]) for c in cards]
    data["staffUnknown"] = [_("Card %(number)s isn’t a staff card, or it was revoked.") % {"number": n[-4:]} for n in unknown]
    return JsonResponse(data)


@register_staff_required
@device_required
def approve_discount(request):
    """
    A manager signs off a typed-in discount for the cashier (pos_server/approvals.py).
    Body: {"staff": <approver's Staff id>, "pin": "1234", "kind": "pct"|"amt", "value": "10"}.
    Answers {"approval": <token to send with the discount>, "by": "Priya"}.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    try:
        body = json.loads(request.body)
        staff_id = int(body["staff"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"message": _("Pick who's approving and type their PIN.")}, status=400)
    device = current_device(request)
    try:
        token, staff = approvals.grant(device.id if device else None, staff_id, body.get("pin", ""), body.get("kind"),
                                       body.get("value"), request.user)
    except approvals.ApprovalError as e:
        return JsonResponse({"message": str(e)}, status=e.status)
    return JsonResponse({"approval": token, "by": staff.display_name})


def place_order(request):
    """
    Body: {"lines": [...], "orderDiscount": spec, "payments": [{"method": "cash"|"card"|"gift", "amount": "12.50",
    "tendered": "20.00", "number": "<gift card>"}], "total": "<what the cashier saw>", "name": ..., "toGo": bool,
    "note": ..., "noteForKitchen": bool, "giftSales": [{"design", "amount" (cents), "to", "email", "message", "from"}]}
    Answers the order, and `giftCards`: the cards it bought with their numbers, shown once on the register.
    """
    try:
        body, lines, order_discount = _read_cart(request)
        payments = body.get("payments") or []
        gift = [(p["number"], p["amount"]) for p in payments if p.get("method") == "gift"]
        tenders = [p for p in payments if p.get("method") not in ("gift", "staff")]
        staff_paid = sum((to_money(p["amount"]) for p in payments if p.get("method") == "staff"), Decimal("0"))
        cards, unknown = staff_cards_in(body)
        gift_sales = _gift_sales(body)
    except (ValueError, KeyError, TypeError, AttributeError, OrderError):
        return JsonResponse({"message": _("The cart is malformed.")}, status=400)
    if any(p.get("method") == "card" and not p.get("checkoutId") for p in payments):
        return JsonResponse({"message": _("Card payments are taken on the Terminal.")}, status=400)
    if unknown:
        return JsonResponse({"message": _("A staff card on this order isn’t valid any more.")}, status=400)
    device = current_device(request)
    note = (body.get("note") or "").strip()[:140]
    try:
        order = create_order(
            lines=lines or [],
            channel="store",
            initial_status=OrderStation.STATUS_APPROVED,
            order_discount=order_discount,
            payments=tenders,
            gift_card_payments=gift,
            can_manual_discount=can_manual_discount(request.user),
            approve_discount=discount_approvals(request),
            staff_cards=cards, staff_card_amount=staff_paid, gift_sales=gift_sales,
            expected_total=body.get("total"),
            drawer=open_drawer(device),
            cashier=request.user,
            device=device,
            special_instructions=note or None,
            note_for_kitchen=bool(body.get("noteForKitchen", True)),
            to_go_order=bool(body.get("toGo")),
            name=(body.get("name") or "").strip()[:140] or None,
        )
    except OrderError as e:
        return JsonResponse({"message": str(e)}, status=400)
    for payment in order.payments.filter(method=OrderPayment.CARD).exclude(square_checkout_id=""):
        try:  # for the receipt and refunds; the order stands either way
            square.fill_card_details(payment)
        except Exception:
            logger.warning("Couldn't get the card details of checkout %s", payment.square_checkout_id, exc_info=True)
    change = sum((p.change for p in order.payments.filter(method=OrderPayment.CASH)), Decimal("0"))
    from gift_cards import giftcards
    sold = [giftcards.card_json(card, number, sent=bool(card.email) and giftcards.email_sold(request, card, number, sender=sale.get("from", ""),
                                                                                                fallback=settings.LANGUAGE_CODE))
            for (card, number), sale in zip(order.new_gift_cards, gift_sales)]
    return JsonResponse({"orderId": order.id, "total": to_cents(order.total), "change": to_cents(change),
                         "nextNumber": order.id + 1, "giftCards": sold})


@register_staff_required
@device_required
def card_checkout(request):
    """
    Start a Square Terminal checkout for part or all of the order. Body: the order as for place_order, plus
    {"amount": "12.50"}. The cart is checked first (stock, discounts, the total the cashier saw, gift card
    balances), so the card isn't charged for an order that would then be refused.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    try:
        body, lines, order_discount = _read_cart(request)
        amount = to_money(body["amount"])
        paid = sum((to_money(p["amount"]) for p in body.get("payments", [])), Decimal("0"))
        gift = [(p["number"], to_money(p["amount"])) for p in body.get("payments", []) if p.get("method") == "gift"]
        cards, _unknown = staff_cards_in(body)
        gift_sales = _gift_sales(body)
    except (ValueError, KeyError, TypeError, AttributeError, OrderError):
        return JsonResponse({"message": _("The amount is invalid.")}, status=400)
    try:
        cart = price_cart(lines or [], order_discount=order_discount, channel="store", to_go=bool(body.get("toGo")),
                          can_manual=can_manual_discount(request.user), approve=discount_approvals(request), staff_cards=cards,
                          gift_sales=gift_sales)
    except OrderError as e:
        return JsonResponse({"message": str(e)}, status=400)
    if body.get("total") is not None and to_money(body["total"]) != cart.total:
        return JsonResponse({"message": _("The total changed to $%(total)s. Please check the order and try again.") % {"total": cart.total}}, status=400)
    if amount <= 0 or amount > cart.total - paid:
        return JsonResponse({"message": _("The amount is invalid.")}, status=400)
    for number, part in gift:
        card = GiftCard.find(number)
        if card is None or card.frozen or card.available_balance < part:
            return JsonResponse({"message": _("Card x%(last4)s no longer has enough balance for $%(amount)s.") % {
                "last4": str(number)[-4:], "amount": part}}, status=402)
    device = current_device(request)
    if body.get("tap"):  # the register is a phone in the Pavilion POS app: it takes the card itself (docs/pos-bridge.md)
        checkout = square.start_tap_checkout(device, amount, request.user)
        return JsonResponse({"checkoutId": checkout.checkout_id, "status": checkout.status, "tap": {
            "amountCents": to_cents(amount), "currency": square.CURRENCY, "orderId": checkout.checkout_id,
            "idempotencyKey": checkout.checkout_id, "note": _("Pavilion register")}})
    if not square.has_terminal(device):  # no Terminal: the customer pays on their phone (a QR code for /pay/<link>)
        import segno
        summary = [{"qty": line.quantity, "title": line.item.title, "total": str(line.unit_price * line.quantity)} for line in cart.lines]
        checkout = square.start_phone_checkout(device, amount, request.user, summary)
        url = request.build_absolute_uri(reverse("phone_pay", args=[checkout.link]))
        return JsonResponse({"checkoutId": checkout.checkout_id, "status": checkout.status, "phone": {
            "url": url, "minutes": square.PHONE_MINUTES,
            "qr": segno.make(url, error="m").svg_data_uri(scale=8, border=2, dark="#14261F", light="#FFFFFF")}})  # an <img> src
    try:
        checkout = square.start_checkout(device, amount, request.user)
    except square.SquareError as e:
        return JsonResponse({"message": str(e.args[0]) if e.args else _("The terminal didn't start the payment.")}, status=502)
    except Exception:
        logger.exception("Starting a Terminal checkout failed")
        return JsonResponse({"message": _("The terminal didn't start the payment.")}, status=502)
    return JsonResponse({"checkoutId": checkout.checkout_id, "status": checkout.status})


def checkout_json(row) -> dict:
    return {"checkoutId": row.checkout_id, "status": row.status, "finished": row.finished, "amount": str(row.amount),
            "canceled": row.status == TerminalCheckout.CANCELED, "reason": row.cancel_reason}


@register_staff_required
@device_required
def card_status(request, checkout_id):
    """
    This register's card payment (payments.TerminalCheckout), kept current by Square's webhook. The register asks
    on each "checkout" nudge. GET ?refresh=1 asks Square itself (the "Check with Square" button, for when no webhook
    reaches us); POST {"op": "cancel"} stops it on the Terminal. Tap to Pay: POST {"op": "verify", "paymentId"} records the
    payment the phone took once Square confirms it (payments.square.verify_tap).
    """
    row = TerminalCheckout.objects.filter(checkout_id=checkout_id, register=current_device(request)).first()
    if row is None:
        return JsonResponse({"message": _("That card payment wasn't started on this register.")}, status=404)
    try:
        op = json.loads(request.body or "{}") if request.method == "POST" else {}
        if op.get("op") == "verify":
            try:
                row = square.verify_tap(row, op.get("paymentId"))
            except square.SquareError as e:
                return JsonResponse({**checkout_json(row), "message": str(e)}, status=409)
        elif op.get("op") == "cancel":
            row = square.cancel_checkout(row)
        elif request.GET.get("refresh") and not row.finished:
            row = square.refresh_checkout(row)
    except (square.SquareError, ValueError):
        logger.warning("Square couldn't update checkout %s", checkout_id, exc_info=True)
        return JsonResponse({**checkout_json(row), "message": _("Square didn't answer. Try again.")}, status=502)
    return JsonResponse(checkout_json(row))


def terminal_json(register) -> dict:
    paired = SquareTerminal.for_register(register)
    waiting = None if paired else SquareTerminal.objects.filter(register=register, status__in=["UNPAIRED", "EXPIRED"]).first() if register else None
    return {"paired": {"name": paired.name, "id": paired.id, "device": paired.device_id} if paired else None,
            "sandbox": [{"id": d, "label": str(label)} for d, label in square.SANDBOX_TERMINALS] if square.sandbox() else [],
            "code": {"code": waiting.code, "pairBy": waiting.pair_by.isoformat() if waiting.pair_by else None, "id": waiting.id,
                     "expired": waiting.expired} if waiting else None,
            "register": bool(register)}


@register_staff_required
@device_required
def terminal(request):
    """
    This register's Square Terminal: GET its state; POST {"action": "pair"} asks Square for a code to type into the
    Terminal (Square's webhook finishes the pairing), "check" asks Square about the code, "unpair" stops using it.
    """
    register = current_device(request)
    if request.method == "POST":
        if register is None:
            return JsonResponse({"message": _("Register this device first: Terminals belong to a register.")}, status=400)
        action = json.loads(request.body or "{}").get("action")
        try:
            if action == "pair":
                square.pair_terminal(register)
            elif action == "check":
                waiting = SquareTerminal.objects.filter(register=register, status="UNPAIRED").first()
                if waiting:
                    square.refresh_device_code(waiting)
            elif action == "unpair":
                square.unpair_terminal(register)
            elif action == "sandbox":
                square.use_sandbox_terminal(register, json.loads(request.body or "{}").get("device", ""))
        except square.SquareError:
            logger.warning("Square terminal pairing failed", exc_info=True)
            return JsonResponse({**terminal_json(register), "message": _("Square didn't answer. Try again.")}, status=502)
    return JsonResponse(terminal_json(register))


# ---------- lock screen ----------

def recent_staff(request, device):
    """The staff who used this register (this device, else this browser: sign_in_place) most recently, at most
    RECENT_ON_LOCK_SCREEN, newest first. People without a PIN are listed too: they sign in with their password."""
    place, browser = sign_in_place(request, device)
    recent = (RegisterSignIn.objects.filter(device=place, browser=browser, user__is_active=True, user__is_staff=True,
                                            user__staff_profile__isnull=False)
              .select_related("user__staff_profile")[:RECENT_ON_LOCK_SCREEN])
    return [entry.user.staff_profile for entry in recent]


def _pin_key(request, device, staff_id):
    place, browser = sign_in_place(request, device)
    return f"pin-fails:{place.id if place else browser}:{staff_id}"


@device_required
def lock(request):
    """
    GET: the lock screen. It lists the few staff who used this register last (recent_staff); anyone else
    signs in with their password, which lists them next time.
    POST (form) action=lock: sign out and show the lock screen.
    POST {"staff": <Staff id>, "pin": "1234"}: sign that staff member in (only someone the screen lists).
    """
    device = current_device(request)
    if request.method == "GET":
        drawer = open_drawer(device)
        last_sale = Order.objects.filter(channel="store").order_by("-timestamp").values_list("timestamp", flat=True).first()
        staff = recent_staff(request, device)
        next_url = safe_next_url(request, request.GET.get("next")) or reverse("pos")
        return remember_browser(request, render(request, "pos_server/lock.html", {
            "device_name": device.name if device else _("The register"),
            "drawer": drawer,
            "last_sale": timezone.localtime(last_sale) if last_sale and timezone.localdate(last_sale) == timezone.localdate() else None,
            "staff": [{"id": s.id, "name": s.display_name, "pin": bool(s.pin)} for s in staff],
            "next_url": next_url,
            "password_url": f'{reverse("login_view")}?{urlencode({"next": next_url})}',
            "signed_in": staff_name(request.user) if request.user.is_authenticated and request.user.is_staff else None,
        }))
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    if request.POST.get("action") == "lock":
        logout(request)
        return redirect(reverse("register_lock"))
    try:
        body = json.loads(request.body)
        staff_id, pin = int(body["staff"]), str(body["pin"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"message": _("Pick your name and type your PIN.")}, status=400)
    key = _pin_key(request, device, staff_id)
    if cache.get(key, 0) >= PIN_ATTEMPTS:
        return JsonResponse({"message": _("Too many tries. Wait a minute, then try again.")}, status=429)
    staff = next((s for s in recent_staff(request, device) if s.id == staff_id), None)
    if staff is None or not staff.check_pin(pin):
        cache.set(key, cache.get(key, 0) + 1, timeout=PIN_LOCKOUT_SECONDS)
        return JsonResponse({"message": _("That PIN didn't match. Try again.")}, status=403)
    cache.delete(key)
    next_url = safe_next_url(request, body.get("next")) or reverse("pos")
    app = "app.drawer" if next_url.startswith(reverse("cash_drawer")) else "app.register"
    if not can(staff.user, app):
        return JsonResponse({"message": _("Your groups don’t include the cash drawer. Ask a manager.") if app == "app.drawer"
                             else _("Your groups don’t include the register. Ask a manager.")}, status=403)
    login(request, staff.user, backend="django.contrib.auth.backends.ModelBackend")
    record_sign_in(request, device, staff.user)
    drawer = open_drawer(device)
    return remember_browser(request, JsonResponse({
        "name": staff.display_name,
        "drawer": money_text(drawer.opening_amount) if drawer else None,
        "next": next_url,
    }))


# ---------- cash drawer ----------

def drawer_summary(drawer):
    """Totals for an open (or just closed) drawer. Money in cents."""
    payments = OrderPayment.objects.filter(drawer=drawer)
    cash = payments.filter(method=OrderPayment.CASH).aggregate(total=Sum("amount"), count=Count("id"))
    card = payments.filter(method=OrderPayment.CARD).aggregate(total=Sum("amount"), count=Count("id"))
    orders = Order.objects.filter(payments__drawer=drawer).distinct()
    order_stats = Order.objects.filter(pk__in=orders.values("pk")).aggregate(count=Count("id"), total=Sum("total"))
    moves = drawer.movements.aggregate(paid_in=Sum("amount", filter=Q(amount__gt=0)), paid_out=Sum("amount", filter=Q(amount__lt=0)))
    zero = Decimal("0")
    cash_total = cash["total"] or zero
    expected = drawer.opening_amount + cash_total + (moves["paid_in"] or zero) + (moves["paid_out"] or zero)
    count = order_stats["count"] or 0
    return {
        "opening": to_cents(drawer.opening_amount),
        "cashSales": to_cents(cash_total), "cashCount": cash["count"],
        "cardSales": to_cents(card["total"] or zero), "cardCount": card["count"],
        "paidIn": to_cents(moves["paid_in"] or zero), "paidOut": to_cents(-(moves["paid_out"] or zero)),
        "orders": count, "average": to_cents((order_stats["total"] or zero) / count) if count else 0,
        "expected": to_cents(expected),
        "openedAt": timezone.localtime(drawer.opened_at).isoformat(),
        "openedBy": staff_name(drawer.opened_by) if drawer.opened_by else "",
        "box": drawer.box.name if drawer.box_id else None,
    }


def boxes_json() -> list:
    """The store's cash drawers for the screen that opens one: what each should hold (cents; None = not known) and
    the register it is open on, if any."""
    open_on = {s.box_id: s.device.name if s.device else _("Register")
               for s in CashDrawerSession.objects.filter(closed_at__isnull=True, box__isnull=False).select_related("device")}
    return [{"id": box.id, "name": box.name,
             "amount": None if box.amount is None else to_cents(box.amount),
             "standard": None if box.standard_amount is None else to_cents(box.standard_amount),
             "openOn": open_on.get(box.id)}
            for box in CashBox.objects.filter(archived=False)]


def last_close(device):
    """This register's last closed temporary drawer: when, and what is still in it (nothing once it was deposited)."""
    last = (CashDrawerSession.objects.filter(device=device, box__isnull=True, closed_at__isnull=False)
            .select_related("deposit_line").order_by("-closed_at").first())
    if last is None or last.counted_amount is None:
        return None
    line = getattr(last, "deposit_line", None)
    return {"closedAt": timezone.localtime(last.closed_at).isoformat(), "left": to_cents(line.left if line else last.counted_amount)}


def counted_in(body, key):
    """What someone counted: (amount, count). {"count": {"2000": 4, ...}} when they counted coins and notes (the
    amount is worked out here), else the total they typed under `key`."""
    if body.get("count") is not None:
        count = cash.clean_count(body["count"])
        return cash.count_total(count), count
    return to_money(body.get(key)), {}


@register_staff_required(app="app.drawer")
@device_required
def cash_drawer(request):
    """
    GET: the drawer screen.
    POST {"action": "open", "amount": "200.00", "box": <CashBox id, or none for a temporary drawer>} |
         {"action": "move", "amount": "-20.00", "reason": ...} | {"action": "close", "counted": "512.40"}
    Opening and closing take {"count": {"2000": 4, "25": 12}} (coins and notes, pos_server/cash.py) instead of the
    amount. A cash drawer (box) is open on one register at a time; closing it remembers what was counted in it.
    """
    device = current_device(request)
    if request.method == "GET":
        drawer = open_drawer(device)
        record_sign_in(request, device, request.user)  # the drawer shares the register's lock screen
        return remember_browser(request, render(request, "pos_server/drawer.html", {
            "nav": "drawer",
            "device_name": device.name if device else _("Register"),
            "count_groups": cash.count_fields(),
            "boot": {
                "drawer": drawer_summary(drawer) if drawer else None,
                "last": last_close(device),
                "boxes": boxes_json(),
                "next": safe_next_url(request, request.GET.get("next")),
                "user": staff_name(request.user),
                "device": device.name if device else _("Register"),
            },
        }))
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    try:
        body = json.loads(request.body)
        action = body["action"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"message": _("Malformed request")}, status=400)
    with transaction.atomic():
        drawer = CashDrawerSession.objects.select_for_update().filter(device=device, closed_at__isnull=True).first()
        try:
            if action == "open":
                if drawer:
                    return JsonResponse({"message": _("The drawer is already open.")}, status=409)
                amount, count = counted_in(body, "amount")
                box = None
                if body.get("box"):
                    box = CashBox.objects.select_for_update().filter(pk=int(body["box"]), archived=False).first()
                    if box is None:
                        return JsonResponse({"message": _("That cash drawer isn’t there any more. Pick another."),
                                             "boxes": boxes_json()}, status=409)
                    if box.sessions.filter(closed_at__isnull=True).exists():
                        return JsonResponse({"message": _("%(name)s is already open on another register.") % {"name": box.name},
                                             "boxes": boxes_json()}, status=409)
                drawer = CashDrawerSession.objects.create(device=device, opened_by=request.user, opening_amount=amount,
                                                          opening_count=count, box=box,
                                                          opening_expected=box.amount if box else None)
                from switchboard import events as switchboard  # "drawer.opened": after commit, never raises
                switchboard.drawer_opened(drawer)
                return JsonResponse({"drawer": drawer_summary(drawer)})
            if drawer is None:
                return JsonResponse({"message": _("The drawer isn't open.")}, status=409)
            if action == "move":
                if not can(request.user, "act.cash"):
                    return JsonResponse({"message": _("Paying cash in or out isn’t in your groups. Ask a manager.")}, status=403)
                raw = Decimal(str(body.get("amount")))
                amount = to_money(abs(raw)) * (1 if raw > 0 else -1)
                if amount == 0:
                    return JsonResponse({"message": _("Enter an amount.")}, status=400)
                CashMovement.objects.create(drawer=drawer, amount=amount, reason=str(body.get("reason") or "")[:140], user=request.user)
                return JsonResponse({"drawer": drawer_summary(drawer)})
            if action == "close":
                counted, count = counted_in(body, "counted")
                summary = drawer_summary(drawer)
                drawer.counted_amount = counted
                drawer.closing_count = count
                drawer.expected_amount = Decimal(summary["expected"]) / 100
                drawer.closed_at = timezone.now()
                drawer.closed_by = request.user
                drawer.save()
                if drawer.box_id:  # the cash stays in it for the next shift (or until a deposit takes some out)
                    CashBox.objects.filter(pk=drawer.box_id).update(amount=counted)
                from switchboard import events as switchboard  # "drawer.closed", with its variance
                switchboard.drawer_closed(drawer, Decimal(summary["cashSales"]) / 100, summary["orders"])
                summary.update(counted=to_cents(counted), closedAt=timezone.localtime(drawer.closed_at).isoformat(),
                               id=drawer.id, countRows=cash.count_rows(count))
                return JsonResponse({"closed": summary, "boxes": boxes_json(), "last": last_close(device)})
        except (OrderError, ArithmeticError, ValueError, TypeError):
            return JsonResponse({"message": _("Enter a valid amount.")}, status=400)
    return JsonResponse({"message": _("Unknown action")}, status=400)


COUNTS_PER_PAGE = 8


def _difference_text(diff) -> str:
    if not diff:
        return money_text(Decimal("0"))
    return ("+" if diff > 0 else "−") + money_text(abs(diff))


def _difference_kind(diff) -> str:
    return "balanced" if not diff else "over" if diff > 0 else "short"


def count_report(drawer) -> dict:
    """A closed drawer's report, as text for the page and the printout. Expected and counted are what was saved
    when it was closed; the rest is worked out from its payments and cash movements (a closed drawer gets no more)."""
    summary = drawer_summary(drawer)
    cents = lambda key: money_text(Decimal(summary[key]) / 100)  # noqa: E731
    diff = drawer.difference
    rows = [(_("Opening balance"), cents("opening"), ""), (_("Cash sales"), "+" + cents("cashSales"), "")]
    opening_note = ""
    if drawer.opening_expected is not None and drawer.opening_expected != drawer.opening_amount:
        opening_note = _("It was opened with %(counted)s, but %(expected)s was left in it (%(difference)s).") % {
            "counted": money_text(drawer.opening_amount), "expected": money_text(drawer.opening_expected),
            "difference": _difference_text(drawer.opening_amount - drawer.opening_expected)}
    if summary["paidIn"]:
        rows.append((_("Paid in"), "+" + cents("paidIn"), ""))
    if summary["paidOut"]:
        rows.append((_("Paid out"), "−" + cents("paidOut"), ""))
    rows += [(_("Expected in drawer"), money_text(drawer.expected_amount), "strong"),
             (pgettext("drawer", "Counted"), money_text(drawer.counted_amount), "strong last")]
    return {
        "id": drawer.id,
        "device": drawer.place,
        "register": (drawer.device.name if drawer.device else _("Register")) if drawer.box_id else "",
        "opening_note": opening_note,
        "counted_rows": cash.count_rows(drawer.closing_count),
        "deposit": getattr(drawer, "deposit_line", None) and drawer.deposit_line.deposit,
        "opened": date_format(timezone.localtime(drawer.opened_at), "DATETIME_FORMAT"),
        "opened_by": staff_name(drawer.opened_by) if drawer.opened_by else "",
        "closed": date_format(timezone.localtime(drawer.closed_at), "DATETIME_FORMAT"),
        "closed_by": staff_name(drawer.closed_by) if drawer.closed_by else "",
        "rows": rows,
        "difference": _difference_text(diff), "kind": _difference_kind(diff),
        "words": {"balanced": _("Balanced"), "over": _("Over"), "short": _("Short")}[_difference_kind(diff)],
        "moves": [{"amount": _difference_text(m.amount), "reason": m.reason, "who": staff_name(m.user) if m.user else "",
                   "time": date_format(timezone.localtime(m.timestamp), "TIME_FORMAT")}
                  for m in drawer.movements.select_related("user").order_by("timestamp")],
        "facts": [(_("Cash payments"), summary["cashCount"]), (_("Card sales"), cents("cardSales")),
                  (_("Orders"), summary["orders"])],
    }


@register_staff_required(app="app.drawer")
@device_required
def drawer_counts(request):
    """
    GET ?page=&sel=<drawer id>: the closed drawers of every register, newest first, and one of them's report
    (the page's first unless `sel` picks one). Any device with the drawer app can open and print it, so a report
    that couldn't be printed where the drawer was counted is printed somewhere else.
    """
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    closed = (CashDrawerSession.objects.filter(closed_at__isnull=False, counted_amount__isnull=False,
                                               expected_amount__isnull=False)
              .select_related("device", "box", "opened_by", "closed_by").order_by("-closed_at"))
    picked = None
    if request.GET.get("sel", "").isdigit():
        picked = closed.filter(pk=int(request.GET["sel"])).first()
    paginator = Paginator(closed, COUNTS_PER_PAGE)
    if picked and "page" not in request.GET:  # a link straight to a report opens the page of the list it's on
        number = closed.filter(closed_at__gt=picked.closed_at).count() // COUNTS_PER_PAGE + 1
    else:
        number = request.GET.get("page")
    page = paginator.get_page(number)
    if picked is None and page.object_list:
        picked = page.object_list[0]
    today = timezone.localdate()
    counts = []
    for drawer in page.object_list:
        when = timezone.localtime(drawer.closed_at)
        counts.append({
            "id": drawer.id,
            "day": _("Today") if when.date() == today else date_format(when, "D, M j" if when.year == today.year else "M j, Y"),
            "time": date_format(when, "TIME_FORMAT"),
            "device": drawer.place,
            "closed_by": staff_name(drawer.closed_by) if drawer.closed_by else "",
            "difference": _difference_text(drawer.difference), "kind": _difference_kind(drawer.difference),
            "current": picked is not None and drawer.id == picked.id,
        })
    device = current_device(request)
    return render(request, "pos_server/drawer_counts.html", {
        "nav": "drawer",
        "device_name": device.name if device else _("Register"),
        "counts": counts, "page": page,
        "report": count_report(picked) if picked else None,
    })
