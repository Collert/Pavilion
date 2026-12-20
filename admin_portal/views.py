"""
The admin portal (/admin/): the store's back office. Each view says which page it is and which ops need edit or
delete (admin_portal/access.py; groups grant them, users/access.py). Pages follow CLAUDE.md: Django
templates, forms that POST and redirect, static/js/live-page.js to keep them current.
"""
import datetime
import logging
import time

from urllib.parse import quote, urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils import timezone, translation
from django.utils.text import slugify
from django.utils.translation import gettext as _, gettext_lazy as _lazy, ngettext

from catering import flow as catering_flow
from catering.models import CateringMessage, CateringOrder
from catering.payments import PaymentFailed
from inventory.models import Recipe, Restock
from misc_tools.email import EmailError, failed as email_failed, not_sent as email_not_sent, send as send_email
from pavilion.realtime import publish
from pos_server.models import Combo, Component, Condiment, Dish, Disposable, Extra, Ingredient, Menu, Order, ReceiptLog, Refund, Station, Supplier
from pos_server.refunds import RefundError, refund_order
from services.models import Service

from . import branding as branding_data
from . import catering as catering_data
from . import combos as combos_data
from . import audio as audio_data
from . import events as events_data
from . import hours as hours_data
from . import staff as staff_data
from . import shifts as shifts_data
from . import pars as pars_data
from . import requests as requests_data
from . import roles as roles_data
from . import cashdrawers as cashdrawers_data
from . import groups as groups_data
from . import staffcards as staffcards_data
from . import customers as customers_data
from . import coupons as coupons_data
from . import discounts as discounts_data
from . import giftcards as giftcards_data
from . import giftdesigns as giftdesigns_data
from . import email_settings as email_data
from . import notifications as notifications_data
from . import languages as languages_data
from . import store_info as store_info_data
from . import library as library_data
from . import screens as screens_data
from . import stations as stations_data
from . import components as components_data
from . import condiments as condiments_data
from . import dashboard as dashboard_data
from . import dishes as dishes_data
from . import disposables as disposables_data
from . import ingredients as ingredients_data
from . import menus as menus_data
from . import orders as orders_data
from . import recipes as recipes_data
from . import reports as reports_data
from . import restocks as restocks_data
from . import services as services_data
from users.access import can

from .access import admin_page, page_perms
from .models import StoreSettings
from .nav import rail

logger = logging.getLogger(__name__)


def page(request, template, active, context=None):
    """Render an admin page with the rail and everything the layout needs."""
    user = request.user
    full_name = user.get_full_name() or user.username
    return render(request, template, {
        "rail": rail(active, user), "active": active, "store": StoreSettings.load(), "perm": page_perms(user, active),
        "me": {"name": full_name, "initial": full_name[:1].upper(), "role": _("Owner") if user.is_superuser else _("Staff")},
        "now_ms": int(time.time() * 1000),
        **(context or {}),
    })


@admin_page("home")
def home(request):
    data = dashboard_data.dashboard(request.GET.get("range", "today"), request.GET.get("open") == "1")
    now = timezone.localtime()
    greeting = _("Good morning") if now.hour < 12 else _("Good afternoon") if now.hour < 17 else _("Good evening")
    return page(request, "admin_portal/home.html", "home", {
        "d": data, "greeting": greeting, "first_name": request.user.first_name or request.user.username})


@admin_page("reports")
def reports(request):
    today = timezone.localdate()
    try:
        year, month = (int(part) for part in request.GET.get("month", "").split("-"))
        datetime.date(year, month, 1)
    except (ValueError, TypeError):
        year, month = today.year, today.month
    view = "calendar" if request.GET.get("view") == "calendar" else "table"
    return page(request, "admin_portal/reports.html", "reports", {
        "r": reports_data.month_report(year, month), "view": view})


@admin_page("reports")
def report_day(request, day):
    day = _parse_day(day)
    if not day:
        last = reports_data.last_business_day()
        if not last:
            return redirect("admin_reports")
        return redirect("admin_report_day", day=last.isoformat())
    earlier, later = reports_data.neighbours(day)
    return page(request, "admin_portal/report_day.html", "reports", {
        "r": reports_data.day_report(day), "earlier": earlier, "later": later})


@admin_page("reports")
def report_day_csv(request, day):
    day = _parse_day(day)
    if not day:
        raise Http404
    response = HttpResponse(reports_data.day_csv(reports_data.day_report(day)), content_type="text/csv")
    name = slugify(StoreSettings.load().name) or "report"
    response["Content-Disposition"] = f'attachment; filename="{name}-{day.isoformat()}.csv"'
    return response


def _parse_day(text):
    try:
        return datetime.date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


# ---------- retail orders ----------

@admin_page("retail")
def orders(request):
    try:
        page_number = int(request.GET.get("page", 1))
    except ValueError:
        page_number = 1
    data = orders_data.order_list(request.GET.get("date", "today"), request.GET.get("status", "all"),
                                  request.GET.get("q", ""), page_number,
                                  attribution=request.GET.get("attribution", ""))
    return page(request, "admin_portal/orders.html", "retail", {"o": data})


@admin_page("retail")
def order_detail(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    context = {"d": orders_data.order_page(order), "sheet": request.GET.get("sheet", "")}
    context["d"]["can_refund"] = context["d"]["can_refund"] and can(request.user, "act.refund")
    if context["sheet"] == "send":
        channel = request.GET.get("svc", ReceiptLog.EMAIL)
        context["send"] = {"svc": channel if channel in {key for key, _label, on in SEND_CHANNELS if on} else ReceiptLog.EMAIL,
                           "to": request.GET.get("to", context["d"]["email"]), "channels": SEND_CHANNELS}
    elif context["sheet"] == "refund" and context["d"]["can_refund"]:
        picks = {}
        for key, value in request.GET.items():
            if key.startswith("q_") and key[2:].isdigit() and value.lstrip("-").isdigit():
                picks[int(key[2:])] = int(value)
        context["refund"] = orders_data.refund_sheet(order, request.GET.get("mode", "whole"), picks,
                                                     request.GET.get("reason", ""), request.GET.get("to", ""))
    else:
        context["sheet"] = ""
    return page(request, "admin_portal/order.html", "retail", context)


# (channel, label, enabled): email works; the rest are placeholders until those integrations exist
SEND_CHANNELS = [(ReceiptLog.EMAIL, _lazy("Email"), True), (ReceiptLog.SMS, _lazy("Text"), False),
                 (ReceiptLog.WHATSAPP, _lazy("WhatsApp"), False), (ReceiptLog.TELEGRAM, _lazy("Telegram"), False),
                 (ReceiptLog.MESSENGER, _lazy("Messenger"), False)]


@admin_page("retail", edit="*")
@require_POST
def order_note(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    order.staff_note = request.POST.get("note", "").strip()[:2000]
    order.save(update_fields=["staff_note"])
    messages.success(request, _("Note saved."))
    return redirect("admin_order", order_id=order.id)


@admin_page("retail", edit="*")
@require_POST
def order_send(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    to = request.POST.get("to", "").strip()
    back = redirect(f"{reverse('admin_order', args=[order.id])}?sheet=send&to={quote(to)}")
    try:
        validate_email(to)
    except ValidationError:
        messages.error(request, _("Enter an email address."))
        return back
    try:
        from misc_tools.email import language_for
        lang = language_for(to, user=order.customer, fallback=settings.LANGUAGE_CODE)
        with translation.override(lang):
            data = orders_data.receipt_data(order, StoreSettings.load().name)
        sent = send_email("receipt", to, data, language=lang)
    except EmailError as e:
        messages.error(request, _("The receipt wasn't sent: %(error)s") % {"error": e})
        return back
    if not sent:
        messages.error(request, email_not_sent())
        return back
    ReceiptLog.objects.create(order=order, channel=ReceiptLog.EMAIL, to=to, by=request.user)
    if not order.email:
        order.email = to
        order.save(update_fields=["email"])
    messages.success(request, _("Receipt emailed to %(to)s.") % {"to": to})
    return redirect("admin_order", order_id=order.id)


@admin_page("retail", action="act.refund")
@require_POST
def order_refund(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    whole = request.POST.get("mode", "whole") != "items"
    picks = {int(k[2:]): v for k, v in request.POST.items() if k.startswith("q_") and k[2:].isdigit()}
    try:
        refund = refund_order(order, picks=picks, whole=whole, reason=request.POST.get("reason", ""),
                              to=request.POST.get("to", Refund.ORIGINAL), user=request.user)
    except RefundError as e:
        messages.error(request, str(e))
        query = urlencode({k: v for k, v in request.POST.items() if k != "csrfmiddlewaretoken"})
        return redirect(f"{reverse('admin_order', args=[order.id])}?sheet=refund&{query}")
    where = _("in cash") if refund.to == Refund.CASH else _("to the original payment")
    messages.success(request, _("%(amount)s refunded %(where)s.") % {"amount": f"${refund.amount:.2f}", "where": where})
    return redirect("admin_order", order_id=order.id)


@admin_page("retail", edit="*")
@require_POST
def order_print(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    ReceiptLog.objects.create(order=order, channel=ReceiptLog.PRINT, by=request.user)
    return redirect("admin_order_receipt", order_id=order.id)


@admin_page("retail")
def order_receipt(request, order_id):
    order = get_object_or_404(Order, pk=order_id)
    return render(request, "admin_portal/receipt.html", {"d": orders_data.order_page(order), "store": StoreSettings.load()})


# ---------- menus ----------

@admin_page("menus")
def menus(request):
    return page(request, "admin_portal/menus.html", "menus", {"m": menus_data.menu_list()})


@admin_page("menus", edit={"save"})
def menu_new(request):
    """The menu editor for a new one: nothing is created until Save."""
    return _menu_editor(request, menus_data.new_menu())


@admin_page("menus", edit={"save"}, delete={"delete"})
def menu_edit(request, menu_id):
    """
    The menu editor: one form (items, schedule and display tabs) with Save. Its state travels in a hidden `state`
    field (admin_portal/menus.py); POST merges the fields on screen and applies `op` (tab:…, toggle:…, add_rule:…,
    page:…, preview...) without saving. Save writes it (and publishes a draft); Back asks first when it's unsaved.
    """
    return _menu_editor(request, get_object_or_404(Menu, pk=menu_id))


def _menu_editor(request, menu):
    store = StoreSettings.load().name

    def show(draft, leave_ask=False):
        context = menus_data.editor(menu, draft, leave_ask)
        tab = draft["ui"]["tab"]
        if tab == "items":
            context["c"] = menus_data.catalog(draft, draft["ui"]["group"], draft["ui"]["q"])
        elif tab == "schedule":
            context["s"] = menus_data.schedule_tab(draft, menu)
        else:
            context["v"] = menus_data.display_tab(draft, menu, store)
        return page(request, "admin_portal/menu.html", "menus", context)

    if request.method != "POST":
        draft = menus_data.draft_from_menu(menu)
        if request.GET.get("tab") in menus_data.TABS:
            draft["ui"]["tab"] = request.GET["tab"]
        return show(draft)
    op = _saved_only(request, menu)
    draft = menus_data.merge_post(menus_data.load_state(request.POST, menu), request.POST, menu)
    if op == "delete":
        menu.delete()
        publish("menus")
        messages.success(request, _("%(menu)s deleted.") % {"menu": menu.title})
        return redirect("admin_menus")
    if op == "leave":
        if not menus_data.is_dirty(draft, menu):
            return redirect("admin_menus")
        return show(draft, leave_ask=True)
    if op == "save":
        issues = menus_data.problems(draft, menu)
        if issues:
            messages.error(request, issues[0])
            return show(draft)
        published = menu.draft
        menus_data.save_draft(draft, menu)
        publish("menus")
        publish("inventory")  # the register refetches its catalog on this
        messages.success(request, (_("%(menu)s saved and published") if published else _("%(menu)s saved")) % {"menu": menu.title})
        return redirect(reverse("admin_menu", args=[menu.id]) + f"?tab={draft['ui']['tab']}")
    return show(menus_data.apply_op(draft, op, request.POST, menu))


@admin_page("menus", edit="*")
@require_POST
def menu_action(request, menu_id):
    """The list's priority arrows (POST `action` up or down)."""
    menu = get_object_or_404(Menu, pk=menu_id)
    action = request.POST.get("action")
    if action in ("up", "down"):
        ordered = list(Menu.objects.all())
        i = ordered.index(menu)
        j = i - 1 if action == "up" else i + 1
        if 0 <= j < len(ordered):
            ordered[i], ordered[j] = ordered[j], ordered[i]
            for position, m in enumerate(ordered):
                if m.position != position:
                    Menu.objects.filter(pk=m.pk).update(position=position)
        publish("menus")
    return redirect("admin_menus")


def _saved_only(request, obj, ops=("archive", "restore", "duplicate", "delete")):
    """The posted op, or "preview" for one that needs a saved row (a new item exists only once it's saved)."""
    op = request.POST.get("op", "")
    return "preview" if not obj.pk and op in ops else op


# ---------- dishes ----------

@admin_page("dishes")
def dishes(request):
    data = dishes_data.dish_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/dishes.html", "dishes", {"l": data, "has_stations": Station.objects.filter(archived=False).exists()})


@admin_page("dishes", edit={"save"})
def dish_new(request):
    """The dish editor for a new one: nothing is created until Save."""
    dish = dishes_data.new_dish()
    if dish is None:
        messages.error(request, _("Add a station first: every dish is made at one."))
        return redirect("admin_dishes")
    return _dish_editor(request, dish)


@admin_page("dishes", edit={"duplicate", "save"}, delete={"archive", "restore"})
def dish_edit(request, dish_id):
    """
    The dish editor: one form. GET shows the saved dish. POST sends the whole form back with `op`: Save writes
    it; Duplicate saves the edited copy as a new dish; Archive / Restore act on the saved dish; Back asks first
    when there are unsaved changes; anything else (adding or removing rows, a changed field) shows the draft
    again with the sums worked out, without saving.
    """
    return _dish_editor(request, get_object_or_404(dishes_data.editor_queryset(), pk=dish_id))


def _dish_editor(request, dish):
    if request.method != "POST":
        return page(request, "admin_portal/dish.html", "dishes", {"e": dishes_data.editor(dish, dishes_data.draft_from_dish(dish))})

    op = _saved_only(request, dish)
    draft = dishes_data.draft_from_post(request.POST)
    photo = bool(request.POST.get("photo_pending"))  # a photo chosen but not saved yet
    if op == "archive":
        dish.archived = True
        dish.save(update_fields=["archived"])
        dish.menu.clear()
        _dishes_changed()
        messages.success(request, _("%(dish)s archived") % {"dish": dish.title})
        return redirect("admin_dishes")
    if op == "restore":
        dish.archived = False
        dish.save(update_fields=["archived"])
        _dishes_changed()
        messages.success(request, _("%(dish)s is back. Add it to a menu to sell it.") % {"dish": dish.title})
        return redirect("admin_dish", dish_id=dish.id)
    if op == "leave":
        if not photo and not dishes_data.is_dirty(draft, dish):
            return redirect("admin_dishes")
        return page(request, "admin_portal/dish.html", "dishes", {"e": dishes_data.editor(dish, draft, leave_ask=True, photo_pending=photo)})
    if op in ("save", "duplicate"):
        issues = dishes_data.problems(draft)
        if issues:
            messages.error(request, issues[0])
        else:
            if op == "duplicate":
                draft["title"] = (_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140]
                draft["menus"] = []
                for row in draft["parts"] + draft["groups"] + [o for g in draft["groups"] for o in g["options"]]:
                    row["id"] = ""
                target = Dish(image=dish.image)
            else:
                target = dish
            target = dishes_data.save_draft(draft, target)
            _save_photo(request, target)
            _dishes_changed()
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate"
                             else _("%(dish)s saved") % {"dish": target.title})
            return redirect("admin_dish", dish_id=target.id)
    draft = dishes_data.apply_op(draft, op, request.POST)
    return page(request, "admin_portal/dish.html", "dishes", {"e": dishes_data.editor(dish, draft, photo_pending=photo)})


def _dishes_changed():
    publish("menus")
    publish("inventory")  # the register refetches its catalog on this


# ---------- combos ----------

@admin_page("combos")
def combos(request):
    data = combos_data.combo_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/combos.html", "combos", {"l": data})


@admin_page("combos", edit={"save"})
def combo_new(request):
    """The combo editor for a new one: nothing is created until Save."""
    return _combo_editor(request, combos_data.new_combo())


@admin_page("combos", edit={"duplicate", "save"}, delete={"archive", "restore"})
def combo_edit(request, combo_id):
    """The combo editor, one form like the dish editor (see dish_edit for the `op`s)."""
    return _combo_editor(request, get_object_or_404(Combo.objects.prefetch_related("menu", "slots__options__dish"), pk=combo_id))


def _save_photo(request, target):
    """Save the editor's chosen photo (a dish's or a combo's) to `target.image`, if one was sent."""
    upload = request.FILES.get("photo")
    if not upload:
        return
    try:
        forms.ImageField().clean(upload)
    except ValidationError:
        messages.error(request, _("That file isn't a picture we can use."))
    else:
        target.image.save(upload.name, upload, save=True)


def _combo_editor(request, combo):
    if request.method != "POST":
        return page(request, "admin_portal/combo.html", "combos", {"e": combos_data.editor(combo, combos_data.draft_from_combo(combo))})
    op = _saved_only(request, combo)
    draft = combos_data.draft_from_post(request.POST)
    photo = bool(request.POST.get("photo_pending"))  # a photo chosen but not saved yet
    if op == "archive":
        combo.archived = True
        combo.save(update_fields=["archived"])
        combo.menu.clear()
        _dishes_changed()
        messages.success(request, _("%(combo)s archived") % {"combo": combo.title})
        return redirect("admin_combos")
    if op == "restore":
        combo.archived = False
        combo.save(update_fields=["archived"])
        _dishes_changed()
        messages.success(request, _("%(combo)s is back. Add it to a menu to sell it.") % {"combo": combo.title})
        return redirect("admin_combo", combo_id=combo.id)
    draft = combos_data.apply_op(draft, op, request.POST)
    if op == "leave":
        if not photo and not combos_data.is_dirty(draft, combo):
            return redirect("admin_combos")
        return page(request, "admin_portal/combo.html", "combos", {"e": combos_data.editor(combo, draft, leave_ask=True, photo_pending=photo)})
    if op in ("save", "duplicate"):
        if combos_data.problems(draft):
            messages.error(request, _("Fix the marked choices first."))
        else:
            if op == "duplicate":
                draft["title"] = (_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140]
                draft["active"] = False
                for row in draft["slots"] + [o for s in draft["slots"] for o in s["options"]]:
                    row["id"] = ""
                target = Combo(image=combo.image)
            else:
                target = combo
            target = combos_data.save_draft(draft, target)
            _save_photo(request, target)
            _dishes_changed()
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate"
                             else _("%(combo)s saved") % {"combo": target.title})
            return redirect("admin_combo", combo_id=target.id)
    return page(request, "admin_portal/combo.html", "combos", {"e": combos_data.editor(combo, draft, photo_pending=photo)})


# ---------- recipes ----------

@admin_page("recipes")
def recipes(request):
    data = recipes_data.recipe_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/recipes.html", "recipes", {"l": data})


@admin_page("recipes", edit={"save"})
def recipe_new(request):
    """The recipe editor for a new one: nothing is created until Save."""
    return _recipe_editor(request, recipes_data.new_recipe())


@admin_page("recipes", edit={"save"}, delete={"delete"})
def recipe_edit(request, recipe_id):
    """The recipe editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _recipe_editor(request, get_object_or_404(Recipe, pk=recipe_id))


def _recipe_editor(request, recipe):
    if request.method != "POST":
        return page(request, "admin_portal/recipe.html", "recipes", {"e": recipes_data.editor(recipe, recipes_data.draft_from_recipe(recipe))})
    op = _saved_only(request, recipe)
    draft = recipes_data.apply_op(recipes_data.draft_from_post(request.POST), op, request.POST)
    if op == "leave":
        if not recipes_data.is_dirty(draft, recipe):
            return redirect("admin_recipes")
        return page(request, "admin_portal/recipe.html", "recipes", {"e": recipes_data.editor(recipe, draft, leave_ask=True)})
    if op == "delete":
        recipe.delete()
        publish("inventory")
        messages.success(request, _("%(recipe)s deleted") % {"recipe": draft["title"] or recipe})
        return redirect("admin_recipes")
    if op == "save":
        issues = recipes_data.problems(draft)
        if issues:
            messages.error(request, issues[0])
        else:
            recipes_data.save_draft(draft, recipe)
            publish("inventory")  # Cookery refetches on this
            messages.success(request, _("%(recipe)s saved") % {"recipe": recipe.title})
            return redirect("admin_recipe", recipe_id=recipe.id)
    return page(request, "admin_portal/recipe.html", "recipes", {"e": recipes_data.editor(recipe, draft)})


# ---------- services ----------

@admin_page("services")
def services(request):
    data = services_data.service_list(request.GET.get("q", ""), request.GET.get("cat", "all"), request.GET.get("show", ""))
    return page(request, "admin_portal/services.html", "services", {"l": data})


@admin_page("services", edit={"save"})
def service_new(request):
    """The service editor for a new one: nothing is created until Save."""
    return _service_editor(request, services_data.new_service())


@admin_page("services", edit={"duplicate", "save"}, delete={"archive", "restore"})
def service_edit(request, service_id):
    """The service editor, one form like the combo editor (Save; other buttons post an `op` and show the draft)."""
    return _service_editor(request, get_object_or_404(Service, pk=service_id))


def _service_editor(request, service):
    if request.method != "POST":
        return page(request, "admin_portal/service.html", "services", {"e": services_data.editor(service, services_data.draft_from_service(service))})
    op = _saved_only(request, service)
    draft = services_data.draft_from_post(request.POST)
    if op in ("archive", "restore"):
        service.archived = op == "archive"
        service.save(update_fields=["archived"])
        if op == "archive":
            messages.success(request, _("%(service)s archived") % {"service": service.title})
            return redirect("admin_services")
        messages.success(request, _("%(service)s is back") % {"service": service.title})
        return redirect("admin_service", service_id=service.id)
    if op == "leave":
        if not services_data.is_dirty(draft, service):
            return redirect("admin_services")
        return page(request, "admin_portal/service.html", "services", {"e": services_data.editor(service, draft, leave_ask=True)})
    if op in ("save", "duplicate"):
        issue = services_data.problems(draft)
        if issue:
            messages.error(request, issue)
        else:
            if op == "duplicate":
                draft["title"] = (_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140]
                draft["active"] = False
                target = Service()
            else:
                target = service
            services_data.save_draft(draft, target)
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate"
                             else _("%(service)s saved") % {"service": target.title})
            return redirect("admin_service", service_id=target.id)
    return page(request, "admin_portal/service.html", "services", {"e": services_data.editor(service, draft)})


# ---------- components ----------

@admin_page("components")
def components(request):
    data = components_data.component_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/components.html", "components", {"l": data})


@admin_page("components", edit={"save"})
def component_new(request):
    """The component editor for a new one: nothing is created until Save."""
    component = Component(title="", unit_of_measurement="ea", category="other", crafting_option="craft")
    return _component_editor(request, component)


@admin_page("components", edit={"duplicate", "save"}, delete={"archive", "restore"})
def component_edit(request, component_id):
    """The component editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _component_editor(request, get_object_or_404(Component, pk=component_id))


def _component_editor(request, component):
    if request.method != "POST":
        draft = components_data.draft_from_component(component)
        return page(request, "admin_portal/component.html", "components", {"e": components_data.editor(component, draft)})
    op = _saved_only(request, component)
    draft = components_data.apply_op(components_data.draft_from_post(request.POST), op, request.POST, component)
    if op == "archive":
        parts, addons = components_data.usage(component)
        if parts or addons:
            messages.error(request, _("Take it out of its dishes first."))
        else:
            component.archived = True
            component.save(update_fields=["archived"])
            _dishes_changed()
            messages.success(request, _("%(component)s archived") % {"component": component.title})
            return redirect("admin_components")
    elif op == "restore":
        component.archived = False
        component.save(update_fields=["archived"])
        _dishes_changed()
        messages.success(request, _("%(component)s is back") % {"component": component.title})
        return redirect("admin_component", component_id=component.id)
    elif op == "leave":
        if not components_data.is_dirty(draft, component):
            return redirect("admin_components")
        return page(request, "admin_portal/component.html", "components", {"e": components_data.editor(component, draft, leave_ask=True)})
    elif op in ("save", "duplicate"):
        target = Component() if op == "duplicate" else component
        if op == "duplicate":
            draft.update(title=(_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140], recipe="", inventory="0",
                         inventory_was="0", offer=[])
        issue = components_data.problems(draft, target)
        if issue:
            messages.error(request, issue)
        else:
            components_data.save_draft(draft, target, copy_of=component if op == "duplicate" else None)
            _dishes_changed()
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate"
                             else _("%(component)s saved") % {"component": target.title})
            return redirect("admin_component", component_id=target.id)
    return page(request, "admin_portal/component.html", "components", {"e": components_data.editor(component, draft)})


# ---------- ingredients ----------

@admin_page("ingredients")
def ingredients(request):
    data = ingredients_data.ingredient_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/ingredients.html", "ingredients", {"l": data})


@admin_page("ingredients", edit={"save"})
def ingredient_new(request):
    """The ingredient editor for a new one: nothing is created until Save."""
    return _ingredient_editor(request, ingredients_data.new_ingredient())


@admin_page("ingredients", edit={"duplicate", "save"}, delete={"archive", "restore"})
def ingredient_edit(request, ingredient_id):
    """The ingredient editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _ingredient_editor(request, get_object_or_404(Ingredient.objects.select_related("supplier"), pk=ingredient_id))


def _ingredient_editor(request, ingredient):
    if request.method != "POST":
        draft = ingredients_data.draft_from_ingredient(ingredient)
        return page(request, "admin_portal/ingredient.html", "ingredients", {"e": ingredients_data.editor(ingredient, draft)})
    op = _saved_only(request, ingredient)
    draft = ingredients_data.draft_from_post(request.POST)
    if op == "archive":
        if ingredients_data.uses(ingredient):
            messages.error(request, _("Take it out of its recipes and components first."))
        else:
            ingredient.archived = True
            ingredient.save(update_fields=["archived"])
            messages.success(request, _("%(ingredient)s archived") % {"ingredient": ingredient.title})
            return redirect("admin_ingredients")
    elif op == "restore":
        ingredient.archived = False
        ingredient.save(update_fields=["archived"])
        messages.success(request, _("%(ingredient)s is back") % {"ingredient": ingredient.title})
        return redirect("admin_ingredient", ingredient_id=ingredient.id)
    elif op == "leave":
        if not ingredients_data.is_dirty(draft, ingredient):
            return redirect("admin_ingredients")
        return page(request, "admin_portal/ingredient.html", "ingredients", {"e": ingredients_data.editor(ingredient, draft, leave_ask=True)})
    elif op in ("save", "duplicate"):
        target = Ingredient() if op == "duplicate" else ingredient
        if op == "duplicate":
            draft.update(title=(_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140], inventory="0", inventory_was="0")
        issue = ingredients_data.problems(draft, target)
        if issue:
            messages.error(request, issue)
        else:
            ingredients_data.save_draft(draft, target)
            _dishes_changed()  # component and dish costs, allergens and diets follow the ingredient
            changed = ingredients_data.component_costs_changed(target)
            if op == "duplicate":
                messages.success(request, _("Duplicated. Editing the copy now"))
            elif changed:
                messages.success(request, ngettext("%(ingredient)s saved. %(n)d component updated", "%(ingredient)s saved. %(n)d components updated", changed)
                                 % {"ingredient": target.title, "n": changed})
            else:
                messages.success(request, _("%(ingredient)s saved") % {"ingredient": target.title})
            return redirect("admin_ingredient", ingredient_id=target.id)
    return page(request, "admin_portal/ingredient.html", "ingredients", {"e": ingredients_data.editor(ingredient, draft)})


# ---------- condiments ----------

@admin_page("condiments")
def condiments(request):
    data = condiments_data.condiment_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/condiments.html", "condiments", {"l": data})


@admin_page("condiments", edit={"save"})
def condiment_new(request):
    """The condiment editor for a new one: nothing is created until Save."""
    return _condiment_editor(request, condiments_data.new_condiment())


@admin_page("condiments", edit={"duplicate", "save"}, delete={"archive", "restore"})
def condiment_edit(request, condiment_id):
    """The condiment editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _condiment_editor(request, get_object_or_404(Condiment.objects.select_related("component__storage", "component__recipe"), pk=condiment_id))


def _condiment_editor(request, condiment):
    if request.method != "POST":
        draft = condiments_data.draft_from_condiment(condiment)
        return page(request, "admin_portal/condiment.html", "condiments", {"e": condiments_data.editor(condiment, draft)})
    op = _saved_only(request, condiment)
    draft = condiments_data.apply_op(condiments_data.draft_from_post(request.POST), op)
    if op in ("archive", "restore"):
        component = condiment.component
        component.archived = op == "archive"
        component.save(update_fields=["archived"])
        if op == "archive":
            Extra.objects.filter(component=component).delete()  # off every dish
            _dishes_changed()
            messages.success(request, _("%(condiment)s archived") % {"condiment": component.title})
            return redirect("admin_condiments")
        messages.success(request, _("%(condiment)s is back. Pick the dishes to suggest it with.") % {"condiment": component.title})
        return redirect("admin_condiment", condiment_id=condiment.id)
    if op == "leave":
        if not condiments_data.is_dirty(draft, condiment):
            return redirect("admin_condiments")
        return page(request, "admin_portal/condiment.html", "condiments", {"e": condiments_data.editor(condiment, draft, leave_ask=True)})
    if op in ("save", "duplicate"):
        target = Condiment() if op == "duplicate" else condiment
        if op == "duplicate":
            # A new component (and, if bought, its own ingredient) for the copy; a recipe makes one thing
            draft.update(title=(_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140], inventory="0", inventory_was="0", recipe="")
        issue = condiments_data.problems(draft, target)
        if issue:
            messages.error(request, issue)
        else:
            condiments_data.save_draft(draft, target)
            _dishes_changed()
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate"
                             else _("%(condiment)s saved") % {"condiment": target.component.title})
            return redirect("admin_condiment", condiment_id=target.id)
    return page(request, "admin_portal/condiment.html", "condiments", {"e": condiments_data.editor(condiment, draft)})


# ---------- disposables ----------

@admin_page("disposables")
def disposables(request):
    data = disposables_data.disposable_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/disposables.html", "disposables", {"l": data})


@admin_page("disposables", edit={"save"})
def disposable_new(request):
    """The disposable editor for a new one: nothing is created until Save."""
    return _disposable_editor(request, disposables_data.new_disposable())


@admin_page("disposables", edit={"duplicate", "save"}, delete={"archive", "restore"})
def disposable_edit(request, disposable_id):
    """The disposable editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _disposable_editor(request, get_object_or_404(Disposable.objects.select_related("ingredient__supplier", "ingredient__storage"), pk=disposable_id))


def _disposable_editor(request, disposable):
    if request.method != "POST":
        draft = disposables_data.draft_from_disposable(disposable)
        return page(request, "admin_portal/disposable.html", "disposables", {"e": disposables_data.editor(disposable, draft)})
    op = _saved_only(request, disposable)
    draft = disposables_data.apply_op(disposables_data.draft_from_post(request.POST), op)
    if op in ("archive", "restore"):
        ingredient = disposable.ingredient
        ingredient.archived = op == "archive"
        ingredient.save(update_fields=["archived"])
        if op == "archive":
            messages.success(request, _("%(item)s archived") % {"item": disposable.title})
            return redirect("admin_disposables")
        messages.success(request, _("%(item)s is back") % {"item": disposable.title})
        return redirect("admin_disposable", disposable_id=disposable.id)
    if op == "leave":
        if not disposables_data.is_dirty(draft, disposable):
            return redirect("admin_disposables")
        return page(request, "admin_portal/disposable.html", "disposables", {"e": disposables_data.editor(disposable, draft, leave_ask=True)})
    if op in ("save", "duplicate"):
        target = Disposable() if op == "duplicate" else disposable
        if op == "duplicate":  # its own ingredient, with nothing on hand
            draft.update(title=(_("%(name)s (copy)") % {"name": draft["title"].strip()})[:140], inventory="0", inventory_was="0")
        issue = disposables_data.problems(draft, target)
        if issue:
            messages.error(request, issue)
        else:
            disposables_data.save_draft(draft, target)
            messages.success(request, _("Duplicated. Editing the copy now") if op == "duplicate" else _("%(item)s saved") % {"item": target.title})
            return redirect("admin_disposable", disposable_id=target.id)
    return page(request, "admin_portal/disposable.html", "disposables", {"e": disposables_data.editor(disposable, draft)})


# ---------- restocks ----------

@admin_page("restocks", edit="*")
def restocks(request):
    if request.method == "POST":  # "Draft order" for a supplier with items under par
        supplier = get_object_or_404(Supplier, pk=request.POST.get("supplier"))
        restock = restocks_data.draft_order(supplier, request.user)
        messages.success(request, _("Drafted %(number)s from %(supplier)s") % {"number": restock.number, "supplier": supplier.name})
        return redirect("admin_restock", restock_id=restock.id)
    data = restocks_data.restock_list(request.GET.get("q", ""), request.GET.get("show", "all"))
    return page(request, "admin_portal/restocks.html", "restocks", {"l": data})


@admin_page("restocks", edit={"save"})
def restock_new(request):
    """The restock editor for a new order: nothing is created until Save (a receipt can be added after)."""
    restock = restocks_data.new_restock()
    if restock is None:
        messages.error(request, _("Add a supplier on an ingredient first."))
        return redirect("admin_restocks")
    return _restock_editor(request, restock)


@admin_page("restocks", edit={"duplicate", "remove_receipt", "save"}, delete={"delete"})
def restock_edit(request, restock_id):
    """The restock editor, one form like the dish editor (Save; other buttons post an `op` and show the draft)."""
    return _restock_editor(request, get_object_or_404(Restock.objects.select_related("supplier"), pk=restock_id))


def _restock_editor(request, restock):
    if request.method != "POST":
        return page(request, "admin_portal/restock.html", "restocks", {"e": restocks_data.editor(restock, restocks_data.draft_from_restock(restock))})
    op = _saved_only(request, restock, ("delete", "duplicate", "remove_receipt"))
    # A receipt is kept as soon as it's picked (it isn't part of the draft); a new order takes one once it's saved
    if request.FILES.get("receipt") and restock.pk:
        upload = request.FILES["receipt"]
        if upload.size > 20 * 1024 * 1024:
            messages.error(request, _("That file is too big (20 MB at most)."))
        else:
            restock.receipt.save(upload.name, upload, save=True)
    if op == "remove_receipt" and restock.receipt:
        restock.receipt.delete(save=True)
    draft = restocks_data.apply_op(restocks_data.draft_from_post(request.POST), op, request.POST, restock)
    if op == "delete":
        if restock.status == Restock.DELIVERED:
            messages.error(request, _("Delivered orders stay on record."))
        else:
            number = restock.number
            restock.delete()
            messages.success(request, _("%(number)s deleted") % {"number": number})
            return redirect("admin_restocks")
    elif op == "duplicate":
        copy = restocks_data.copy_as_draft(restock, request.user)
        messages.success(request, _("Copied into a new draft, %(number)s") % {"number": copy.number})
        return redirect("admin_restock", restock_id=copy.id)
    elif op == "leave":
        if not restocks_data.is_dirty(draft, restock):
            return redirect("admin_restocks")
        return page(request, "admin_portal/restock.html", "restocks", {"e": restocks_data.editor(restock, draft, leave_ask=True)})
    elif op == "save":
        issue = restocks_data.problems(draft, restock)
        if issue:
            messages.error(request, issue)
        else:
            taken = restocks_data.save_draft(draft, restock, request.user)
            if taken:
                _dishes_changed()  # stock and costs moved
                messages.success(request, ngettext("Stock added for %(n)d item", "Stock added for %(n)d items", taken) % {"n": taken})
            else:
                messages.success(request, _("%(number)s saved") % {"number": restock.number})
            return redirect("admin_restock", restock_id=restock.id)
    return page(request, "admin_portal/restock.html", "restocks", {"e": restocks_data.editor(restock, draft)})


# ---------- catering ----------

def _catering_page(request, tab, order, draft=None, sheet=""):
    data = catering_data.inbox(tab, order, request.GET.get("attribution", ""))
    order = data["selected"]
    return page(request, "admin_portal/catering.html", "catering", {
        "c": data, "d": catering_data.detail(order, request.user, draft, sheet) if order else None, "view": "orders"})


def _catering_tab(request, default="new"):
    tab = request.GET.get("tab", "")
    return tab if tab in dict((key, 1) for key, *_rest in catering_data.TABS) else default


@admin_page("catering")
def catering(request):
    return _catering_page(request, _catering_tab(request), None)


@admin_page("catering", edit={"accept", "finish", "keep", "reject", "remind", "reply", "send"})
def catering_order(request, order_id):
    """One catering order. POST ops: reply, accept, reject, remind, finish, keep, send (the proposed changes), and
    the editing draft's buttons (anything else), which come back as the page with the draft."""
    order = get_object_or_404(CateringOrder, pk=order_id)
    tab = _catering_tab(request, catering_data.tab_of(order.status))
    if request.method != "POST":
        editing = request.GET.get("edit") == "1" and order.status in (CateringOrder.NEW, CateringOrder.WAITING)
        draft = catering_data.draft_from_order(order) if editing else None
        return _catering_page(request, tab, order, draft, request.GET.get("sheet", ""))
    op, post, first = request.POST.get("op", ""), request.POST, order.first_name
    editor_ops = ("preview", "less", "more", "hless", "hmore", "remove", "undo", "add_kind", "add")
    if op.partition(":")[0] in editor_ops:
        draft = catering_data.apply_op(catering_data.draft_from_post(post), op, order)
        return _catering_page(request, tab, order, draft)
    try:
        if op == "reply":
            catering_flow.write(order, CateringMessage.STAFF, post.get("text", ""), request.user, request)
            messages.success(request, _("Sent to %(name)s.") % {"name": first})
        elif op == "accept":
            catering_flow.accept(order, request.user, post.get("message", ""), request)
            messages.success(request, _("Accepted. %(total)s charged and %(name)s gets a confirmation.") % {"total": catering_data.money(order.charged), "name": first})
            tab = "upcoming"
        elif op == "reject":
            was_new = order.status == CateringOrder.NEW
            catering_flow.reject(order, request.user, post.get("reason", ""), post.get("message", ""), request)
            messages.success(request, (_("Order rejected. %(name)s gets an email with your reason.") if was_new else _("Order cancelled. %(name)s gets an email with your reason.")) % {"name": first})
            tab = "past"
        elif op == "remind":
            catering_flow.remind(order, request)
            messages.success(request, _("Reminder sent to %(name)s.") % {"name": first})
        elif op in ("finish", "keep"):
            catering_flow.finish(order, request.user, keep_deposit=op == "keep")
            messages.success(request, _("Deposit kept and the order is completed.") if op == "keep" else _("Order completed."))
            tab = "past"
        elif op == "send":
            draft = catering_data.draft_from_post(post)
            catering_flow.propose(order, request.user, draft["lines"], draft["msg"], request)
            messages.success(request, _("Changes sent to %(name)s. Nothing is charged until they accept.") % {"name": first})
            tab = "waiting"
    except (catering_flow.CateringError, PaymentFailed) as exc:
        messages.error(request, str(exc))
        if op == "send":
            return _catering_page(request, tab, order, catering_data.draft_from_post(post))
        if op in ("accept", "reject"):
            return _catering_page(request, tab, order, None, op)
    keep = "&" + urlencode({"attribution": request.GET["attribution"]}) if request.GET.get("attribution") else ""
    return redirect(reverse("admin_catering_order", args=[order.id]) + f"?tab={tab}{keep}")


@admin_page("catering", edit={"save"})
def catering_settings(request):
    """Catering settings: one form with Save; switches and day buttons post an `op` and come back as the draft."""
    from catering.models import CateringSettings
    if request.method == "POST":
        draft, op = catering_data.settings_from_post(request.POST), request.POST.get("op", "")
        if op == "save":
            problem = catering_data.settings_problems(draft)
            if problem:
                messages.error(request, problem)
            else:
                catering_data.save_settings(draft)
                messages.success(request, _("Catering settings saved.") if draft["on"] else _("Saved. Catering is off for customers."))
                return redirect("admin_catering_settings")
        else:
            draft = catering_data.settings_op(draft, op)
    else:
        draft = catering_data.settings_draft(CateringSettings.load())
    return page(request, "admin_portal/catering_settings.html", "catering", {
        "s": catering_data.settings_page(draft), "view": "settings",
        "c": {"new_count": CateringOrder.objects.filter(status=CateringOrder.NEW).count(), "off": not draft["on"]}})


# ---------- store hours ----------

@admin_page("languages", edit={"save", "restart"})
def languages(request):
    """Languages: which of Pavilion's languages are on, the default, and following the device's language
    (admin_portal/languages.py). Saved ones apply after a restart, which the page can do."""
    from .models import StoreSettings
    store = StoreSettings.load()
    st = languages_data.state(request.session, store)
    if request.method == "POST":
        languages_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op == "save":
            languages_data.save(st, store)
            request.session.pop(languages_data.KEY, None)
            messages.success(request, _("Languages saved. Restart Pavilion to use them."))
            return redirect("admin_languages")
        if op == "discard":
            request.session.pop(languages_data.KEY, None)
            return redirect("admin_languages")
        if op == "restart":
            if not languages_data.restart():
                    messages.error(request, _("Pavilion can’t restart itself here. Restart it the way you started it."))
            return redirect("admin_languages")
        languages_data.apply_op(st, op)
        request.session[languages_data.KEY] = st
    x = languages_data.page(st, store)
    return page(request, "admin_portal/languages.html", "languages",
                {"x": x, "restarting": x["pending"] and languages_data.restarting()})


@admin_page("devices", edit={"new", "rename", "newcode", "dongle_add", "dongle_newcode", "dongle_finish", "dongle_save",
                             "dongle_identify", "dongle_restart", "dongle_wifi"},
            delete={"delete", "dongle_unpair"})
def devices(request):
    """Devices: the store's trusted computers (codes, kiosk links) and visual dongles (admin_portal/devices.py)."""
    import uuid

    from devices import pairing
    from devices.models import Dongle
    from pos_server.models import EligibleDevice
    from screens.models import Screen

    from . import devices as devices_data

    def number(name):
        try:
            return int(request.POST.get(name) or request.GET.get(name) or 0)
        except ValueError:
            return 0

    sel, dongle_sel = number("sel"), number("dongle")
    if request.method == "POST":
        op = request.POST.get("op", "")
        if op.startswith("dongle_"):
            return _dongle_op(request, op, dongle_sel, pairing, Dongle, Screen, devices_data)
        device = EligibleDevice.objects.filter(pk=sel).first()
        if op == "new":
            device = EligibleDevice.objects.create(name=_("New computer"))
            messages.success(request, _("%(name)s added. Open its link on the device, or use its code on the setup page.") % {"name": device.name})
            return redirect(f"{reverse('admin_devices')}?sel={device.pk}")
        if device and op == "rename":
            device.name = request.POST.get("name", "").strip()[:140] or device.name
            device.save(update_fields=["name"])
            messages.success(request, _("Saved."))
        elif device and op == "newcode":
            device.token = uuid.uuid4()
            device.save(update_fields=["token"])
            messages.success(request, _("New code for %(name)s. Its old links and code stop working; set the device up again.") % {"name": device.name})
        elif device and op == "delete":
            name = device.name
            device.delete()
            messages.success(request, _("%(name)s removed. That device has to be set up again to open staff screens.") % {"name": name})
            return redirect("admin_devices")
        return redirect(f"{reverse('admin_devices')}?sel={sel}")
    return page(request, "admin_portal/devices.html", "devices", {"x": devices_data.page(request, sel, dongle_sel)})


def _dongle_shows(request, dongle, Screen, pairing) -> bool:
    """Set what a dongle shows from the form's Screen list: a screen, nothing, or "url" = the web address typed in.
    False (with a message, nothing changed) when that address isn't one."""
    choice = request.POST.get("screen") or ""
    if choice == "url":
        url = pairing.clean_url(request.POST.get("url"))
        if not url:
            messages.error(request, _("Type a web address that starts with https://, or a path on Pavilion such as /store/."))
            return False
        dongle.screen, dongle.url = None, url
    else:
        dongle.screen, dongle.url = Screen.objects.filter(pk=choice if choice.isdigit() else 0).first(), ""
    return True


@admin_page("switchboard", edit={"disconnect"})
def switchboard(request):
    """Switchboard: the Switchboards connected to this Pavilion and the events sent to them (admin_portal/switchboard.py)."""
    from switchboard import connections
    from switchboard.models import SwitchboardConnection

    from . import switchboard as switchboard_data
    if request.method == "POST":
        op, _sep, arg = request.POST.get("op", "").partition(":")
        connection = SwitchboardConnection.objects.filter(pk=arg if arg.isdigit() else 0).first()
        request.session.pop(switchboard_data.ASK_KEY, None)
        if op == "ask" and connection:  # opens the "Disconnect?" question
            request.session[switchboard_data.ASK_KEY] = connection.pk
        elif op == "disconnect" and connection:
            name = connection.name
            connections.disconnect(connection)
            messages.success(request, _("%(name)s is disconnected. Its workflows no longer reach this Pavilion.") % {"name": name})
        return redirect("admin_switchboard")
    return page(request, "admin_portal/switchboard.html", "switchboard", {"x": switchboard_data.page(request)})


def _dongle_op(request, op, dongle_id, pairing, Dongle, Screen, devices_data):
    """The visual dongles' buttons on the Devices page."""
    session = request.session
    here = f"{reverse('admin_devices')}?dongle={dongle_id}" if dongle_id else reverse("admin_devices")
    if op in ("dongle_add", "dongle_newcode"):
        old = session.get(devices_data.PAIR_KEY)
        if old and op == "dongle_newcode":  # the old code stops working
            from devices.models import DonglePairingCode
            DonglePairingCode.objects.filter(pk=old, used_at__isnull=True).update(expires_at=timezone.now())
        session[devices_data.PAIR_KEY] = pairing.new_code(request.user).pk
        return redirect(here)
    if op == "dongle_closeadd":
        session.pop(devices_data.PAIR_KEY, None)
        return redirect(here)
    if op == "dongle_cancelunpair":
        session.pop(devices_data.UNPAIR_KEY, None)
        return redirect(here)
    dongle = Dongle.objects.select_related("screen").filter(pk=dongle_id).first()
    if op == "dongle_finish":  # the pairing sheet's Done: pick its screen
        from devices.models import DonglePairingCode
        code = DonglePairingCode.objects.select_related("dongle").filter(pk=session.pop(devices_data.PAIR_KEY, 0) or 0).first()
        dongle = code.dongle if code else None
        if dongle is None:
            return redirect(here)
        if not _dongle_shows(request, dongle, Screen, pairing):
            session[devices_data.PAIR_KEY] = code.pk  # keep the sheet open to fix the address
            return redirect(here)
        dongle.save(update_fields=["screen", "url"])
        messages.success(request, _("%(name)s is ready.") % {"name": dongle.name})
        return redirect(f"{reverse('admin_devices')}?dongle={dongle.pk}")
    if dongle is None:
        return redirect("admin_devices")
    if op == "dongle_save":
        if not _dongle_shows(request, dongle, Screen, pairing):
            return redirect(here)
        dongle.name = request.POST.get("name", "").strip()[:140] or dongle.name
        orientation = request.POST.get("orientation")
        if orientation in dict(Dongle.ORIENTATIONS):
            dongle.orientation = orientation
        dongle.save(update_fields=["name", "screen", "url", "orientation"])
        messages.success(request, _("Saved. The TV picks it up in a few seconds.") if dongle.online else _("Saved. The TV picks it up when it’s back online."))
    elif op in ("dongle_identify", "dongle_restart", "dongle_wifi"):
        name = {"dongle_identify": "identify", "dongle_restart": "restart", "dongle_wifi": "change_wifi"}[op]
        sent = pairing.command(dongle, name, **({"seconds": 10} if name == "identify" else {}))
        if not sent:
            messages.error(request, _("%(name)s is offline, so it can’t hear that.") % {"name": dongle.name})
        elif name == "identify":
            messages.success(request, _("“%(name)s” is on the TV for 10 seconds.") % {"name": dongle.name})
        elif name == "restart":
            messages.success(request, _("%(name)s is restarting. Back in about a minute.") % {"name": dongle.name})
        else:
            messages.success(request, _("Setup Wi-Fi is on. Scan the code on %(name)s.") % {"name": dongle.name})
    elif op == "dongle_askunpair":
        session[devices_data.UNPAIR_KEY] = dongle.pk
    elif op == "dongle_unpair":
        session.pop(devices_data.UNPAIR_KEY, None)
        name = dongle.name
        dongle.delete()  # its socket tells the TV, which goes back to "Scan to start"
        messages.success(request, _("%(name)s is unpaired.") % {"name": name})
        return redirect("admin_devices")
    return redirect(here)


@admin_page("payments", edit={"connect", "disconnect", "location", "renew", "apple_pay"})
def payments(request):
    """Payments: the store's own Square account, connected with OAuth (admin_portal/payment_settings.py)."""
    from payments import square_oauth
    from payments.models import SquareConnection

    from . import payment_settings
    connection = SquareConnection.current()
    if request.method == "POST":
        op = request.POST.get("op")
        if op == "connect":
            if not square_oauth.configured():
                messages.error(request, _("Pavilion’s Square app isn’t set up yet (SQUARE_APPLICATION_ID and SQUARE_APPLICATION_SECRET)."))
                return redirect("admin_payments")
            state = square_oauth.new_state()
            request.session[payment_settings.SESSION_STATE] = state
            return redirect(square_oauth.authorize_url(state, payment_settings.callback_url(request)))
        if connection and op == "disconnect":
            square_oauth.disconnect(connection)
            messages.success(request, _("Square is disconnected. Card payments stop until it’s connected again."))
        elif connection and op == "location":
            places = {p["id"]: p["name"] for p in square_oauth.locations(connection)}
            picked = request.POST.get("location", "")
            if picked in places:
                connection.location_id, connection.location_name = picked, places[picked]
                connection.save(update_fields=["location_id", "location_name"])
                messages.success(request, _("Payments go to %(name)s.") % {"name": places[picked]})
        elif connection and op == "renew":
            try:
                square_oauth.refresh(connection)
                messages.success(request, _("Square access renewed."))
            except square_oauth.OAuthError as e:
                messages.error(request, str(e))
        elif connection and op == "apple_pay":
            from payments import square
            domain = payment_settings.apple_pay_domain(request)
            try:
                status = square.register_apple_pay(connection, domain)
            except square.SquareError as e:
                logger.warning("Registering %s for Apple Pay failed: %s", domain, e.args)
                messages.error(request, _("Square couldn’t turn on Apple Pay for %(domain)s. Check that the store opens at https://%(domain)s and try again.") % {"domain": domain})
            else:
                if status == "VERIFIED":
                    messages.success(request, _("Apple Pay is on for %(domain)s.") % {"domain": domain})
                else:
                    messages.info(request, _("Square is checking %(domain)s. Press Check again in a few minutes.") % {"domain": domain})
        return redirect("admin_payments")
    return page(request, "admin_portal/payments.html", "payments", {"x": payment_settings.page(request)})


def square_oauth_callback(request):
    """Square sends the manager back here after "Connect with Square" (not under a language prefix: Square needs one
    fixed address, registered as the app's redirect URL). Only whoever started it, with Payments edit, finishes it."""
    from payments import square_oauth

    from users.access import can_page

    from . import payment_settings
    if not request.user.is_authenticated or not can_page(request.user, "payments", "edit"):
        return redirect(f"{settings.LOGIN_URL}?{urlencode({'next': request.get_full_path()})}")
    expected = request.session.pop(payment_settings.SESSION_STATE, None)
    if request.GET.get("error"):
        messages.error(request, _("Square wasn’t connected: %(why)s") % {"why": request.GET.get("error_description") or request.GET["error"]})
    elif not expected or request.GET.get("state") != expected or not request.GET.get("code"):
        messages.error(request, _("That Square sign-in link expired. Press Connect with Square again."))
    else:
        try:
            connection = square_oauth.connect(request.GET["code"], payment_settings.callback_url(request), request.user)
            messages.success(request, _("Connected to %(name)s on Square.") % {"name": connection.business_name or connection.merchant_id})
        except square_oauth.OAuthError as e:
            messages.error(request, _("Square wasn’t connected: %(why)s") % {"why": e})
    return redirect("admin_payments")


@admin_page("email", edit={"save", "connect", "disconnect", "install", "reset", "test", "sync", "post_office_disconnect",
                            "post_office_connect", "post_office_sync", "post_office_news", "post_office_news_new",
                            "post_office_people", "service"})
def email(request):
    """Email: the listmonk connection and every email Pavilion sends, with its template per language
    (admin_portal/email_settings.py)."""
    from .models import StoreSettings
    store = StoreSettings.load()
    st = email_data.state(request.session, store)
    if request.method == "POST":
        email_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op.startswith("post_office_") or op.startswith("service:"):
            return email_post_office(request, op, store)
        if op == "save":
            email_data.save(st)
            request.session.pop(email_data.KEY, None)
            messages.success(request, _("Email settings saved."))
            return redirect("admin_email")
        if op != "preview":
            toast, error = email_data.apply_op(st, op, request, store)
            if toast:
                messages.success(request, toast)
            if error:
                messages.error(request, error)
        request.session[email_data.KEY] = st
    from post_office import connections as post_office
    back = request.GET.get("post_office")  # Post Office sends people back here after connecting from this page
    if back == "connected" and post_office.connection():
        messages.success(request, _("Post Office is connected. Pavilion’s emails, news and offers, and event news go out "
                                    "through it now."))
    elif back == "failed":
        messages.error(request, _("Post Office couldn’t connect. Try again, or start from Post Office’s Settings."))
    return page(request, "admin_portal/email.html", "email", {"x": email_data.page(st, store),
                                                               "post_office": post_office_card(store)})


def post_office_card(store):
    """The Email page's Post Office card: the connection, and the newsletter lists it offers (a minute old at most)."""
    from django.core.cache import cache

    from post_office import connections as post_office, people
    from post_office.emails import PostOfficeError
    found = post_office.connection()
    if found is None:
        return None
    try:
        lists, err = people.offered(), ""
    except PostOfficeError as e:
        lists, err = [], str(e)
    news = store.post_office_news_list
    return {"c": found, "lists": lists, "lists_err": err, "news": news, "store": store.name or "Pavilion",
            "news_name": next((row["name"] for row in lists if row["slug"] == news), news),
            "news_gone": bool(news) and not err and news not in {row["slug"] for row in lists}, "sync": cache.get(people.SYNC)}


def email_post_office(request, op, store):
    """The Email page's Post Office buttons: connect (off to Post Office, which sends the browser back here), pick the
    service that sends, update the emails there, disconnect."""
    from post_office import connections as post_office, emails as post_office_emails
    if op == "post_office_connect":
        address = post_office.http_url(_with_scheme(request.POST.get("po_address", "")), 300)
        if not address:
            messages.error(request, _("Type Post Office’s address, like https://post.example.org."))
            return redirect("admin_email")
        here = request.build_absolute_uri("/").rstrip("/")
        return redirect(post_office.connect_url(address, here, request.build_absolute_uri(reverse("admin_email"))))
    if op.startswith("service:"):
        store.email_service = op.split(":", 1)[1]
        store.save()
        messages.success(request, _("Emails go out through Post Office now.") if store.email_service == "post_office"
                         else _("Emails go out through listmonk now."))
    elif op == "post_office_sync":
        try:
            done = post_office_emails.register(force=True)
            messages.success(request, _("Pavilion’s emails are up to date in Post Office (%(made)s new, %(updated)s updated, "
                                        "%(kept)s restyled there and left alone).") % {
                "made": done.get("created", 0), "updated": done.get("updated", 0), "kept": done.get("kept", 0)})
        except post_office_emails.PostOfficeError as e:
            messages.error(request, str(e))
    elif op.startswith("post_office_news:"):
        from post_office import people
        slug = op.split(":", 1)[1]
        if slug == store.post_office_news_list:  # pressed again: it's already the one
            return redirect("admin_email")
        store.post_office_news_list = slug[:80]
        store.save()
        people.sync_all_later()  # everyone who wants news and offers onto that list, and the push channel moved there
        messages.success(request, _("News and offers go to this list now. Adding the customers who want them."))
    elif op == "post_office_news_new":
        from post_office import people
        name = request.POST.get("po_news_name", "").strip()[:120]
        if not name:
            messages.error(request, _("Name the new list."))
            return redirect("admin_email")
        try:
            store.post_office_news_list = people.make_news_list(name)
        except post_office_emails.PostOfficeError as e:
            messages.error(request, str(e))
            return redirect("admin_email")
        store.save()
        people.sync_all_later()
        messages.success(request, _("“%(name)s” is made in Post Office and gets news and offers now. Adding the "
                                    "customers who want them.") % {"name": name})
    elif op == "post_office_people":
        from post_office import people
        people.sync_all_later()
        messages.success(request, _("Updating everyone in Post Office. This page shows when it’s done."))
    elif op == "post_office_disconnect":
        post_office.disconnect()
        messages.success(request, _("Post Office is disconnected. Disconnect Pavilion in Post Office’s Settings too."))
    return redirect("admin_email")


def _with_scheme(address) -> str:
    address = (address or "").strip().rstrip("/")
    return address if "://" in address or not address else "https://" + address


@admin_page("notifications", edit={"save", "test", "messenger", "newpass", "showpass"})
def notifications(request):
    """Notifications: the push notifications Pavilion sends, each on or off, and a test to your own devices
    (admin_portal/notifications.py)."""
    st = notifications_data.state(request)
    if request.method == "POST":
        notifications_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op == "save":
            notifications_data.save(st)
            request.session.pop(notifications_data.KEY, None)
            messages.success(request, _("Notification settings saved."))
            return redirect("admin_notifications")
        if op == "discard":
            request.session.pop(notifications_data.KEY, None)
            return redirect("admin_notifications")
        toast, error = notifications_data.apply_op(st, op, request)
        if toast:
            messages.success(request, toast)
        if error:
            messages.error(request, error)
        request.session[notifications_data.KEY] = st
    return page(request, "admin_portal/notifications.html", "notifications", {"x": notifications_data.page(st, request)})


@admin_page("storeinfo", edit={"save", "restart"})
def store_info(request):
    """Store info: the store's details, tax, time zone, music space and service keys (admin_portal/store_info.py).
    One form with Save; a new time zone applies after a restart, which the page can do."""
    from .models import StoreSettings
    store = StoreSettings.load()
    if request.method == "POST":
        op = request.POST.get("op", "")
        if op == "restart":
            if not languages_data.restart():
                messages.error(request, _("Pavilion can’t restart itself here. Restart it the way you started it."))
            return redirect("admin_store_info")
        v = store_info_data.from_post(request.POST)
        errors = store_info_data.problems(v)
        if errors:
            messages.error(request, _("Fix the fields marked in red first."))
            return page(request, "admin_portal/store_info.html", "storeinfo", {"x": store_info_data.page(store, v, errors)})
        saved = store_info_data.save(v)
        if store_info_data.restart_pending(saved):
            messages.success(request, _("Store info saved. Restart Pavilion to use the new time zone."))
        else:
            messages.success(request, _("Store info saved."))
        return redirect("admin_store_info")
    return page(request, "admin_portal/store_info.html", "storeinfo",
                {"x": store_info_data.page(store), "can_restart": languages_data.restart_method() is not None,
                 "restarting": store_info_data.restart_pending(store) and languages_data.restarting()})


@admin_page("storeinfo")
def store_info_status(request):
    """Whether the Pavilion answering runs the saved time zone: the page reloads once it does after restarting."""
    from .models import StoreSettings
    return JsonResponse({"done": not store_info_data.restart_pending(StoreSettings.load())})


@admin_page("languages")
def languages_status(request):
    """Whether the Pavilion answering runs the saved languages: the page reloads once it does after restarting."""
    from .models import StoreSettings
    return JsonResponse({"done": not languages_data.restart_pending(StoreSettings.load())})


@admin_page("hours", edit={"pause", "resume", "save"})
def store_hours(request):
    """Store hours: one form with Save; every change posts the draft back (admin_portal/hours.py). Pausing and resuming
    online orders happen right away."""
    if request.method == "POST":
        draft, op = hours_data.from_post(request.POST), request.POST.get("op", "")
        if op == "save":
            if hours_data.problem_count(draft):
                messages.error(request, _("Fix the hours marked in red first."))
            else:
                hours_data.save(draft)
                messages.success(request, _("Store hours saved. The online store and register are updated."))
                return redirect("admin_hours")
        elif op.startswith("pause:"):
            hours_data.pause(min(max(hours_data._int(op[6:]), 0), 240))
            messages.success(request, _("Online orders paused. The store shows “Back soon”."))
        elif op == "resume":
            hours_data.resume()
            messages.success(request, _("Online orders are back on"))
        else:
            copied = hours_data.copy_days(draft, request.POST)
            if copied:
                messages.success(request, copied)
            draft = hours_data.apply_op(draft, op)
    else:
        draft = hours_data.draft_of()
    return page(request, "admin_portal/hours.html", "hours", {"h": hours_data.page(draft)})


# ---------- stations ----------

@admin_page("stations", edit={"save"}, delete={"archive"})
def stations(request):
    """Stations: the list and the selected station's settings, one form with Save (admin_portal/stations.py)."""
    move_to = ""
    if request.method == "POST":
        draft, op = stations_data.from_post(request.POST), request.POST.get("op", "")
        move_to = request.POST.get("move_to", "")
        if op == "save":
            problems = stations_data.problems(draft)
            if problems:
                messages.error(request, problems[0])
            else:
                stations_data.save(draft)
                publish("orders")
                messages.success(request, _("Stations saved. Order marking screens pick up the changes on their next refresh."))
                return redirect("admin_stations")
        else:
            draft, toast = stations_data.apply_op(draft, op, request.POST)
            if toast:
                messages.success(request, toast)
    else:
        draft = stations_data.draft_of()
    return page(request, "admin_portal/stations.html", "stations", {"s": stations_data.page(draft, move_to)})


# ---------- events ----------

@admin_page("events", edit={"save"}, delete={"delete"})
def events(request):
    """Events: the calendar, what's coming up and the selected event, one form with Save (admin_portal/events.py)."""
    if request.method == "POST":
        draft, op = events_data.from_post(request.POST), request.POST.get("op", "")
        if op == "save":
            if any(events_data.errors(x) for x in draft["events"]):
                messages.error(request, _("Fix the events marked in red first."))
            else:
                from events.announce import announce_later, notify_later
                added = events_data.save(draft)
                emailed = announce_later(added, request)
                notify_later(added)
                messages.success(request, _("Events saved. Store hours, the online store and the register are updated."))
                if emailed:
                    messages.success(request, _("Emailing customers about %(names)s.") % {"names": ", ".join(f"“{c['title']}”" for c in emailed)})
                return redirect("admin_events")
        else:
            draft, toast = events_data.apply_op(draft, op)
            if toast:
                messages.success(request, toast)
    else:
        draft = events_data.draft_of()
    return page(request, "admin_portal/events.html", "events", {"v": events_data.page(draft)})


# ---------- screens ----------

@admin_page("screens", edit={"create"})
def screens(request):
    """The screens, each with a thumbnail of its layout; ?new=1 opens "New screen" (name and orientation)."""
    from screens.models import Screen
    new = {"open": request.GET.get("new") == "1", "name": "", "orient": "land"}
    if request.method == "POST":
        new.update(open=True, name=request.POST.get("name", "").strip(), orient=(request.POST.getlist("orient") or ["land"])[-1])
        if new["orient"] not in screens_data.SIZES:
            new["orient"] = "land"
        if request.POST.get("op") == "create" and new["name"]:
            screen = screens_data.create(new["name"], new["orient"])
            state = screens_data.load(request, screen)
            state["sel"] = "r"  # straight to the widget library
            screens_data.store(request, screen, state)
            return redirect("admin_screen", id=screen.id)
    return page(request, "admin_portal/screens.html", "screens", {"l": screens_data.list_page(), "new": new})


@admin_page("screens", edit={"save"}, delete={"sdel"})
def screen_edit(request, id):
    """The screen editor: the draft (in the session, with undo) is changed by each button's op and saved with Save."""
    from screens.models import Screen
    screen = get_object_or_404(Screen, pk=id)
    state = screens_data.load(request, screen)
    if request.method == "POST":
        op = request.POST.get("op", "")
        if op == "leave":
            dirty = screens_data.is_dirty(screen, state)
            screens_data.forget(request, screen)
            if dirty:
                messages.success(request, _("Left without saving. Changes were discarded."))
            return redirect("admin_screens")
        for problem in screens_data.from_post(state, request.POST, request.FILES):
            messages.error(request, problem)
        if op.startswith("sdel:"):  # removing a session happens right away
            from screens.models import ScreenSession
            gone = ScreenSession.objects.filter(screen=screen, pk=screens_data._int(op[5:])).first()
            if gone:
                gone.delete()
                messages.success(request, _("%(name)s removed. Its display goes back to the session list.") % {"name": gone.name})
        elif op == "save":
            problems = screens_data.save(screen, state)
            if problems:
                messages.error(request, problems[0])
            else:
                state["hist"] = []
                screens_data.store(request, screen, state)
                publish("screens")
                messages.success(request, _("Saved. Open screens update within a few seconds."))
                return redirect("admin_screen", id=screen.id)
        else:
            toast = screens_data.apply_op(state, op, request.POST.get("editing", ""))
            if toast:
                messages.success(request, toast)
        screens_data.store(request, screen, state)
    return page(request, "admin_portal/screen.html", "screens", {"e": screens_data.editor_page(screen, state)})


@admin_page("screens")
def screen_preview(request, id):
    """The editor's preview: the draft rendered like the real screen, with each node marked so it can be picked."""
    import time as time_
    from screens.layout import render_screen
    from screens.models import Screen
    screen = get_object_or_404(Screen, pk=id)
    draft = screens_data.load(request, screen)["draft"]
    width, height = screens_data.SIZES[draft["orient"]]
    shown = Screen(id=screen.id, name=draft["name"], slug=screen.slug, layout=draft["layout"], width=width, height=height,
                   background=draft["bg"], padding=screen.padding, public=draft["public"])
    shown.popups = draft.get("popups", [])
    rendered = render_screen(shown, request, editing={"sel": request.GET.get("sel", ""), "popup": request.GET.get("popup", "")})
    return render(request, "screens/screen.html", {"screen": shown, "rendered": rendered, "topics": [], "preview": True,
                                                   "now_ms": int(time_.time() * 1000)})


# ---------- audio channels ----------

@admin_page("audio", edit={"save"}, delete={"archive"})
def audio_channels(request):
    """Audio channels: the list and the selected channel, one form with Save (admin_portal/audio.py)."""
    new = None
    if request.method == "POST":
        draft, op = audio_data.from_post(request.POST), request.POST.get("op", "")
        if op == "save":
            problems = audio_data.problems(draft)
            if problems:
                messages.error(request, problems[0])
            else:
                audio_data.save(draft)
                publish("screens")
                messages.success(request, _("Channels saved. Screens pick up the changes on their next refresh."))
                return redirect("admin_audio")
        elif op == "new" or op.startswith("newkind:"):
            kind = op.partition(":")[2] or request.POST.get("new_kind") or "music"
            new = {"name": request.POST.get("new_name", ""), "kind": kind if kind in audio_data.TYPES else "music"}
        elif op != "closenew":
            toast = audio_data.apply_op(draft, op, request.POST)
            if toast:
                messages.success(request, toast)
    else:
        draft = audio_data.draft_of()
    return page(request, "admin_portal/audio.html", "audio", {"a": audio_data.page(draft, new)})


@admin_page("library", edit="*", delete={"delete", "pldelete", "trackdel"})
def library(request):
    """Library: songs and playlists (admin_portal/library.py). The view lives in the address; buttons post an op
    and come back to it."""
    if request.method == "POST":
        toast, go = library_data.apply(request.POST, request.FILES)
        if toast:
            messages.success(request, toast)
        st = {**library_data.state(request.POST), **{k: v for k, v in go.items() if k in ("view", "q", "sort", "g")}}
        return redirect(reverse("admin_library") + library_data.url(st))
    st = library_data.state(request.GET)
    data = library_data.page(st, song=request.GET.get("song"), add=request.GET.get("add") == "1", aq=request.GET.get("aq", ""))
    return page(request, "admin_portal/library.html", "library", {"l": data})


@admin_page("library", edit="*", json=True)
@require_POST
def library_upload(request):
    """One song from the Add music dialog: the file as is, plus the tags the browser read."""
    status, body = library_data.upload(request.POST, request.FILES)
    return JsonResponse(body, status=status)


# ---------- team ----------

@admin_page("staff", edit={"create", "photoclear", "pin", "pinclear", "promote", "pwlink", "pwreset", "pwset", "save"}, delete={"remove"})
def staff(request):
    """Staff: the list and the selected profile, one form with Save (admin_portal/staff.py). Adding someone and their
    photo take effect straight away."""
    users = staff_data.staff_users()
    st = staff_data.state(request.session)
    if request.method == "POST":
        op = request.POST.get("op", "preview")
        staff_data.take_post(st, request.POST, users, request.user)
        if request.POST.get("profile") == "1" and st.get("sel") is not None:
            person = next((u for u in users if u.id == st["sel"]), None)
            if person and staff_data.guarded(request.user, person):
                person = None  # an owner's profile: only owners change it
            if person and request.FILES.get("photo"):
                upload = request.FILES["photo"]
                if upload.content_type in ("image/jpeg", "image/png", "image/webp") and upload.size <= 10 * 1024 * 1024:
                    p = staff_data.profile(person)
                    old = p.photo.name if p.photo else ""
                    p.photo.save(f"{person.id}.{upload.content_type.split('/')[1].replace('jpeg', 'jpg')}", upload)
                    if old:
                        p.photo.storage.delete(old)
            elif person and op == "photoclear":
                p = staff_data.profile(person)
                if p.photo:
                    p.photo.storage.delete(p.photo.name)
                    p.photo = ""
                    p.save(update_fields=["photo"])
            elif person and op in ("pin", "pinclear"):
                problem = staff_data.set_pin(person, request.POST.get("new_pin", "") if op == "pin" else "")
                if problem:
                    messages.error(request, problem)
                elif op == "pin" and not request.POST.get("new_pin", "").strip():
                    messages.error(request, _("Type the 4-digit PIN first."))
                else:
                    messages.success(request, (_("%(name)s’s register PIN is set.") if op == "pin" else _("%(name)s’s register PIN is removed."))
                                     % {"name": person.first_name or person.username})
            elif person and op == "pwset":
                problem = staff_data.set_password(person, request.POST.get("new_password", ""))
                if problem:
                    messages.error(request, problem)
                else:
                    if person == request.user:
                        update_session_auth_hash(request, person)  # changing your own password keeps you signed in
                    messages.success(request, _("%(name)s’s password is changed.") % {"name": person.first_name or person.username})
            elif person and op == "pwlink":
                if person.has_usable_password():
                    messages.error(request, _("They already have a password. Email them a reset link instead."))
                else:
                    st["link"] = staff_data.link_sheet(request, person)
            elif person and op == "pwreset":
                from users.accounts import send_password_reset
                if not person.email:
                    messages.error(request, _("They have no email to send a link to. Set a password here instead."))
                else:
                    try:
                        if send_password_reset(request, person):
                            messages.success(request, _("A link to set a new password was sent to %(email)s.") % {"email": person.email})
                        else:
                            messages.error(request, email_not_sent())
                    except EmailError as e:
                        messages.error(request, email_failed(e))
        msg = st.pop("msg", "")
        if op == "save":
            current = staff_data.rows(st, users)
            errs = staff_data.problems(current, users, staff_data.edited(st))
            if errs:
                messages.error(request, next(iter(errs.values())))
            else:
                staff_data.save(st, users)
                st = {**staff_data.state({}), "sel": st["sel"], "q": st["q"], "role": st["role"]}
                staff_data.store(request.session, st)
                messages.success(request, _("Staff saved."))
                return redirect("admin_staff")
        elif op == "add":
            st["add"] = {"tab": "find", "aq": "", "pick": None, "first": "", "last": "", "email": "", "phone": "", "invite": True}
        elif op.startswith("addtab:") and st.get("add") is not None:
            st["add"]["tab"] = "new" if op == "addtab:new" else "find"
        elif op.startswith("acct:") and st.get("add") is not None:
            uid = int(op.partition(":")[2] or 0)
            st["add"]["pick"] = None if st["add"].get("pick") == uid else uid
        elif op == "closeadd":
            st["add"] = None
        elif op == "closelink":
            st["link"] = None
        elif op == "promote" and st.get("add"):
            person = User.objects.filter(pk=st["add"].get("pick"), is_staff=False).first()
            if person:
                staff_data.promote(person)
                st.update(add=None, sel=person.id, q="", role="all")
                messages.success(request, _("%(name)s added to staff. Pick their roles and groups.") % {"name": person.first_name or person.username})
        elif op == "create" and st.get("add"):
            person, problem = staff_data.create(st["add"])
            if problem:
                messages.error(request, problem)
            else:
                sent = st["add"].get("invite", True)
                if sent:
                    try:
                        sent = bool(staff_data.invite(request, person))
                        if not sent:
                            messages.error(request, email_not_sent())
                    except EmailError as e:
                        sent = False
                        messages.error(request, email_failed(e))
                st.update(add=None, sel=person.id, q="", role="all")
                if sent:
                    messages.success(request, _("%(name)s added to staff, invite sent to %(email)s. Pick their roles and groups.")
                                     % {"name": person.first_name, "email": person.email})
                else:  # no email: the link they set their password with, to send some other way
                    st["link"] = staff_data.link_sheet(request, person)
        else:
            toast = staff_data.apply_op(st, op, users, request.user)
            msg = msg or toast
        if msg:
            messages.success(request, msg)
        staff_data.store(request.session, st)
        users = staff_data.staff_users()
    else:
        st["add"] = st["confirm"] = st["link"] = None  # a fresh visit: the draft stays, the dialogs and the "are you sure" don't
        staff_data.store(request.session, st)
    return page(request, "admin_portal/staff.html", "staff", {"s": staff_data.page(st, users, request.user)})


@admin_page("shifts", edit={"move", "publish", "save"}, delete={"delete"})
def shifts(request):
    """Shifts: the week's schedule (admin_portal/shifts.py). Shifts save as they're made, moved or deleted; Publish
    tells staff."""
    from team import schedule
    from team.models import Shift
    if request.method == "POST":
        st = shifts_data.state(request.POST)
        op = request.POST.get("op", "")
        shift = Shift.objects.filter(pk=shifts_data._int(request.POST.get("id"))).select_related("user").first()
        if op == "preview":  # the drawer, worked out again from what's been picked (nothing saved)
            draft = shifts_data.from_post(request.POST)
            data = shifts_data.page(st, open_shift=shift, new={} if not shift else None, draft=draft)
            return page(request, "admin_portal/shifts.html", "shifts", {"h": data})
        if op == "save":
            draft = shifts_data.from_post(request.POST)
            if draft["end"] <= draft["start"]:
                messages.error(request, _("The shift ends before it starts."))
                return redirect(reverse("admin_shifts") + shifts_data.url(st, shift=draft["id"], new=None if draft["id"] else 1))
            messages.success(request, shifts_data.save(st, draft))
        elif op == "delete" and shift:
            messages.success(request, shifts_data.delete(shift))
        elif op == "move" and shift:
            messages.success(request, shifts_data.move(shift, shifts_data._int(request.POST.get("user")), shifts_data._int(request.POST.get("start"), shift.start),
                                                       shifts_data._int(request.POST.get("role"))))
        elif op == "publish":
            n = schedule.publish(request)
            messages.success(request, ngettext("Schedule published. %(n)d staff member told about their changes.",
                                               "Schedule published. %(n)d staff told about their changes.", n) % {"n": n})
        return redirect(reverse("admin_shifts") + shifts_data.url(st))
    st = shifts_data.state(request.GET)
    shift = Shift.objects.filter(pk=shifts_data._int(request.GET.get("shift")), deleted=False).first() if request.GET.get("shift") else None
    new = request.GET if request.GET.get("new") == "1" else None
    return page(request, "admin_portal/shifts.html", "shifts", {"h": shifts_data.page(st, open_shift=shift, new=new)})


@admin_page("shifts", edit={"save"}, delete={"delete"})
def shift_pars(request):
    """Shift pars: how many people each role needs (admin_portal/pars.py), one form with Save."""
    st = pars_data.state(request.session)
    if request.method == "POST":
        pars_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op == "save":
            bad = [pars_data.problem(x) for x in st["sets"] if pars_data.problem(x)]
            if bad:
                messages.error(request, bad[0])
            else:
                pars_data.save(st)
                request.session.pop(pars_data.KEY, None)
                messages.success(request, _("Pars saved. The coverage strip on Shifts uses them now."))
                return redirect("admin_shift_pars")
        elif op != "preview":
            toast = pars_data.apply_op(st, op, request.POST)
            if toast:
                messages.success(request, toast)
        request.session[pars_data.KEY] = st
    return page(request, "admin_portal/pars.html", "shifts", {"x": pars_data.page(st)})


@admin_page("requests", edit="*")
def availability_requests(request):
    """Availability requests: time off and availability changes to approve or decline (admin_portal/requests.py)."""
    from team import requests as team_requests
    if request.method == "POST":
        st = requests_data.state(request.POST)
        req = requests_data.find(request.POST.get("key", ""))
        op = request.POST.get("op")
        from team.models import ShiftOffer
        if isinstance(req, ShiftOffer):
            from team import swaps
            if op in ("approve", "decline"):
                try:
                    swaps.decide(req, op == "approve", request.user, request.POST.get("message", ""))
                    messages.success(request, _("Approved. The shifts moved and both of them get a notification.") if op == "approve"
                                     else _("Declined. Both of them get a notification."))
                except swaps.SwapError as e:
                    messages.error(request, str(e))
            return redirect(reverse("admin_requests") + requests_data.url(st, sel=requests_data.key_of(req)))
        if req and op in ("approve", "decline") and req.status == "pending":
            approve = op == "approve"
            opened = team_requests.decide(req, approve, request.user, request.POST.get("message", ""), request.POST.get("handle", "open"))
            first = req.user.first_name or req.user.username
            if approve:
                messages.success(request, (ngettext("Approved. %(name)s gets a notification and %(n)d shift moved to open shifts.",
                                                    "Approved. %(name)s gets a notification and %(n)d shifts moved to open shifts.", opened)
                                           if opened else _("Approved. %(name)s gets a notification.")) % {"name": first, "n": opened})
            else:
                messages.success(request, (_("Declined. %(name)s gets a notification with your message.") if req.message
                                           else _("Declined. %(name)s gets a notification.")) % {"name": first})
        elif req and op == "reopen":
            team_requests.reopen(req)
            st["tab"] = "pending"
        return redirect(reverse("admin_requests") + requests_data.url(st, sel=req and requests_data.key_of(req)))
    return page(request, "admin_portal/requests.html", "requests", {"q": requests_data.page(requests_data.state(request.GET), request.user)})


@admin_page("roles", edit={"save"}, delete={"archive"})
def roles(request):
    """Roles: the jobs people do (admin_portal/roles.py), one form with Save."""
    st = roles_data.state(request.session)
    if request.method == "POST":
        roles_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        toast = st.pop("msg", "")
        if op == "save":
            errs = roles_data.problems(st)
            if errs:
                messages.error(request, next(iter(errs.values())))
            else:
                roles_data.save(st)
                request.session.pop(roles_data.KEY, None)
                messages.success(request, _("Roles saved. Staff profiles show the changes."))
                return redirect("admin_roles")
        elif op != "preview":
            toast = roles_data.apply_op(st, op) or toast
        if toast:
            messages.success(request, toast)
        request.session[roles_data.KEY] = st
    return page(request, "admin_portal/roles.html", "roles", {"x": roles_data.page(st)})


@admin_page("cashdrawers", edit={"save"}, delete={"archive"})
def cash_drawers(request):
    """Cash drawers: the physical drawers and boxes that hold the cash (admin_portal/cashdrawers.py), one form with Save."""
    st = cashdrawers_data.state(request.session)
    if request.method == "POST":
        cashdrawers_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op == "save":
            errs = cashdrawers_data.problems(st)
            if errs:
                messages.error(request, next(iter(errs.values())))
            else:
                cashdrawers_data.save(st)
                request.session.pop(cashdrawers_data.KEY, None)
                messages.success(request, _("Cash drawers saved. Registers offer them when a drawer is opened."))
                return redirect("admin_cash_drawers")
        elif op != "preview":
            toast = cashdrawers_data.apply_op(st, op)
            if toast:
                messages.success(request, toast)
        request.session[cashdrawers_data.KEY] = st
    return page(request, "admin_portal/cashdrawers.html", "cashdrawers", {"x": cashdrawers_data.page(st)})


@admin_page("groups", edit={"save"}, delete={"delete"})
def groups(request):
    """Groups: what people can open and change (admin_portal/groups.py), one form with Save."""
    st = groups_data.state(request.session)
    if request.method == "POST":
        groups_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        toast = ""
        if op == "save":
            errs = groups_data.problems(st)
            if errs:
                messages.error(request, next(iter(errs.values())))
            else:
                groups_data.save(st)
                request.session.pop(groups_data.KEY, None)
                messages.success(request, _("Groups saved. Everyone in them has the new permissions straight away."))
                return redirect("admin_groups")
        elif op != "preview":
            toast = groups_data.apply_op(st, op)
        if toast:
            messages.success(request, toast)
        request.session[groups_data.KEY] = st
    return page(request, "admin_portal/groups.html", "groups", {"x": groups_data.page(st)})


@admin_page("staffcards", edit={"save", "issue"}, delete={"delete", "revoke"})
def staff_cards(request):
    """Staff cards: card types, one form with Save; issuing and revoking cards happen straight away
    (admin_portal/staffcards.py)."""
    st = staffcards_data.state(request.session)
    if request.method == "POST":
        staffcards_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        toast = ""
        if op == "save":
            errs = staffcards_data.problems(st)
            if errs:
                messages.error(request, next(iter(next(iter(errs.values())).values())))
            else:
                staffcards_data.save(st)
                request.session.pop(staffcards_data.KEY, None)
                messages.success(request, _("Staff cards saved. Registers use the new rules on the next scan."))
                return redirect("admin_staff_cards")
        elif op == "issue":
            toast, problem = staffcards_data.issue(st, request.user)
            if problem:
                messages.error(request, problem)
        elif op.startswith("revoke:"):
            toast = staffcards_data.revoke(op.partition(":")[2])
        elif op != "preview":
            toast = staffcards_data.apply_op(st, op)
        if toast:
            messages.success(request, toast)
        request.session[staffcards_data.KEY] = st
    return page(request, "admin_portal/staffcards.html", "staffcards", {"x": staffcards_data.page(st, request.user)})


@admin_page("staffcards")
def staff_card_print(request, card_id):
    """One staff card to print (the card's look and its number as a barcode)."""
    import barcode
    from barcode.writer import SVGWriter
    from io import BytesIO
    from gift_cards.models import StaffCard
    card = get_object_or_404(StaffCard.objects.select_related("type", "user"), pk=card_id)
    svg = BytesIO()
    barcode.get_barcode_class("code128")(card.number, writer=SVGWriter()).write(
        svg, options={"module_width": 0.25, "module_height": 9, "quiet_zone": 2, "write_text": False, "background": "#FFFFFF"})
    markup = svg.getvalue().decode()
    markup = markup[markup.index("<svg"):]
    return render(request, "admin_portal/staff_card_print.html", {"card": card, "barcode": markup, "store": StoreSettings.load(),
                                                                  "name": card.user.get_full_name() or card.user.username})


# ---------- customers ----------

@admin_page("customers", edit={"save", "reset", "verify", "refresh", "make_staff"}, delete={"card_rm"})
def customers(request):
    """Customers: store accounts, one form with Save (admin_portal/customers.py). Cards, password resets and
    verification emails act straight away."""
    from users import accounts
    from users.access import can_page
    st = customers_data.state(request.session)
    if request.method == "POST":
        customers_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        person = User.objects.filter(pk=st.get("sel"), is_staff=False).first()
        toast = ""
        try:
            if op == "save":
                errs = customers_data.problems(st)
                if errs:
                    messages.error(request, next(iter(errs.values())))
                else:
                    notes = customers_data.save(st, request)
                    customers_data.store(request.session, st)
                    messages.success(request, " ".join([_("Customer changes saved.")] + notes))
                    return redirect("admin_customers")
            elif person and op == "reset":
                if accounts.send_password_reset(request, person):
                    toast = _("Password reset link sent to %(email)s.") % {"email": person.email}
                else:
                    messages.error(request, email_not_sent())
            elif person and op == "verify":
                if accounts.send_verification(request, person):
                    toast = _("Verification email sent to %(email)s.") % {"email": accounts.profile_of(person).pending_email or person.email}
                else:
                    messages.error(request, email_not_sent())
            elif person and op == "refresh":
                problem = customers_data.refresh_cards(st, person)
                if problem:
                    messages.error(request, problem)
            elif person and op.startswith("card_rm:"):
                toast = customers_data.remove_card(st, person, customers_data._int(op[8:]))
            elif person and op == "card_keep":
                st["confirm"] = None
            elif person and op == "make_staff":
                if not can_page(request.user, "staff", "edit"):
                    messages.error(request, _("Your groups don’t let you change staff."))
                else:
                    staff_data.promote(person)
                    staff_st = staff_data.state(request.session)
                    staff_st.update(sel=person.id, q="", role="all")
                    staff_data.store(request.session, staff_st)
                    messages.success(request, _("%(name)s added to staff. Pick their roles and groups.") % {"name": person.first_name or person.username})
                    return redirect("admin_staff")
            elif op != "preview":
                toast = customers_data.apply_op(st, op)
        except EmailError as e:
            messages.error(request, email_failed(e))
        if toast:
            messages.success(request, toast)
        customers_data.store(request.session, st)
    return page(request, "admin_portal/customers.html", "customers", {"x": customers_data.page(st, request)})


@admin_page("coupons", edit={"save"}, delete={"delete"})
def coupons(request):
    """Coupons: discounts with a code, one form with Save (admin_portal/coupons.py)."""
    st = coupons_data.state(request.session)
    if request.method == "POST":
        coupons_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        toast = ""
        if op == "save":
            errs = coupons_data.problems(st)
            if errs:
                messages.error(request, next(iter(next(iter(errs.values())).values())))
            else:
                coupons_data.save(st)
                request.session.pop(coupons_data.KEY, None)
                publish("inventory")  # the register refetches its catalog (and offers) on this
                messages.success(request, _("Coupons saved. Codes work at checkout right away."))
                return redirect("admin_coupons")
        elif op != "preview":
            toast = coupons_data.apply_op(st, op)
        if toast:
            messages.success(request, toast)
        request.session[coupons_data.KEY] = st
    return page(request, "admin_portal/coupons.html", "coupons", {"x": coupons_data.page(st)})


@admin_page("discounts", edit={"save"}, delete={"delete"})
def discounts(request):
    """Discounts: ones without a code, applied by themselves or picked on the register (admin_portal/discounts.py)."""
    st = discounts_data.state(request.session)
    if request.method == "POST":
        discounts_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        toast = ""
        if op == "save":
            errs = discounts_data.problems(st)
            if errs:
                messages.error(request, next(iter(next(iter(errs.values())).values())))
            else:
                discounts_data.save(st)
                request.session.pop(discounts_data.KEY, None)
                publish("inventory")  # the register refetches its catalog (and offers) on this
                messages.success(request, _("Discounts saved. The register and online store pick them up right away."))
                return redirect("admin_discounts")
        elif op != "preview":
            toast = discounts_data.apply_op(st, op)
        if toast:
            messages.success(request, toast)
        request.session[discounts_data.KEY] = st
    return page(request, "admin_portal/discounts.html", "discounts", {"x": discounts_data.page(st)})


@admin_page("giftcards", edit={"adjust", "freeze", "resend", "go"})
def gift_cards(request):
    """Gift cards: the list, a card's details and history, and issuing one (admin_portal/giftcards.py). Each action
    happens straight away; a new card's number is shown once, in the response to issuing it."""
    st = giftcards_data.state(request.session)
    reveal = None
    if request.method == "POST":
        giftcards_data.take_post(st, request.POST)
        op = request.POST.get("op", "preview")
        if op != "preview":
            toast, reveal = giftcards_data.apply_op(st, op, request)
            if toast:
                messages.success(request, toast)
        request.session[giftcards_data.KEY] = st
    return page(request, "admin_portal/giftcards.html", "giftcards", {"x": giftcards_data.page(st, reveal)})


@admin_page("giftdesigns", edit={"save"}, delete={"delete"})
def gift_designs(request):
    """Gift card designs: how cards look and where they're sold, one form with Save (admin_portal/giftdesigns.py)."""
    st = giftdesigns_data.state(request.session)
    if request.method == "POST":
        giftdesigns_data.take_post(st, request.POST)
        if request.FILES.get("image") and can(request.user, "admin.giftdesigns.edit"):
            problem = giftdesigns_data.take_image(st, request.FILES["image"])
            if problem:
                messages.error(request, problem)
        op = request.POST.get("op", "preview")
        toast = ""
        if op == "save":
            errs = giftdesigns_data.problems(st)
            if errs:
                messages.error(request, next(iter(next(iter(errs.values())).values())))
            else:
                giftdesigns_data.save(st)
                request.session.pop(giftdesigns_data.KEY, None)
                publish("inventory")  # the register refetches its catalog (and its gift card designs) on this
                messages.success(request, _("Designs saved. The online store and register show them right away."))
                return redirect("admin_gift_designs")
        elif op != "preview":
            toast = giftdesigns_data.apply_op(st, op)
        if toast:
            messages.success(request, toast)
        request.session[giftdesigns_data.KEY] = st
    from .models import StoreSettings
    return page(request, "admin_portal/giftdesigns.html", "giftdesigns", {"x": giftdesigns_data.page(st, StoreSettings.load().name)})


# ---------- branding ----------

@admin_page("branding", edit="*")
def branding(request):
    """Branding: the theme's settings form (every change is kept as a draft, see branding.py) and its preview."""
    from online_store import themes as store_themes
    theme = store_themes.get(request.GET.get("theme") or StoreSettings.load().theme)
    request.session[store_themes.PREVIEW_KEY] = theme.name  # the preview iframe shows this theme's draft
    device = request.GET.get("device", "desktop")
    if request.method == "POST":
        values, store = branding_data.from_post(theme, request.POST)
        for key, file in request.FILES.items():
            target = key.removeprefix("upload-")
            saved = branding_data.upload(file, "logo" if target == "s.logo" else target)
            if not saved:
                messages.error(request, _("Use a PNG, JPEG, WebP, GIF or SVG image under 8 MB."))
            elif target == "s.logo":
                store["logo"] = saved
            elif target in theme.params and theme.params[target].type == "image":
                values[target] = saved
        op = request.POST.get("op", "")
        values, store = branding_data.apply_op(theme, values, store, op)
        if op == "publish":
            if not store["name"].strip():
                messages.error(request, _("Give the store a name first."))
            else:
                branding_data.publish(theme, values, store)
                from online_store import screenshots
                screenshots.refresh_later()  # the install sheet's pictures, in the background
                messages.success(request, _("%(name)s is live on your online store") % {"name": theme.title})
        else:
            branding_data.save_draft(theme, values, store)
        if op in ("publish", "reset"):
            return redirect(reverse("admin_branding") + f"?theme={theme.name}&device={device}")
    else:
        values, store = branding_data.draft_of(theme)
    return page(request, "admin_portal/branding.html", "branding", {"b": branding_data.page(theme, values, store, device)})
