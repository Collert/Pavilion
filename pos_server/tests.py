"""
Tests for pricing (customizations, combos, discounts, tax), order creation, stock, station status
transitions, the KDS, the register (quote, payments, cash drawer, PIN lock) and access rules.

Run with: venv\\Scripts\\python manage.py test
Square is never called: payments.square functions are patched where they'd be used.
"""
import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from gift_cards.models import GiftCard, GiftCardAuthorization
from online_store.models import RejectedOrder
from payments.models import PaymentAuthorization, Transaction
from users.models import Staff
from .menu_schedule import Schedule
from .models import (CashDrawerSession, RegisterSignIn, Combo, Condiment, Disposable, Ingredient, PartChoice, order_type, ComboSlot, ComboSlotOption, Component, Discount, Dish, DishComponent,
                     EligibleDevice, Extra, Menu, MenuRule, Option, OptionGroup, Order, OrderPayment, OrderStation, Station)
from .orders import OrderError, create_order
from .pricing import DishKit, dish_queryset, price_cart
from users.testing import crew


def terminal_card(amount, register=None):
    """A card payment as the register sends it: backed by a completed Terminal checkout (payments.TerminalCheckout)."""
    from payments.models import TerminalCheckout
    checkout = TerminalCheckout.objects.create(checkout_id=f"test-{TerminalCheckout.objects.count() + 1}", register=register,
                                               amount=Decimal(amount), status=TerminalCheckout.COMPLETED)
    return {"method": "card", "amount": amount, "checkoutId": checkout.checkout_id}


class MenuFixture:
    """
    A small menu: a burger (kitchen) with adjustable parts, a patty-temperature option, a bun swap, an add-on
    and a condiment; coffee (bar) with a size option; and a lunch combo (burger + coffee or tea, set price).
    """

    @classmethod
    def build_menu(cls):
        cls.kitchen = Station.objects.get(code="kitchen")
        cls.bar = Station.objects.get(code="bar")

        def component(title, inventory, option="buy", extra_price="0"):
            return Component.objects.create(title=title, unit_of_measurement="ea", crafting_option=option,
                                            inventory=inventory, extra_price=Decimal(extra_price))

        cls.bun = component("Bun", 100)
        cls.gf_bun = component("Gluten-free bun", 10)
        cls.patty = component("Patty", 100, extra_price="4.00")
        cls.onion = component("Onion", 100)
        cls.avocado = component("Avocado", 20)
        cls.ketchup = component("Ketchup packet", 100)
        cls.shot = component("Espresso shot", 0, option="auto")

        cls.burger = Dish.objects.create(title="Burger", price=Decimal("14.50"), station=cls.kitchen)
        cls.dc_bun = DishComponent.objects.create(dish=cls.burger, component=cls.bun, quantity=1, adjustable=True)
        cls.dc_patty = DishComponent.objects.create(dish=cls.burger, component=cls.patty, quantity=1, adjustable=True)
        cls.dc_onion = DishComponent.objects.create(dish=cls.burger, component=cls.onion, quantity=1, adjustable=True)
        temp = OptionGroup.objects.create(title="Temperature", component=cls.patty, required=True)
        cls.medium = Option.objects.create(group=temp, title="Medium")
        cls.well = Option.objects.create(group=temp, title="Well done")
        cls.temp_key = f"{temp.id}.{cls.dc_patty.id}"
        bun_group = OptionGroup.objects.create(title="Bun", component=cls.bun, required=True)
        Option.objects.create(group=bun_group, title="Brioche")
        cls.gf = Option.objects.create(group=bun_group, title="Gluten-free", price=Decimal("1.50"), component=cls.gf_bun)
        cls.bun_key = f"{bun_group.id}.{cls.dc_bun.id}"
        addons = OptionGroup.objects.create(title="Add-ons", dish=cls.burger, pick=OptionGroup.ANY, addons=True)
        cls.avocado_addon = Option.objects.create(group=addons, title="Avocado", price=Decimal("2.25"), component=cls.avocado)
        cls.addons_key = str(addons.id)
        cls.ketchup_side = Extra.objects.create(dish=cls.burger, component=cls.ketchup, title="Ketchup")

        cls.coffee = Dish.objects.create(title="Coffee", price=Decimal("2.50"), station=cls.bar)
        DishComponent.objects.create(dish=cls.coffee, component=cls.shot, quantity=1)
        size = OptionGroup.objects.create(title="Size", dish=cls.coffee, required=True)
        Option.objects.create(group=size, title="Regular")
        cls.large = Option.objects.create(group=size, title="Large", price=Decimal("0.60"), multiplier=2)
        cls.size_key = str(size.id)
        cls.tea = Dish.objects.create(title="Tea", price=Decimal("2.00"), station=cls.bar)

        cls.combo = Combo.objects.create(title="Lunch combo", price=Decimal("16.00"))
        main = ComboSlot.objects.create(combo=cls.combo, title="Main", position=0)
        ComboSlotOption.objects.create(slot=main, dish=cls.burger, is_default=True)
        cls.drink = ComboSlot.objects.create(combo=cls.combo, title="Drink", position=1)
        ComboSlotOption.objects.create(slot=cls.drink, dish=cls.coffee, is_default=True)
        ComboSlotOption.objects.create(slot=cls.drink, dish=cls.tea, price=Decimal("0.50"))

        cls.menu = Menu.objects.create(title="Test menu", manual_on=True)
        cls.menu.dishes.set([cls.burger, cls.coffee, cls.tea])
        cls.menu.combos.set([cls.combo])

    @staticmethod
    def dish(dish, qty=1, cust=None, discount=None):
        return {"type": "dish", "id": dish.id, "qty": qty, "cust": cust or {}, **({"discount": discount} if discount else {})}

    @classmethod
    def lunch(cls, drink=None, qty=1, **extra):
        drink = drink or cls.coffee
        return {"type": "combo", "id": cls.combo.id, "qty": qty, "slots": {str(cls.drink.id): [{"dish": drink.id}]}, **extra}


class PricingTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def test_plain_dishes_are_priced_from_the_database(self):
        cart = price_cart([self.dish(self.burger, 2), self.dish(self.coffee)])
        self.assertEqual(cart.subtotal, Decimal("31.50"))
        self.assertEqual(cart.total, Decimal("31.50"))

    def test_extra_portions_cost_the_component_extra_price(self):
        cart = price_cart([self.dish(self.burger, cust={"parts": {str(self.dc_patty.id): 2, str(self.dc_onion.id): 0}})])
        self.assertEqual(cart.subtotal, Decimal("18.50"))
        self.assertEqual(cart.lines[0].picks[0].mods, ["2× patty", "No onion"])

    def test_options_addons_condiments_and_allergies(self):
        cust = {"options": {self.temp_key: self.well.id, self.bun_key: self.gf.id, self.addons_key: {str(self.avocado_addon.id): 1}},
                "condiments": {str(self.ketchup_side.id): 2}, "allergies": ["Dairy"], "note": "Cut in half"}
        cart = price_cart([self.dish(self.burger, cust=cust)])
        self.assertEqual(cart.subtotal, Decimal("18.25"))  # 14.50 + 1.50 bun + 2.25 avocado
        picked = cart.lines[0].picks[0]
        self.assertEqual(picked.mods, ["+ Avocado", "Gluten-free", "Well done", "2× Ketchup", "Allergy: dairy"])
        self.assertEqual(picked.note, "Cut in half")
        # The swapped bun is what gets used
        self.assertEqual(picked.use[self.gf_bun.id], 1)
        self.assertNotIn(self.bun.id, picked.use)

    def test_options_of_a_removed_part_are_ignored(self):
        cart = price_cart([self.dish(self.burger, cust={"parts": {str(self.dc_bun.id): 0}, "options": {self.bun_key: self.gf.id}})])
        self.assertEqual(cart.subtotal, Decimal("14.50"))

    def test_size_scales_what_is_used(self):
        cart = price_cart([self.dish(self.coffee, cust={"options": {self.size_key: self.large.id}})])
        self.assertEqual(cart.subtotal, Decimal("3.10"))
        self.assertEqual(cart.lines[0].picks[0].use[self.shot.id], 2)

    def test_invalid_customizations_are_refused(self):
        for cust in ({"parts": {str(self.dc_patty.id): 12}}, {"options": {self.temp_key: self.gf.id}},
                     {"options": {self.addons_key: {str(self.ketchup_side.id): 1}}}, {"options": {self.addons_key: {str(self.avocado_addon.id): 100}}},
                     {"options": {self.addons_key: [self.avocado_addon.id]}}, {"allergies": ["Glitter"]}):
            with self.assertRaises(OrderError, msg=cust):
                price_cart([self.dish(self.burger, cust=cust)])

    def test_add_ons_can_be_picked_many_times(self):
        cust = {"options": {self.addons_key: {str(self.avocado_addon.id): 3}}}
        picked = price_cart([self.dish(self.burger, cust=cust)]).lines[0].picks[0]
        self.assertEqual(picked.extra, Decimal("6.75"))
        self.assertEqual(picked.mods, ["+ 3× Avocado"])
        self.assertEqual(picked.use[self.avocado.id], 3)

    def test_parts_of_whole_pieces_go_up_to_ten_more(self):
        pierogi = Component.objects.create(title="Pierogi", unit_of_measurement="ea", inventory=500,
                                           extra_price=Decimal("0.75"))
        plate = Dish.objects.create(title="Pierogi plate", price=Decimal("12.00"), station=self.kitchen)
        part = DishComponent.objects.create(dish=plate, component=pierogi, quantity=8, adjustable=True)
        picked = price_cart([self.dish(plate, cust={"parts": {str(part.id): 18}})]).lines[0].picks[0]
        self.assertEqual(picked.extra, Decimal("7.50"))  # ten more at 0.75
        self.assertEqual(picked.use[pierogi.id], 18)
        self.assertEqual(price_cart([self.dish(plate, cust={"parts": {str(part.id): 5}})]).lines[0].picks[0].use[pierogi.id], 5)
        with self.assertRaises(OrderError):
            price_cart([self.dish(plate, cust={"parts": {str(part.id): 19}})])

    def test_required_and_optional_groups(self):
        sauce = OptionGroup.objects.create(title="Sauce", dish=self.tea)
        honey = Option.objects.create(group=sauce, title="Honey", price=Decimal("0.50"))
        self.assertEqual(price_cart([self.dish(self.tea)]).subtotal, Decimal("2.00"))  # optional: nothing picked
        self.assertEqual(price_cart([self.dish(self.tea, cust={"options": {str(sauce.id): honey.id}})]).subtotal, Decimal("2.50"))
        fillings = OptionGroup.objects.create(title="Fillings", dish=self.tea, pick=OptionGroup.ANY, required=True)
        lemon = Option.objects.create(group=fillings, title="Lemon")
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.tea)])
        cart = price_cart([self.dish(self.tea, cust={"options": {str(fillings.id): {str(lemon.id): 2}}})])
        self.assertEqual(cart.lines[0].picks[0].mods, ["+ 2× Lemon"])

    def test_combo_price_with_swaps(self):
        cart = price_cart([self.lunch(self.tea)])
        self.assertEqual(cart.subtotal, Decimal("16.50"))
        self.assertEqual([p.dish for p in cart.lines[0].picks], [self.burger, self.tea])

    def test_required_choices_start_on_their_defaults(self):
        cart = price_cart([{"type": "combo", "id": self.combo.id, "qty": 1, "slots": {}}])
        self.assertEqual(cart.subtotal, Decimal("16.00"))
        self.assertEqual([p.dish for p in cart.lines[0].picks], [self.burger, self.coffee])
        line = self.lunch()
        line["slots"][str(self.drink.id)] = []  # a required choice can't be left out
        with self.assertRaises(OrderError):
            price_cart([line])

    def test_optional_choices_and_several_picks(self):
        treat = ComboSlot.objects.create(combo=self.combo, title="Treat", position=2, required=False, picks=2)
        ComboSlotOption.objects.create(slot=treat, dish=self.tea, price=Decimal("1.00"))
        self.assertEqual(price_cart([self.lunch()]).subtotal, Decimal("16.00"))  # skipped unless picked
        line = self.lunch(slots={str(treat.id): [{"dish": self.tea.id}, {"dish": self.tea.id}]})
        cart = price_cart([line])
        self.assertEqual(cart.subtotal, Decimal("18.00"))
        self.assertEqual([p.upcharge for p in cart.lines[0].picks], [Decimal("0.00"), Decimal("0.00"), Decimal("1.00"), Decimal("1.00")])
        line["slots"][str(treat.id)].append({"dish": self.tea.id})  # three is one too many
        with self.assertRaises(OrderError):
            price_cart([line])

    def test_percent_off_combos(self):
        Combo.objects.filter(pk=self.combo.pk).update(pricing=Combo.PERCENT, percent_off=Decimal("10"))
        cart = price_cart([self.lunch(self.tea)])
        self.assertEqual(cart.subtotal, Decimal("14.85"))  # (14.50 + 2.00) less 10%, upcharges don't apply
        self.assertEqual(Combo.objects.get(pk=self.combo.pk).standard_price(), Decimal("15.30"))

    def test_hidden_combos_are_refused(self):
        Combo.objects.filter(pk=self.combo.pk).update(active=False)
        with self.assertRaises(OrderError):
            price_cart([self.lunch()])

    def test_combo_pick_must_be_an_option(self):
        line = self.lunch()
        line["slots"][str(self.drink.id)] = [{"dish": self.burger.id}]
        with self.assertRaises(OrderError):
            price_cart([line])
        line["slots"][str(self.drink.id)] = {"dish": self.coffee.id}  # picks are a list
        with self.assertRaises(OrderError):
            price_cart([line])

    def test_out_of_stock_dish_is_rejected(self):
        Dish.objects.filter(pk=self.tea.pk).update(in_stock=False)
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.tea)])
        with self.assertRaises(OrderError):
            price_cart([self.lunch(self.tea)])

    def test_condiments_are_free_per_order_then_charged(self):
        Condiment.objects.create(component=self.ketchup, free_per_order=2, price=Decimal("0.25"))
        ketchup = lambda n: {"condiments": {str(self.ketchup_side.id): n}}  # noqa: E731
        cart = price_cart([self.dish(self.burger, cust=ketchup(3)), self.dish(self.burger, cust=ketchup(2))])
        # 5 across the order: 2 free, then 1 on the first burger and 2 on the second
        self.assertEqual([line.unit_price for line in cart.lines], [Decimal("14.75"), Decimal("15.00")])
        self.assertEqual(cart.lines[1].selection["charged"], {str(self.ketchup.id): 2})
        self.assertEqual(cart.lines[0].picks[0].use[self.ketchup.id], 3)
        # Two burgers on one line with one each and one free: the odd free one goes to the customer
        Condiment.objects.filter(component=self.ketchup).update(free_per_order=1)
        cart = price_cart([self.dish(self.burger, 2, cust=ketchup(1))])
        self.assertEqual(cart.subtotal, Decimal("29.00"))
        Condiment.objects.filter(component=self.ketchup).update(free_per_order=Condiment.NO_LIMIT)
        self.assertEqual(price_cart([self.dish(self.burger, cust=ketchup(4))]).subtotal, Decimal("14.50"))
        kit = DishKit(dish_queryset().get(pk=self.burger.pk)).as_json()
        self.assertEqual((kit["condiments"][0]["free"], kit["condiments"][0]["price"]), (99, 25))

    def test_a_substitute_replaces_the_part_everywhere(self):
        wrap = Component.objects.create(title="Lettuce wrap", unit_of_measurement="ea", crafting_option="buy", inventory=50,
                                        extra_price=Decimal("1.00"))
        PartChoice.objects.create(part=self.dc_bun, component=wrap, price=Decimal("0.50"))
        DishComponent.objects.filter(pk=self.dc_bun.pk).update(choice_title="Bun")
        cust = {"swaps": {str(self.dc_bun.id): wrap.id}, "parts": {str(self.dc_bun.id): 2}}
        picked = price_cart([self.dish(self.burger, cust=cust)]).lines[0].picks[0]
        self.assertEqual(picked.extra, Decimal("1.50"))  # 0.50 for the swap + one extra wrap at its own extra price
        self.assertEqual((picked.use[wrap.id], picked.use.get(self.bun.id)), (2, None))
        self.assertEqual(picked.mods[:2], ["Lettuce wrap", "2× lettuce wrap"])
        self.assertEqual(picked.selection["swaps"], {str(self.dc_bun.id): wrap.id})
        part = DishKit(dish_queryset().get(pk=self.burger.pk)).as_json()["parts"][0]
        self.assertEqual((part["title"], [c["title"] for c in part["choices"]]), ("Bun", ["Bun", "Lettuce wrap"]))
        # Left out: nothing to swap or pay for; something that isn't a choice is refused
        cust = {"swaps": {str(self.dc_bun.id): wrap.id}, "parts": {str(self.dc_bun.id): 0}}
        self.assertEqual(price_cart([self.dish(self.burger, cust=cust)]).subtotal, Decimal("14.50"))
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.burger, cust={"swaps": {str(self.dc_bun.id): self.onion.id}})])

    def test_unknown_items_are_rejected(self):
        with self.assertRaises(OrderError):
            price_cart([{"type": "dish", "id": 999999, "qty": 1}])
        with self.assertRaises(OrderError):
            price_cart([{"type": "dish", "id": self.tea.id, "qty": 0}])

    @mock.patch("admin_portal.store_info.tax_rate", new=lambda: Decimal("0.05"))
    def test_tax_is_charged_after_discounts(self):
        cart = price_cart([self.dish(self.burger)], order_discount={"manual": {"kind": "amt", "value": "4.50"}}, can_manual=True)
        self.assertEqual(cart.tax, Decimal("0.50"))
        self.assertEqual(cart.total, Decimal("10.50"))


class DiscountTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.student = Discount.objects.create(name="Student", kind="pct", value=Decimal("15"))
        cls.coupon = Discount.objects.create(name="Welcome", kind="amt", value=Decimal("5"), scope="order", code="welcome",
                                             online=True, max_uses=1)

    def test_item_and_order_discounts(self):
        cart = price_cart([self.dish(self.burger, 2, discount={"offer": self.student.id}), self.dish(self.coffee)],
                          order_discount={"code": "WELCOME"})
        self.assertEqual(cart.lines[0].discount.amount, Decimal("4.35"))  # 15% of 29.00
        self.assertEqual(cart.order_discount.amount, Decimal("5.00"))
        self.assertEqual(cart.total, Decimal("31.50") - Decimal("9.35"))

    def test_codes_are_case_insensitive_and_checked(self):
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.burger)], order_discount={"code": "NOPE"})
        with self.assertRaises(OrderError):  # an order coupon can't go on one item
            price_cart([self.dish(self.burger, discount={"code": "welcome"})])

    def test_manual_discounts_need_permission(self):
        spec = {"manual": {"kind": "pct", "value": "10"}}
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.burger)], order_discount=spec)
        self.assertEqual(price_cart([self.dish(self.burger)], order_discount=spec, can_manual=True).discount, Decimal("1.45"))

    def test_conditions(self):
        happy = Discount.objects.create(name="Happy hour", kind="pct", value=Decimal("10"), weekdays="12345",
                                        start_time=datetime.time(14), end_time=datetime.time(17), min_items=2)
        tz = timezone.get_current_timezone()
        tuesday_3pm = datetime.datetime(2026, 10, 13, 15, 0, tzinfo=tz)
        lines = [self.dish(self.burger), self.dish(self.coffee)]
        self.assertEqual(price_cart(lines, order_discount={"offer": happy.id}, now=tuesday_3pm).discount, Decimal("1.70"))
        for when, cart_lines in ((tuesday_3pm.replace(hour=18), lines), (tuesday_3pm + datetime.timedelta(days=5), lines),
                                 (tuesday_3pm, lines[:1])):
            with self.assertRaises(OrderError):
                price_cart(cart_lines, order_discount={"offer": happy.id}, now=when)

    def test_item_discount_limited_to_some_dishes(self):
        self.student.dishes.set([self.coffee])
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.burger, discount={"offer": self.student.id})])

    def test_lenient_quote_reports_instead_of_failing(self):
        cart = price_cart([self.dish(self.burger)], order_discount={"code": "NOPE"}, strict=False)
        self.assertEqual(cart.discount, 0)
        self.assertEqual(cart.order_discount_error, "That code isn't valid.")

    def test_use_is_counted_and_limited(self):
        create_order(lines=[self.dish(self.burger)], channel="web", initial_status=0, order_discount={"code": "welcome"})
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.times_used, 1)
        with self.assertRaises(OrderError):
            create_order(lines=[self.dish(self.burger)], channel="web", initial_status=0, order_discount={"code": "welcome"})

    def test_register_only_coupons_are_refused_online(self):
        Discount.objects.create(name="Staff", kind="pct", value=Decimal("50"), code="STAFF")
        with self.assertRaises(OrderError):
            price_cart([self.dish(self.burger)], order_discount={"code": "STAFF"}, channel="web")


class CouponTests(MenuFixture, TestCase):
    """Coupons (the admin's Coupons page): what they come off, where they work and who can use them."""
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def coupon(self, code, **fields):
        return Discount.objects.create(name=code, code=code, kind=fields.pop("kind", "pct"), value=Decimal(fields.pop("value", "10")),
                                       channels=fields.pop("channels", ["store", "pickup", "delivery"]), **fields)

    def test_menus_items_and_the_cap(self):
        breakfast = Menu.objects.create(title="Breakfast")
        self.coffee.menu.add(breakfast)
        self.coupon("MORNING", value="50", target="menus", scope="order").menus.add(breakfast)
        cart = price_cart([self.dish(self.burger), self.dish(self.coffee, 2)], order_discount={"code": "MORNING"})
        self.assertEqual(cart.order_discount.amount, Decimal("2.50"))  # half the coffees only
        self.coupon("BURGER", value="20", target="items", max_amount=Decimal("2.00")).dishes.add(self.burger)
        cart = price_cart([self.dish(self.burger, 2), self.dish(self.coffee)], order_discount={"code": "BURGER"})
        self.assertEqual(cart.order_discount.amount, Decimal("2.00"))  # 20% of 29.00, capped
        with self.assertRaisesMessage(OrderError, "Nothing in this order is covered by BURGER."):
            price_cart([self.dish(self.coffee)], order_discount={"code": "BURGER"})

    def test_free_delivery(self):
        from events.models import StoreHours
        hours = StoreHours.load()
        hours.delivery_fee = Decimal("4.99")
        hours.save()
        self.coupon("FREEDEL", value="100", target="delivery", scope="order", channels=["delivery"], min_subtotal=Decimal("10"))
        plain = price_cart([self.dish(self.burger)], channel="delivery")
        self.assertEqual((plain.fee_total, plain.total), (Decimal("4.99"), Decimal("19.49")))
        free = price_cart([self.dish(self.burger)], channel="delivery", order_discount={"code": "FREEDEL"})
        self.assertEqual((free.discount, free.fee_total, free.total), (Decimal("0"), Decimal("0.00"), Decimal("14.50")))
        with self.assertRaisesMessage(OrderError, "can't be used on pickup orders"):
            price_cart([self.dish(self.burger)], channel="web", order_discount={"code": "FREEDEL"})
        order = create_order(lines=[self.dish(self.burger)], channel="delivery", order_discount={"code": "FREEDEL"},
                             initial_status=OrderStation.STATUS_PENDING, verify_payment=lambda left: None)
        self.assertEqual((order.fees, order.total, order.fee_lines.get().amount), (Decimal("0.00"), Decimal("14.50"), Decimal("4.99")))
        self.assertEqual(order.discounts.get().amount, Decimal("4.99"))

    def test_signed_in_customers_first_order_and_per_customer(self):
        ana = User.objects.create_user("ana", password="x")
        self.coupon("WELCOME", first_order=True, per_customer=1, channels=["pickup"])
        with self.assertRaisesMessage(OrderError, "Sign in to use WELCOME."):
            price_cart([self.dish(self.burger)], channel="web", order_discount={"code": "WELCOME"})
        self.assertTrue(price_cart([self.dish(self.burger)], channel="web", order_discount={"code": "WELCOME"}, customer=ana).order_discount)
        create_order(lines=[self.dish(self.burger)], channel="web", order_discount={"code": "WELCOME"}, customer=ana,
                     initial_status=OrderStation.STATUS_PENDING, verify_payment=lambda left: None)
        with self.assertRaisesMessage(OrderError, "WELCOME is for a first order."):
            price_cart([self.dish(self.burger)], channel="web", order_discount={"code": "WELCOME"}, customer=ana)


class AutomaticDiscountTests(MenuFixture, TestCase):
    """Automatic discounts (the admin's Discounts page): they apply by themselves, the best one wins."""
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def auto(self, name, **fields):
        return Discount.objects.create(name=name, kind=fields.pop("kind", "pct"), value=Decimal(fields.pop("value", "10")), automatic=True,
                                       scope="order", channels=fields.pop("channels", ["store", "pickup", "delivery"]), **fields)

    def test_the_best_one_applies_by_itself(self):
        from pos_server.pricing import offers_for_register
        self.auto("Ten percent")
        five = self.auto("Five dollars", kind="amt", value="5")
        cart = price_cart([self.dish(self.burger, 2)])
        self.assertEqual((cart.auto_discount.label, cart.discount), ("Five dollars", Decimal("5.00")))  # 10% of 29.00 is less
        self.assertEqual(offers_for_register(), [])
        order = create_order(lines=[self.dish(self.burger, 2)], channel="store", initial_status=OrderStation.STATUS_APPROVED,
                             verify_payment=lambda left: None)
        self.assertEqual((order.discounts.get().discount, order.total), (five, Decimal("24.00")))
        five.refresh_from_db()
        self.assertEqual(five.times_used, 1)

    def test_with_a_coupon_the_bigger_saving_wins_unless_it_stacks(self):
        happy = self.auto("Happy hour", value="10")
        Discount.objects.create(name="Big", code="BIG20", kind="pct", value=Decimal("20"), scope="order", channels=["store"])
        Discount.objects.create(name="Small", code="SMALL5", kind="pct", value=Decimal("5"), scope="order", channels=["store"])
        cart = price_cart([self.dish(self.burger, 2)], order_discount={"code": "BIG20"})
        self.assertEqual((cart.auto_discount, cart.order_discount.amount), (None, Decimal("5.80")))
        cart = price_cart([self.dish(self.burger, 2)], order_discount={"code": "SMALL5"})
        self.assertEqual((cart.order_discount, cart.auto_discount.amount), (None, Decimal("2.90")))
        self.assertEqual(cart.order_discount_error, "Happy hour saves more, so SMALL5 isn’t used.")
        happy.stacks = True
        happy.save()
        cart = price_cart([self.dish(self.burger, 2)], order_discount={"code": "SMALL5"})
        self.assertEqual((cart.auto_discount.amount, cart.order_discount.amount, cart.discount), (Decimal("2.90"), Decimal("1.31"), Decimal("4.21")))

    def test_hours_who_and_free_delivery(self):
        import datetime
        from django.utils import timezone
        from events.models import StoreHours
        from pos_server.pricing import badge_for, badges
        monday_8am = timezone.make_aware(datetime.datetime(2026, 10, 19, 8, 0))
        early = self.auto("Early bird", value="20", target="items", weekdays="12345", start_time=datetime.time(7), end_time=datetime.time(9), badge=True)
        early.dishes.add(self.coffee)
        self.assertEqual(price_cart([self.dish(self.coffee)], now=monday_8am).auto_discount.amount, Decimal("0.50"))
        self.assertIsNone(price_cart([self.dish(self.coffee)], now=monday_8am + datetime.timedelta(hours=2)).auto_discount)
        self.assertIsNone(price_cart([self.dish(self.coffee)], now=monday_8am + datetime.timedelta(days=5)).auto_discount)  # Saturday
        found = badges("online", now=monday_8am)
        self.assertEqual((badge_for(found, self.coffee), badge_for(found, self.burger)), ("20% off", ""))
        self.assertEqual(badges("online", now=monday_8am + datetime.timedelta(hours=2)), {})
        early.delete()
        self.auto("Members", audience="members")
        self.assertIsNone(price_cart([self.dish(self.burger)], channel="web").auto_discount)
        ana = User.objects.create_user("ana", password="x")
        self.assertEqual(price_cart([self.dish(self.burger)], channel="web", customer=ana).auto_discount.label, "Members")
        Discount.objects.all().delete()
        hours = StoreHours.load()
        hours.delivery_fee = Decimal("4.99")
        hours.save()
        self.auto("Free delivery", value="100", target="delivery", channels=["delivery"], min_subtotal=Decimal("10"))
        cart = price_cart([self.dish(self.burger)], channel="delivery")
        self.assertEqual((cart.discount, cart.fee_total, cart.total), (Decimal("0"), Decimal("0.00"), Decimal("14.50")))

    def test_staff_only_needs_a_staff_card(self):
        from gift_cards.models import StaffCard, StaffCardType
        self.auto("Staff meal", value="50", audience="staff")
        self.assertIsNone(price_cart([self.dish(self.burger)]).auto_discount)
        dana = User.objects.create_user("dana", is_staff=True)
        kind = StaffCardType.objects.create(name="Shift meal", kind=StaffCardType.BALANCE, amount=Decimal("10"), channels=["store"])
        card = StaffCard.objects.create(type=kind, user=dana, number=StaffCard.new_number(), balance=Decimal("10"))
        self.assertEqual(price_cart([self.dish(self.burger)], staff_cards=[card]).auto_discount.amount, Decimal("7.25"))



class CreateOrderTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def test_order_rows_and_statuses(self):
        cust = {"parts": {str(self.dc_onion.id): 0}, "note": "Extra crispy"}
        order = create_order(lines=[self.dish(self.burger, 2, cust=cust), self.lunch(self.tea)], channel="store",
                             initial_status=OrderStation.STATUS_APPROVED, name="Olena")
        self.assertEqual(order.total, Decimal("45.50"))
        self.assertFalse(order.picked_up)
        self.assertEqual(order.station_status_map(), {"kitchen": 1, "bar": 1})
        burger = order.items.get(dish=self.burger, parent=None)
        self.assertEqual((burger.quantity, burger.mods, burger.note), (2, ["No onion"], "Extra crispy"))
        combo = order.items.get(combo=self.combo)
        self.assertEqual([(c.title, c.slot) for c in combo.children.all()], [("Burger", "Main"), ("Tea", "Drink")])

    def test_stock_follows_customizations(self):
        cust = {"parts": {str(self.dc_patty.id): 2}, "options": {self.bun_key: self.gf.id}}
        create_order(lines=[self.dish(self.burger, 3, cust=cust)], channel="store", initial_status=1)
        for component, left in ((self.patty, 94), (self.gf_bun, 7), (self.bun, 100), (self.onion, 97)):
            component.refresh_from_db()
            self.assertEqual(component.inventory, left, component.title)

    def test_dish_goes_out_of_stock_when_component_runs_low(self):
        create_order(lines=[self.dish(self.burger, 5, cust={"options": {self.bun_key: self.gf.id}}),
                            self.dish(self.burger, 5, cust={"options": {self.bun_key: self.gf.id}})],
                     channel="store", initial_status=1)
        self.gf.refresh_from_db()
        self.assertFalse(self.gf.available)
        self.assertTrue(Dish.objects.get(pk=self.burger.pk).in_stock)  # the standard bun is still there

    def test_adding_a_missing_component_takes_a_dish_out_of_stock(self):
        empty = Component.objects.create(title="Empty", unit_of_measurement="ea", inventory=0)
        DishComponent.objects.create(dish=self.tea, component=empty, quantity=1)
        self.assertFalse(Dish.objects.get(pk=self.tea.pk).in_stock)

    def test_self_crafting_component_never_blocks_its_dish(self):
        create_order(lines=[self.dish(self.coffee, 5)], channel="store", initial_status=1)
        self.assertTrue(Dish.objects.get(pk=self.coffee.pk).in_stock)

    def test_register_payments_must_add_up(self):
        drawer = CashDrawerSession.objects.create(opening_amount=Decimal("100"))
        with self.assertRaises(OrderError):
            create_order(lines=[self.dish(self.tea)], channel="store", initial_status=1, drawer=drawer,
                         payments=[{"method": "cash", "amount": "1.00"}])
        with self.assertRaises(OrderError):  # cash needs an open drawer
            create_order(lines=[self.dish(self.tea)], channel="store", initial_status=1,
                         payments=[{"method": "cash", "amount": "2.00"}])
        order = create_order(lines=[self.dish(self.tea)], channel="store", initial_status=1, drawer=drawer,
                             payments=[{"method": "cash", "amount": "2.00", "tendered": "5.00"}])
        self.assertEqual(order.payments.get().change, Decimal("3.00"))

    def test_expected_total_must_match(self):
        with self.assertRaises(OrderError):
            create_order(lines=[self.dish(self.tea)], channel="store", initial_status=1, expected_total="1.00")

    def test_gift_card_partial_payment_with_cents(self):
        card = GiftCard.objects.create(available_balance=Decimal("10.00"))
        order = create_order(lines=[self.dish(self.burger)], channel="store", initial_status=1,
                             gift_card_payments=[(card.number, 3.5)])
        card.refresh_from_db()
        self.assertEqual(card.available_balance, Decimal("6.50"))
        self.assertEqual(GiftCardAuthorization.objects.get(order=order).charged_balance, Decimal("3.50"))
        self.assertEqual(order.payments.get().method, OrderPayment.GIFT)

    def test_failed_order_rolls_everything_back(self):
        card = GiftCard.objects.create(available_balance=Decimal("1.00"))
        with self.assertRaises(OrderError):
            create_order(lines=[self.dish(self.burger)], channel="store", initial_status=1,
                         gift_card_payments=[(card.number, "5.00")])
        self.assertFalse(Order.objects.exists())
        self.patty.refresh_from_db()
        self.assertEqual(self.patty.inventory, 100)

    def test_payment_check_can_block_the_order(self):
        def unpaid(remaining):
            raise OrderError("unpaid")
        with self.assertRaises(OrderError):
            create_order(lines=[self.dish(self.tea)], channel="web", initial_status=0, verify_payment=unpaid)
        self.assertFalse(Order.objects.exists())

    def test_prep_time_set_when_last_station_finishes(self):
        order = create_order(lines=[self.dish(self.burger), self.dish(self.tea)], channel="store", initial_status=1)
        order.set_station_status(["kitchen"], OrderStation.STATUS_DONE)
        self.assertIsNone(Order.objects.get(pk=order.pk).prep_time)
        order.set_station_status(["bar"], OrderStation.STATUS_DONE)
        self.assertIsNotNone(Order.objects.get(pk=order.pk).prep_time)

    def test_a_scheduled_order_s_prep_time_counts_from_its_time(self):
        """Placed at 6:10 for 6:35: the 25 minutes it waited aren't the kitchen's (they used to be counted)."""
        later = create_order(lines=[self.dish(self.tea)], channel="web", initial_status=1,
                             start_time=timezone.now() + datetime.timedelta(minutes=25))
        later.set_station_status(["bar"], OrderStation.STATUS_DONE)  # done early: nothing to tell
        self.assertIsNone(Order.objects.get(pk=later.pk).prep_time)
        earlier = create_order(lines=[self.dish(self.tea)], channel="web", initial_status=1)
        Order.objects.filter(pk=earlier.pk).update(timestamp=timezone.now() - datetime.timedelta(hours=1),
                                                   start_time=timezone.now() - datetime.timedelta(minutes=12))
        earlier.refresh_from_db()
        earlier.set_station_status(["bar"], OrderStation.STATUS_DONE)
        self.assertEqual(round(Order.objects.get(pk=earlier.pk).prep_time.total_seconds() / 60), 12)

    def test_order_ready_signal_fires_once(self):
        from .signals import order_ready
        received = []
        handler = lambda sender, order, **kw: received.append(order.pk)
        order_ready.connect(handler)
        try:
            order = create_order(lines=[self.dish(self.burger), self.dish(self.tea)], channel="store", initial_status=1)
            order.set_station_status(["kitchen"], OrderStation.STATUS_DONE)
            order.set_station_status(["bar"], OrderStation.STATUS_DONE)
            order.set_station_status(["bar"], OrderStation.STATUS_DONE)
        finally:
            order_ready.disconnect(handler)
        self.assertEqual(received, [order.pk])


class DisposableTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

        def disposable(title, counted, types, inventory=100, **fields):
            ingredient = Ingredient.objects.create(title=title, unit_of_measurement="ea", pack_size=100, pack_price=Decimal("10.00"), inventory=inventory)
            return Disposable.objects.create(ingredient=ingredient, counted=counted, order_types=types, **fields)

        cls.clamshell = disposable("Clamshell", Disposable.PER_DISH, ["pickup", "delivery"])
        cls.clamshell.dishes.add(cls.burger)
        cls.bag = disposable("Paper bag", Disposable.PER_ORDER, ["pickup"], fee=True, fee_label="Paper bag", fee_price=Decimal("0.25"))
        cls.napkins = disposable("Napkins", Disposable.PER_ORDER, ["dine_in", "pickup"], count=2)
        cls.straw = disposable("Straw", Disposable.ON_REQUEST, ["pickup"])

    def test_order_type(self):
        self.assertEqual([order_type("store"), order_type("store", True), order_type("web", False), order_type("delivery")],
                         ["dine_in", "pickup", "dine_in", "delivery"])

    def test_to_go_orders_use_packaging_and_pay_the_bag_fee(self):
        lines = [self.dish(self.burger, 2), self.dish(self.coffee)]
        here = price_cart(lines)
        self.assertEqual(([(d.ingredient.title, n) for d, n in here.disposables], here.fees), ([("Napkins", 2)], []))
        cart = price_cart(lines, to_go=True)
        self.assertEqual(sorted((d.ingredient.title, n) for d, n in cart.disposables), [("Clamshell", 2), ("Napkins", 2), ("Paper bag", 1)])
        self.assertEqual(cart.total, cart.subtotal + Decimal("0.25"))
        self.assertEqual(cart.as_json()["fees"], [{"label": "Paper bag", "quantity": 1, "amount": 25}])
        order = create_order(lines=lines, channel="store", to_go_order=True, initial_status=OrderStation.STATUS_APPROVED,
                             payments=[{"method": "card", "amount": str(cart.total)}])
        self.assertEqual((order.fees, order.total), (Decimal("0.25"), cart.total))
        self.assertEqual(list(order.fee_lines.values_list("label", "amount")), [("Paper bag", Decimal("0.25"))])
        self.assertEqual(Ingredient.objects.get(pk=self.clamshell.ingredient_id).inventory, 98)
        self.assertEqual({u.disposable_id: u.quantity for u in order.disposable_uses.all()},
                         {self.clamshell.id: 2, self.bag.id: 1, self.napkins.id: 2})
        self.assertEqual(Ingredient.objects.get(pk=self.straw.ingredient_id).inventory, 100)  # on request: nobody asks yet


class MenuScheduleTests(TestCase):
    """Several menus can be live; automatic ones follow their rules (pos_server.menu_schedule)."""

    def at(self, weekday, hour, minute=0):
        monday = datetime.date(2026, 10, 19)  # a Monday
        return timezone.make_aware(datetime.datetime.combine(monday + datetime.timedelta(days=weekday), datetime.time(hour, minute)))

    def weekly(self, menu, kind, days, hour):
        return MenuRule.objects.create(menu=menu, kind=kind, type=MenuRule.WEEKLY, days=days, time=datetime.time(hour))

    def test_manual_menus_and_drafts(self):
        on = Menu.objects.create(title="On", manual_on=True, position=1)
        Menu.objects.create(title="Off")
        Menu.objects.create(title="Draft", manual_on=True, draft=True)
        top = Menu.objects.create(title="Top", manual_on=True, position=0)
        self.assertEqual(Menu.live_menus(), [top, on])
        self.assertEqual(Menu.active(), top)

    def test_weekly_rules_and_overnight(self):
        lunch = Menu.objects.create(title="Lunch", auto=True)
        self.weekly(lunch, "on", "0123456", 11)
        self.weekly(lunch, "off", "0123456", 21)
        late = Menu.objects.create(title="Late", auto=True)
        self.weekly(late, "on", "4", 22)  # Friday 10 PM ...
        self.weekly(late, "off", "5", 2)  # ... to Saturday 2 AM
        self.assertTrue(lunch.is_live(self.at(2, 12)))
        self.assertFalse(lunch.is_live(self.at(2, 22)))
        self.assertTrue(late.is_live(self.at(5, 1)))
        self.assertFalse(late.is_live(self.at(5, 3)))
        self.assertIn("Turns off today at 9:00 PM", Schedule().next_change(lunch, self.at(2, 12)))

    def test_date_ranges_and_another_menu_starting(self):
        breakfast = Menu.objects.create(title="Breakfast", auto=True)
        self.weekly(breakfast, "on", "0123456", 7)
        holiday = Menu.objects.create(title="Holiday", auto=True)
        MenuRule.objects.create(menu=holiday, kind="on", type=MenuRule.DATES, start_date=datetime.date(2026, 10, 21),
                                end_date=datetime.date(2026, 10, 22))
        MenuRule.objects.create(menu=breakfast, kind="off", type=MenuRule.MENU, other_menu=holiday)
        brunch = Menu.objects.create(title="Brunch", auto=True)
        self.weekly(brunch, "on", "56", 9)
        self.weekly(brunch, "off", "56", 14)
        MenuRule.objects.create(menu=brunch, kind="off", type=MenuRule.DATES, start_date=datetime.date(2026, 10, 24),
                                end_date=datetime.date(2026, 10, 24))
        self.assertTrue(holiday.is_live(self.at(2, 15)))  # Wednesday, in its dates
        self.assertFalse(holiday.is_live(self.at(4, 15)))
        self.assertFalse(brunch.is_live(self.at(5, 10)))  # kept off on Saturday the 24th
        self.assertTrue(brunch.is_live(self.at(6, 10)))
        # Turned off when another menu's weekly "on" fires (lunch at 11 here)
        lunch = Menu.objects.create(title="Lunch", auto=True)
        self.weekly(lunch, "on", "0123456", 11)
        MenuRule.objects.create(menu=breakfast, kind="off", type=MenuRule.MENU, other_menu=lunch)
        self.assertTrue(breakfast.is_live(self.at(1, 10)))
        self.assertFalse(breakfast.is_live(self.at(1, 12)))

    def test_the_register_rings_up_from_a_picked_live_menu(self):
        first = Menu.objects.create(title="First", manual_on=True, position=0)
        second = Menu.objects.create(title="Second", manual_on=True, position=1)
        Menu.objects.create(title="Off", position=2)
        request = mock.Mock(session={})
        from .register import register_menu
        self.assertEqual(register_menu(request), first)
        request.session["register_menu"] = second.id
        self.assertEqual(register_menu(request), second)
        second.manual_on = False
        second.save()
        self.assertEqual(register_menu(request), first)


@override_settings(ENFORCE_DEVICE_CHECK=False)
class KitchenDisplayTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.staff = crew(User.objects.create_user("cook", password="x", is_staff=True))

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("order_marking")

    def online_order(self, channel="web", **fields):
        return create_order(lines=[self.dish(self.burger), self.dish(self.tea)], channel=channel,
                            initial_status=OrderStation.STATUS_PENDING, **fields)

    def send(self, order, action, stations=(), **extra):
        body = {"orderId": order.id, "action": action, "filters": list(stations), **extra}
        return self.client.post(self.url, json.dumps(body), content_type="application/json")

    def statuses(self, order):
        return Order.objects.get(pk=order.pk).station_status_map()

    def test_screen_lists_active_orders_with_their_customizations(self):
        create_order(lines=[self.lunch(), self.dish(self.burger, cust={"parts": {str(self.dc_onion.id): 0}})],
                     channel="store", initial_status=1, cashier=self.staff)
        response = self.client.get(self.url, {"filter": "kitchen"})
        self.assertEqual(response.status_code, 200)
        order = response.context["orders"][0]
        self.assertEqual(order["cashier"], "cook")
        burger = next(d for d in order["dishes"] if d["combo"])
        self.assertEqual((burger["name"], burger["combo"], burger["slot"], burger["station"]), ("Burger", "Lunch combo", "Main", "kitchen"))
        self.assertIn([{"text": "No onion", "kind": "no"}], [d["tags"] for d in order["dishes"]])

    def test_filters_come_from_the_query(self):
        def filters(query):
            return self.client.get(self.url + query).context["filters"]
        codes = list(Station.objects.values_list("code", flat=True))
        self.assertEqual(filters("?filter=bar&filter=kitchen"), ["kitchen", "bar"])
        self.assertEqual(filters("?filter=bar,nope"), ["bar"])
        self.assertEqual(filters(""), codes)

    def test_mod_tags_say_what_kind_of_change_each_mod_is(self):
        cust = {"parts": {str(self.dc_onion.id): 0, str(self.dc_patty.id): 2},
                "options": {self.temp_key: self.well.id, self.addons_key: {str(self.avocado_addon.id): 1}},
                "condiments": {str(self.ketchup_side.id): 2}, "allergies": ["Peanuts"]}
        create_order(lines=[self.dish(self.burger, cust=cust), self.lunch()],
                     channel="store", initial_status=1)
        dishes = self.client.get(self.url).context["orders"][0]["dishes"]
        self.assertEqual([(t["text"], t["kind"]) for t in dishes[0]["tags"]],
                         [("2× patty", "add"), ("No onion", "no"), ("+ Avocado", "add"), ("Well done", "opt"), ("2× Ketchup", "side")])
        self.assertEqual(dishes[0]["allergies"], ["Peanuts"])
        self.assertEqual(dishes[1]["combo_tags"], [])
        self.assertNotEqual(dishes[0]["line"], dishes[1]["line"])

    def test_confirm_ready_pickup(self):
        order = self.online_order()
        self.assertEqual(self.send(order, "confirm", ["kitchen"]).json()["all_confirmed"], False)
        self.assertEqual(self.statuses(order), {"kitchen": 1, "bar": 0})
        self.send(order, "confirm", ["bar"])
        self.assertEqual(self.send(order, "ready", ["kitchen"]).json()["all_ready"], False)
        self.assertEqual(self.send(order, "pickup", ["kitchen"]).status_code, 409)
        self.assertEqual(self.send(order, "ready", ["bar"]).json()["all_ready"], True)
        self.assertEqual(self.statuses(order), {"kitchen": 2, "bar": 2})
        self.assertFalse(Order.objects.get(pk=order.pk).picked_up)
        self.assertEqual(self.send(order, "pickup", ["bar"]).status_code, 200)
        self.assertTrue(Order.objects.get(pk=order.pk).picked_up)

    def test_stations_record_when_they_confirm_and_finish(self):
        order = self.online_order()
        feed = lambda: self.client.get(self.url).context["orders"][0]
        self.assertIsNone(feed()["in_progress_at"])
        with mock.patch("django.utils.timezone.now", return_value=order.timestamp + datetime.timedelta(minutes=2)):
            self.send(order, "confirm", ["kitchen"])
        with mock.patch("django.utils.timezone.now", return_value=order.timestamp + datetime.timedelta(minutes=5)):
            self.send(order, "confirm", ["bar"])
        # In progress from the last confirmation
        self.assertEqual(feed()["in_progress_at"], (order.timestamp + datetime.timedelta(minutes=5)).isoformat())
        self.assertEqual(feed()["ready_at"], {})
        with mock.patch("django.utils.timezone.now", return_value=order.timestamp + datetime.timedelta(minutes=9)):
            self.send(order, "ready", ["kitchen"])
        self.assertEqual(feed()["ready_at"], {"kitchen": (order.timestamp + datetime.timedelta(minutes=9)).isoformat()})

    def test_register_orders_are_in_progress_from_the_start(self):
        order = create_order(lines=[self.dish(self.burger)], channel="store", initial_status=OrderStation.STATUS_APPROVED)
        self.assertEqual(order.in_progress_since(), order.timestamp)
        later = order.timestamp + datetime.timedelta(minutes=30)
        Order.objects.filter(pk=order.pk).update(start_time=later)  # scheduled: counts from the start time
        self.assertEqual(Order.objects.get(pk=order.pk).in_progress_since(), later)

    def test_ready_waits_for_every_station_to_confirm(self):
        order = self.online_order()
        self.send(order, "confirm", ["kitchen"])
        self.assertEqual(self.send(order, "ready", ["kitchen"]).status_code, 409)
        self.assertEqual(self.statuses(order)["kitchen"], 1)

    def test_couriers_pick_up_delivery_orders(self):
        order = self.online_order(channel="delivery")
        self.send(order, "confirm", ["kitchen", "bar"])
        self.send(order, "ready", ["kitchen", "bar"])
        self.assertEqual(self.send(order, "pickup", ["kitchen"]).status_code, 409)
        self.assertFalse(Order.objects.get(pk=order.pk).picked_up)

    def test_unknown_action_and_method(self):
        order = self.online_order()
        self.assertEqual(self.send(order, "explode").status_code, 400)
        self.assertEqual(self.client.put(self.url, "{}", content_type="application/json").status_code, 405)

    @mock.patch("payments.square.capture_authorization")
    def test_payment_captured_once_every_station_confirms(self, capture):
        transaction = Transaction.objects.create(amount=Decimal("16.50"), successful=True)
        auth = PaymentAuthorization.objects.create(payment_id="p1", amount=1650, currency="CAD", transaction=transaction)
        order = self.online_order(authorization=auth)
        self.send(order, "confirm", ["kitchen"])
        capture.assert_not_called()
        self.send(order, "confirm", ["bar"])
        capture.assert_called_once_with(auth)

    @mock.patch("payments.square.void_authorization")
    def test_reject_refunds_and_deletes(self, void):
        card = GiftCard.objects.create(available_balance=Decimal("20.00"))
        transaction = Transaction.objects.create(amount=Decimal("5.00"), successful=True)
        auth = PaymentAuthorization.objects.create(payment_id="p2", amount=500, currency="CAD", transaction=transaction)
        order = self.online_order(authorization=auth, gift_card_payments=[(card.number, "6.50")])
        response = self.send(order, "reject", ["kitchen"], reasons=["stock", "capacity"], text="  No buns left ")
        self.assertEqual(response.status_code, 200)
        void.assert_called_once_with(auth)
        self.assertFalse(Order.objects.filter(pk=order.pk).exists())
        self.assertEqual(RejectedOrder.objects.get(order_id=order.id).reason,
                         "Item out of stock; Kitchen at capacity: No buns left")
        card.refresh_from_db()
        self.assertEqual(card.available_balance, Decimal("20.00"))

    def test_rejecting_comes_from_a_group(self):
        marker = crew(User.objects.create_user("ash", password="x", is_staff=True), "app.marking")
        self.client.force_login(marker)
        self.assertFalse(self.client.get(self.url).context["can_reject"])
        order = self.online_order()
        self.assertEqual(self.send(order, "reject", text="Fryer is down").status_code, 403)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_reject_needs_a_known_reason(self):
        order = self.online_order()
        self.assertEqual(self.send(order, "reject", reasons=[], text=" ").status_code, 400)
        self.assertEqual(self.send(order, "reject", reasons=["bored"]).status_code, 400)
        self.assertEqual(self.send(order, "reject", text="Fryer is down").status_code, 200)
        self.assertEqual(RejectedOrder.objects.get(order_id=order.id).reason, "Fryer is down")

    @mock.patch("payments.square.void_authorization", side_effect=Exception("Square down"))
    def test_reject_keeps_order_if_refund_fails(self, void):
        transaction = Transaction.objects.create(amount=Decimal("16.50"), successful=True)
        auth = PaymentAuthorization.objects.create(payment_id="p3", amount=1650, currency="CAD", transaction=transaction)
        order = self.online_order(authorization=auth)
        response = self.send(order, "reject", ["kitchen"], reasons=["closing"])
        self.assertEqual(response.status_code, 502)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())


@override_settings(ENFORCE_DEVICE_CHECK=False)
class RegisterTests(MenuFixture, TestCase):
    def run(self, result=None):
        with mock.patch("payments.square.fill_card_details"):  # Square isn't asked for the card's details here
            return super().run(result)

    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.staff = crew(User.objects.create_user("cashier", password="x", is_staff=True, first_name="Dana"))
        cls.offer = Discount.objects.create(name="Student", kind="pct", value=Decimal("10"))

    def setUp(self):
        self.client.force_login(self.staff)

    def post(self, name, body):
        return self.client.post(reverse(name), json.dumps(body), content_type="application/json")

    def test_page_and_catalog(self):
        response = self.client.get(reverse("pos"))
        self.assertEqual(response.status_code, 200)
        catalog = self.client.get(reverse("register_catalog")).json()
        self.assertEqual({i["title"] for i in catalog["items"] if i["type"] != "gift"}, {"Burger", "Coffee", "Tea", "Lunch combo"})
        self.assertEqual(next(i for i in catalog["items"] if i["type"] == "combo")["ask"], "Choose a drink")
        kit = catalog["dishes"][str(self.burger.id)]["kit"]
        self.assertEqual([p["title"] for p in kit["parts"]], ["Bun", "Patty", "Onion"])
        self.assertEqual({g["title"] for g in kit["groups"]}, {"Temperature", "Bun", "Add-ons"})
        parts = {p["title"]: (p["standard"], p["max"]) for p in kit["parts"]}
        self.assertEqual(parts["Patty"], (1, 11))  # up to ten more
        self.assertEqual(next(g for g in kit["groups"] if g["title"] == "Add-ons")["pick"], "any")

    @override_settings(THROTTLE=True, THROTTLE_REQUESTS=1000)
    def test_quote_is_rate_limited_per_register(self):
        from django.core.cache import cache
        from pos_server import register
        cache.clear()
        body = {"lines": [self.dish(self.burger)]}
        with mock.patch("pavilion.throttle.time.time", return_value=1000.0):  # one window, however slow the run
            codes = [self.post("register_quote", body).status_code for _ in range(register.QUOTE_LIMIT)]
            last = self.post("register_quote", body)
        self.assertEqual(codes, [200] * register.QUOTE_LIMIT)
        self.assertEqual(last.status_code, 429)
        self.assertGreaterEqual(last.json()["retryAfter"], 1)

    def test_quote(self):
        data = self.post("register_quote", {"lines": [self.dish(self.burger, discount={"offer": self.offer.id}), self.lunch()],
                                            "orderDiscount": {"code": "NOPE"}}).json()
        self.assertEqual((data["subtotal"], data["discount"], data["total"]), (3050, 145, 2905))
        self.assertEqual(data["orderDiscountError"], "That code isn't valid.")
        self.assertEqual(self.post("register_quote", {"lines": [{"type": "dish", "id": 0}]}).status_code, 400)

    def test_cash_sale_needs_an_open_drawer(self):
        body = {"lines": [self.dish(self.burger)], "payments": [{"method": "cash", "amount": "14.50", "tendered": "20.00"}],
                "total": "14.50", "name": "Taras", "toGo": True}
        self.assertEqual(self.post("pos", body).status_code, 400)
        self.post("cash_drawer", {"action": "open", "amount": "200.00"})
        response = self.post("pos", body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["change"], 550)
        order = Order.objects.get()
        self.assertEqual((order.cashier, order.name, order.to_go_order), (self.staff, "Taras", True))

    def test_split_payment_with_a_gift_card(self):
        card = GiftCard.objects.create(available_balance=Decimal("5.00"))
        response = self.post("pos", {"lines": [self.dish(self.burger)], "total": "14.50", "payments": [
            {"method": "gift", "number": card.number, "amount": "5.00"}, terminal_card("9.50")]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(Order.objects.get().payments.values_list("method", flat=True)), ["card", "gift"])

    def test_a_free_order_needs_no_payment(self):
        crew(self.staff, "app.register", "act.discount")
        unpaid = self.post("pos", {"lines": [self.dish(self.tea)], "total": "2.00", "payments": []})
        self.assertEqual(unpaid.status_code, 400)
        card = GiftCard.objects.create(available_balance=Decimal("1.00"))
        short = self.post("pos", {"lines": [self.dish(self.tea)], "total": "2.00",
                                  "payments": [{"method": "gift", "number": card.number, "amount": "1.00"}]})
        self.assertEqual(short.status_code, 400)  # a gift card alone must cover the order too
        free = self.post("pos", {"lines": [self.dish(self.tea)], "orderDiscount": {"manual": {"kind": "pct", "value": "100"}},
                                 "total": "0.00", "payments": []})
        self.assertEqual(free.status_code, 200, free.content)
        order = Order.objects.get()
        self.assertEqual((order.total, order.payments.count()), (Decimal("0.00"), 0))

    def test_manual_discount_needs_the_permission(self):
        body = {"lines": [self.dish(self.tea)], "orderDiscount": {"manual": {"kind": "amt", "value": "1.00"}},
                "total": "1.00", "payments": [terminal_card("1.00")]}
        self.assertEqual(self.post("pos", body).status_code, 400)
        crew(self.staff, "app.register", "act.discount")  # a group with "Give discounts"
        self.assertEqual(self.post("pos", body).status_code, 200)

    def test_staff_cards_at_the_register(self):
        from gift_cards.models import StaffCard, StaffCardType
        marco = User.objects.create_user("marco", first_name="Marco", last_name="Bellini", is_staff=True)
        meal = StaffCardType.objects.create(name="Shift meal", amount=Decimal("12"), channels=["store"])
        off = StaffCardType.objects.create(name="Staff discount", kind="discount", discount_value=Decimal("50"), channels=["store"])
        balance = StaffCard.objects.create(type=meal, user=marco, number="1111222233334444", balance=Decimal("12"))
        discount = StaffCard.objects.create(type=off, user=marco, number="5555666677778888")
        cart = {"lines": [self.dish(self.burger)], "staffCards": [balance.number, discount.number, "0000"]}
        quote = self.post("register_quote", cart).json()
        self.assertEqual(quote["staffDiscount"]["amount"], 725)  # half the burger
        self.assertEqual([(c["type"], c.get("payable"), c["error"]) for c in quote["staffCards"]],
                         [("Shift meal", 725, ""), ("Staff discount", None, "")])
        self.assertEqual(len(quote["staffUnknown"]), 1)
        cart["staffCards"] = cart["staffCards"][:2]
        response = self.post("pos", {**cart, "total": "7.25", "payments": [{"method": "staff", "number": balance.number, "amount": "7.25"}]})
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get()
        self.assertEqual((order.name, order.discount), ("Marco Bellini", Decimal("7.25")))
        balance.refresh_from_db()
        self.assertEqual(balance.balance, Decimal("4.75"))
        too_much = self.post("pos", {"lines": [self.dish(self.burger)], "staffCards": [balance.number], "total": "14.50",
                                     "payments": [{"method": "staff", "amount": "10.00"}, {"method": "card", "amount": "4.50"}]})
        self.assertEqual(too_much.status_code, 400)

    def test_a_manager_can_approve_a_typed_in_discount(self):
        boss = crew(User.objects.create_user("priya", password="x", is_staff=True, first_name="Priya"), "act.discount")
        manager = Staff.objects.create(user=boss)
        manager.set_pin("2468")
        manager.save()
        boot = self.client.get(reverse("pos")).context["boot"]
        self.assertFalse(boot["canManual"])
        self.assertEqual(boot["approvers"], [{"id": manager.id, "name": "Priya"}])
        ask = {"staff": manager.id, "kind": "amt", "value": "1.00"}
        self.assertEqual(self.post("register_approve", {**ask, "pin": "0000"}).status_code, 403)
        approval = self.post("register_approve", {**ask, "pin": "2468"}).json()
        self.assertEqual(approval["by"], "Priya")

        def cart(manual):
            return {"lines": [self.dish(self.tea)], "orderDiscount": {"manual": manual}, "total": "1.00",
                    "payments": [terminal_card("1.00")]}
        # the approval is for $1.00 off, for this cashier
        self.assertEqual(self.post("pos", cart({"kind": "amt", "value": "1.50", "approval": approval["approval"]})).status_code, 400)
        self.assertEqual(self.post("pos", cart({"kind": "amt", "value": "1.00", "approval": "forged"})).status_code, 400)
        self.assertEqual(self.post("pos", cart({"kind": "amt", "value": "1.00", "approval": approval["approval"]})).status_code, 200)
        discount = Order.objects.get().discounts.get()
        self.assertEqual((discount.applied_by, discount.approved_by), (self.staff, boss))
        other = crew(User.objects.create_user("lee", password="x", is_staff=True), "app.register")
        self.client.force_login(other)
        self.assertEqual(self.post("pos", cart({"kind": "amt", "value": "1.00", "approval": approval["approval"]})).status_code, 400)

    @mock.patch("payments.square.gather_terminal_checkout")
    def test_card_checkout_checks_the_cart_first(self, checkout):
        import uuid
        from django.http import HttpResponse
        from payments.models import SquareTerminal
        from pos_server.devices import DEVICE_COOKIE, set_device_cookie
        from pos_server.models import EligibleDevice
        body = {"lines": [self.dish(self.burger)], "total": "14.50", "amount": "14.50", "payments": []}
        phone = self.post("register_card", body).json()  # no registered device, so no Terminal: a QR code for the phone
        self.assertTrue(phone["checkoutId"].startswith("phone-"))
        self.assertTrue(phone["phone"]["qr"].startswith("data:image/svg+xml"))
        self.assertIn("xmlns", phone["phone"]["qr"])  # without it an <img> shows nothing
        checkout.assert_not_called()
        device = EligibleDevice.objects.create(name="Front counter", token=uuid.uuid4())
        self.client.cookies[DEVICE_COOKIE] = set_device_cookie(HttpResponse(), device.token).cookies[DEVICE_COOKIE].value
        SquareTerminal.objects.create(register=device, status="PAIRED", device_id="store-terminal")
        checkout.return_value = mock.Mock(is_success=lambda: True, body={"checkout": {"id": "c1", "status": "PENDING"}})
        body = {"lines": [self.dish(self.burger)], "total": "14.50", "amount": "14.50", "payments": []}
        self.assertEqual(self.post("register_card", {**body, "total": "9.00"}).status_code, 400)
        self.assertEqual(self.post("register_card", {**body, "amount": "20.00"}).status_code, 400)
        checkout.assert_not_called()
        self.assertEqual(self.post("register_card", body).json()["checkoutId"], "c1")
        self.assertEqual(checkout.call_args.args[1], "store-terminal")
        from payments.models import TerminalCheckout
        self.assertEqual(TerminalCheckout.objects.get(checkout_id="c1").amount, Decimal("14.50"))  # kept in the database, not the cache

    def test_scheduled_orders_nudge_screens_when_they_start(self):
        """Nothing changes when a scheduled order's time comes, so the SSE heartbeat asks (models.nudge_started_orders)."""
        import datetime as dt
        from django.core.cache import cache
        from django.utils import timezone
        from pos_server.models import nudge_started_orders
        later = Order.objects.create(name="Later", start_time=timezone.now() + dt.timedelta(minutes=20))
        cache.delete_many(["orders:start-check", "orders:started-upto"])
        with mock.patch("pavilion.realtime.publish") as publish:
            self.assertFalse(nudge_started_orders())  # not its time yet
            cache.delete("orders:start-check")
            with mock.patch("pos_server.models.now", return_value=later.start_time + dt.timedelta(seconds=5)):
                self.assertTrue(nudge_started_orders())
                self.assertFalse(nudge_started_orders())  # another stream's heartbeat a moment later: already checked
                cache.delete("orders:start-check")
                self.assertFalse(nudge_started_orders())  # and it isn't announced twice
        publish.assert_called_once_with("orders")

    def test_media_moves_out_of_the_files_folder(self):
        """Migration 0033: names and addresses lose the old files/ folder; anything else is left alone."""
        import importlib
        move = importlib.import_module("pos_server.migrations.0033_media_out_of_files")
        bases, folders = {"/media/", "https://cdn.example.com/media/"}, {"branding", "screens"}
        value = {"logo": "files/branding/logo-1.png", "hero": "https://cdn.example.com/media/files/screens/a.png",
                 "slides": [{"image": "/media/files/screens/b.png"}], "note": "files/taxes are due", "n": 3}
        self.assertEqual(move._rename(value, bases, folders), {
            "logo": "branding/logo-1.png", "hero": "https://cdn.example.com/media/screens/a.png",
            "slides": [{"image": "/media/screens/b.png"}], "note": "files/taxes are due", "n": 3})

    def test_drawer_open_move_close(self):
        self.assertEqual(self.client.get(reverse("cash_drawer")).status_code, 200)
        self.post("cash_drawer", {"action": "open", "amount": "200.00"})
        self.assertEqual(self.post("cash_drawer", {"action": "open", "amount": "1"}).status_code, 409)
        self.post("pos", {"lines": [self.dish(self.burger)], "total": "14.50", "payments": [{"method": "cash", "amount": "14.50"}]})
        self.post("cash_drawer", {"action": "move", "amount": "-10.00", "reason": "Ice"})
        closed = self.post("cash_drawer", {"action": "close", "counted": "200.00"}).json()["closed"]
        self.assertEqual((closed["cashSales"], closed["paidOut"], closed["expected"]), (1450, 1000, 20450))
        drawer = CashDrawerSession.objects.get()
        self.assertEqual(drawer.difference, Decimal("-4.50"))
        self.assertFalse(drawer.is_open)

    def test_previous_counts_keep_every_closed_drawer_and_its_report(self):
        self.assertContains(self.client.get(reverse("drawer_counts")), "No counts yet")
        self.post("cash_drawer", {"action": "open", "amount": "200.00"})
        self.post("pos", {"lines": [self.dish(self.burger)], "total": "14.50", "payments": [{"method": "cash", "amount": "14.50"}]})
        self.post("cash_drawer", {"action": "move", "amount": "-10.00", "reason": "Ice"})
        self.assertContains(self.client.get(reverse("drawer_counts")), "No counts yet")  # an open drawer isn't a count
        self.post("cash_drawer", {"action": "close", "counted": "200.00"})
        first = CashDrawerSession.objects.get()
        page = self.client.get(reverse("drawer_counts"))
        report = page.context["report"]
        self.assertEqual(report["id"], first.id)
        self.assertEqual([(str(label), value) for label, value, extra in report["rows"]], [
            ("Opening balance", "$200.00"), ("Cash sales", "+$14.50"), ("Paid out", "−$10.00"),
            ("Expected in drawer", "$204.50"), ("Counted", "$200.00")])
        self.assertEqual((report["difference"], report["kind"], report["closed_by"]), ("−$4.50", "short", "Dana"))
        self.assertEqual([(m["amount"], m["reason"]) for m in report["moves"]], [("−$10.00", "Ice")])
        self.assertContains(page, "Print report")
        # A later drawer is listed first; the older one still opens with ?sel=, from any device
        self.post("cash_drawer", {"action": "open", "amount": "100.00"})
        self.post("cash_drawer", {"action": "close", "counted": "101.00"})
        page = self.client.get(reverse("drawer_counts"))
        self.assertEqual([c["difference"] for c in page.context["counts"]], ["+$1.00", "−$4.50"])
        self.assertEqual(page.context["report"]["kind"], "over")
        picked = self.client.get(reverse("drawer_counts"), {"sel": first.id})
        self.assertEqual(picked.context["report"]["id"], first.id)
        self.assertEqual([c["current"] for c in picked.context["counts"]], [False, True])
        self.assertEqual(self.client.get(reverse("drawer_counts"), {"sel": "999"}).context["report"]["kind"], "over")

    def test_a_link_to_a_report_opens_the_page_of_the_list_it_is_on(self):
        from .register import COUNTS_PER_PAGE
        now = timezone.now()
        drawers = [CashDrawerSession.objects.create(opening_amount=Decimal("100"), counted_amount=Decimal("100"),
                                                    expected_amount=Decimal("100"), opened_at=now - datetime.timedelta(days=n, hours=1),
                                                    closed_at=now - datetime.timedelta(days=n)) for n in range(COUNTS_PER_PAGE + 2)]
        page = self.client.get(reverse("drawer_counts"), {"sel": drawers[-1].id})
        self.assertEqual(page.context["page"].number, 2)
        self.assertEqual([c["current"] for c in page.context["counts"]], [False, True])
        self.assertEqual(len(self.client.get(reverse("drawer_counts")).context["counts"]), COUNTS_PER_PAGE)

    def test_counting_coins_and_notes_opens_and_closes_a_drawer(self):
        opened = self.post("cash_drawer", {"action": "open", "count": {"2000": 5, "25": 8, "5": 0}}).json()["drawer"]
        self.assertEqual(opened["opening"], 10200)
        closed = self.post("cash_drawer", {"action": "close", "count": {"2000": 5, "100": 3}}).json()["closed"]
        self.assertEqual((closed["counted"], [r["label"] for r in closed["countRows"]]), (10300, ["$20", "$1"]))
        drawer = CashDrawerSession.objects.get()
        self.assertEqual((drawer.opening_count, drawer.closing_count, drawer.counted_amount),
                         ({"2000": 5, "25": 8}, {"2000": 5, "100": 3}, Decimal("103.00")))
        report = self.client.get(reverse("drawer_counts")).context["report"]
        self.assertEqual(report["counted_rows"][0], {"label": "$20", "quantity": 5, "amount": "$100.00"})
        for bad in ({"3": 1}, {"2000": -1}, {"2000": "many"}, [1]):  # not a coin, not a quantity
            self.assertEqual(self.post("cash_drawer", {"action": "open", "count": bad}).status_code, 400 if bad != {"3": 1} else 200, bad)
            CashDrawerSession.objects.filter(closed_at__isnull=True).delete()

    def test_a_cash_drawer_is_picked_remembered_and_open_on_one_register(self):
        from .models import CashBox
        till = CashBox.objects.create(name="Front till", standard_amount=Decimal("200"))
        boot = self.client.get(reverse("cash_drawer")).context["boot"]
        self.assertEqual(boot["boxes"], [{"id": till.id, "name": "Front till", "amount": None, "standard": 20000, "openOn": None}])
        self.assertEqual(self.post("cash_drawer", {"action": "open", "amount": "200.00", "box": 999}).status_code, 409)
        self.assertEqual(self.post("cash_drawer", {"action": "open", "amount": "200.00", "box": till.id}).json()["drawer"]["box"], "Front till")
        # It can't be opened a second time (on another register) while it's open
        other = CashDrawerSession.objects.get()
        CashDrawerSession.objects.filter(pk=other.pk).update(device=EligibleDevice.objects.create(name="Register 2"))
        taken = self.post("cash_drawer", {"action": "open", "amount": "50.00", "box": till.id})
        self.assertEqual((taken.status_code, taken.json()["boxes"][0]["openOn"]), (409, "Register 2"))
        CashDrawerSession.objects.filter(pk=other.pk).update(device=None)
        closed = self.post("cash_drawer", {"action": "close", "counted": "260.00"}).json()
        self.assertEqual(closed["boxes"][0]["amount"], 26000)  # what the next person should find in it
        till.refresh_from_db()
        self.assertEqual(till.amount, Decimal("260.00"))
        # Opened with less than was left in it: kept, and said on the report
        self.post("cash_drawer", {"action": "open", "amount": "250.00", "box": till.id})
        self.post("cash_drawer", {"action": "close", "counted": "250.00"})
        latest = CashDrawerSession.objects.order_by("-id").first()
        self.assertEqual(latest.opening_expected, Decimal("260.00"))
        report = self.client.get(reverse("drawer_counts")).context["report"]
        self.assertEqual(report["device"], "Front till")
        self.assertIn("$260.00 was left in it (−$10.00)", report["opening_note"])
        # An archived drawer isn't offered
        CashBox.objects.update(archived=True)
        self.assertEqual(self.client.get(reverse("cash_drawer")).context["boot"]["boxes"], [])

    def test_deposits_take_counts_leave_the_float_and_get_banked(self):
        from . import deposits
        from .models import CashBox, CashDeposit
        till = CashBox.objects.create(name="Front till", standard_amount=Decimal("200"))
        self.assertContains(self.client.get(reverse("cash_deposits")), "No deposits yet")
        self.assertContains(self.client.get(reverse("cash_deposit_new")), "Nothing to deposit")
        self.post("cash_drawer", {"action": "open", "amount": "200.00", "box": till.id})
        self.assertEqual(deposits.depositable(), [])  # an open drawer has no count
        self.post("cash_drawer", {"action": "close", "counted": "686.35"})
        self.post("cash_drawer", {"action": "open", "amount": "50.00"})  # a temporary drawer
        self.post("cash_drawer", {"action": "close", "counted": "120.00"})
        temp, boxed = deposits.depositable()
        self.assertEqual((temp.box, boxed.box, deposits.suggested_left(boxed), deposits.suggested_left(temp)),
                         (None, till, Decimal("200"), Decimal("0")))
        form = self.client.get(reverse("cash_deposit_new"), {"count": boxed.id}).context["counts"]
        self.assertEqual([(c["place"], c["on"], c["left"]) for c in form], [("Register", False, "0.00"), ("Front till", True, "200.00")])
        url = reverse("cash_deposit_new")
        # Nothing ticked, keeping more than was counted, keeping everything: no deposit
        for data in ({}, {"counts": [boxed.id], f"left_{boxed.id}": "700"}, {"counts": [boxed.id], f"left_{boxed.id}": "686.35"},
                     {"counts": [boxed.id], f"left_{boxed.id}": "lots"}):
            self.assertEqual(self.client.post(url, data).status_code, 200, data)
        self.assertFalse(CashDeposit.objects.exists())
        # Both drawers in one envelope: the till keeps its float, the temporary drawer keeps nothing (whatever is posted)
        response = self.client.post(url, {"counts": [boxed.id, temp.id], f"left_{boxed.id}": "200.00", f"left_{temp.id}": "20"})
        deposit = CashDeposit.objects.get()
        self.assertRedirects(response, reverse("cash_deposit", args=[deposit.id]))
        self.assertEqual((deposit.amount, deposit.expected_amount, deposit.number, deposit.created_by, deposit.banked),
                         (Decimal("606.35"), Decimal("606.35"), f"{deposit.id:04d}", self.staff, False))
        self.assertEqual(sorted((line.session.place, line.left, line.amount) for line in deposit.lines.all()),
                         [("Front till", Decimal("200.00"), Decimal("486.35")), ("Register", Decimal("0"), Decimal("120.00"))])
        till.refresh_from_db()
        self.assertEqual(till.amount, Decimal("200.00"))
        self.assertEqual(deposits.depositable(), [])  # a count goes into one deposit only
        self.assertEqual(self.client.post(url, {"counts": [boxed.id], f"left_{boxed.id}": "0"}).status_code, 200)
        self.assertEqual(CashDeposit.objects.count(), 1)
        self.assertEqual(self.client.get(reverse("cash_drawer")).context["boot"]["last"]["left"], 0)  # the temporary drawer is empty
        # Its page: the slip, with a QR code back to it; then banked, and back
        page = self.client.get(reverse("cash_deposit", args=[deposit.id]))
        d = page.context["d"]
        self.assertEqual((d["amount"], d["lines"][0]["text"], d["lines"][1]["text"], d["banked"]),
                         ("$606.35", "$686.35 − $200.00 kept", "$120.00", False))
        self.assertTrue(d["qr"].startswith("data:image/svg+xml"))
        self.assertContains(page, "Checked by")
        self.assertEqual(self.client.get(reverse("cash_deposits")).context["waiting"], {"count": 1, "total": "$606.35"})
        self.client.post(reverse("cash_deposit", args=[deposit.id]), {"op": "bank"})
        deposit.refresh_from_db()
        self.assertEqual((deposit.banked, deposit.banked_by), (True, self.staff))
        self.assertEqual(self.client.get(reverse("cash_deposits")).context["waiting"]["count"], 0)
        self.client.post(reverse("cash_deposit", args=[deposit.id]), {"op": "unbank"})
        deposit.refresh_from_db()
        self.assertFalse(deposit.banked)
        self.assertEqual(self.client.get(reverse("cash_deposit", args=[999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("drawer_counts"), {"sel": boxed.id}).context["report"]["deposit"], deposit)

    def test_a_counted_envelope_keeps_its_count_and_a_reopened_drawer_cant_be_deposited(self):
        from . import deposits
        from .models import CashBox, CashDeposit
        till = CashBox.objects.create(name="Front till")
        self.post("cash_drawer", {"action": "open", "amount": "100.00", "box": till.id})
        self.post("cash_drawer", {"action": "close", "counted": "300.00"})
        first = CashDrawerSession.objects.get()
        self.post("cash_drawer", {"action": "open", "amount": "300.00", "box": till.id})
        self.assertEqual(deposits.depositable(), [])  # its cash is in the open drawer now
        self.post("cash_drawer", {"action": "close", "counted": "340.00"})
        second, = deposits.depositable()  # only the latest count of a cash drawer
        self.assertNotEqual(second, first)
        with self.assertRaises(deposits.DepositError):
            deposits.make_deposit(self.staff, [(first.id, Decimal("0"))])
        # The envelope was counted and came out $5 short: the deposit holds what was counted
        self.client.post(reverse("cash_deposit_new"), {"counts": [second.id], f"left_{second.id}": "100", "n2000": "11", "n500": "3"})
        deposit = CashDeposit.objects.get()
        self.assertEqual((deposit.expected_amount, deposit.amount, deposit.difference, deposit.count),
                         (Decimal("240.00"), Decimal("235.00"), Decimal("-5.00"), {"2000": 11, "500": 3}))
        d = self.client.get(reverse("cash_deposit", args=[deposit.id])).context["d"]
        self.assertEqual((d["notes"], d["coins"], d["difference"], d["kind"]), ("$235.00", "$0.00", "−$5.00", "short"))

    def test_deposits_need_the_drawer_app_but_a_deposit_opens_without_a_registered_device(self):
        from .models import CashDeposit
        deposit = CashDeposit.objects.create(created_by=self.staff, expected_amount=Decimal("50"), amount=Decimal("50"))
        with override_settings(ENFORCE_DEVICE_CHECK=True):  # the slip's QR code is scanned with any phone
            self.assertEqual(self.client.get(reverse("cash_deposit", args=[deposit.id])).status_code, 200)
            self.assertNotEqual(self.client.get(reverse("cash_deposits")).status_code, 200)
        other = crew(User.objects.create_user("till", password="x", is_staff=True), "app.register")
        self.client.force_login(other)
        for name, args in (("cash_deposits", []), ("cash_deposit_new", []), ("cash_deposit", [deposit.id])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403, name)
        self.assertEqual(self.client.post(reverse("cash_deposit", args=[deposit.id]), {"op": "bank"}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("cash_deposit", args=[deposit.id])).status_code, 302)

    def test_previous_counts_need_the_drawer_app(self):
        cashier = crew(User.objects.create_user("till", password="x", is_staff=True), "app.register")
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(reverse("drawer_counts")).status_code, 403)

    def test_the_drawer_and_paying_cash_out_come_from_groups(self):
        cashier = crew(User.objects.create_user("lee", password="x", is_staff=True), "app.register")
        self.client.force_login(cashier)
        self.assertContains(self.client.get(reverse("cash_drawer")), "Ask a manager", status_code=403)
        crew(cashier, "app.drawer")
        self.post("cash_drawer", {"action": "open", "amount": "100.00"})
        self.assertEqual(self.post("cash_drawer", {"action": "move", "amount": "-10.00", "reason": "Ice"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("cash_drawer")), 'id="open-move">')


@override_settings(ENFORCE_DEVICE_CHECK=False)
class LockScreenTests(TestCase):
    """Without a registered device (the check is off), each browser keeps its own list: its id is the
    pavilion_register cookie the lock screen sets."""
    def setUp(self):
        self.client.get(reverse("register_lock"))  # this browser gets its id
        self.user = crew(User.objects.create_user("dana", password="x", is_staff=True, first_name="Dana"))
        self.staff = Staff.objects.create(user=self.user)
        self.staff.set_pin("1234")
        self.staff.save()
        self.used_here(self.user)  # Dana used this register before

    def used_here(self, user):
        from .register import BROWSER_COOKIE
        RegisterSignIn.record(None, user, self.client.cookies[BROWSER_COOKIE].value.split(":")[0])

    def listed(self, client=None):
        return [s["name"] for s in (client or self.client).get(reverse("register_lock")).context["staff"]]

    def unlock(self, pin):
        return self.client.post(reverse("register_lock"), json.dumps({"staff": self.staff.id, "pin": pin}),
                                content_type="application/json")

    def test_pin_signs_in_and_lock_signs_out(self):
        page = self.client.get(reverse("register_lock"))
        self.assertEqual(page.context["staff"], [{"id": self.staff.id, "name": "Dana", "pin": True}])
        self.assertNotEqual(self.staff.pin, "1234")  # stored hashed
        self.assertEqual(self.unlock("1111").status_code, 403)
        response = self.unlock("1234")
        self.assertEqual(response.json()["name"], "Dana")
        self.assertEqual(self.client.get(reverse("pos")).status_code, 200)
        self.client.post(reverse("register_lock"), {"action": "lock"})
        self.assertRedirects(self.client.get(reverse("pos")), f'{reverse("register_lock")}?next=%2Frestaurant%2Fregister',
                             fetch_redirect_response=False)

    def test_pins_are_quick_to_check_and_old_hashes_upgrade(self):
        import time
        from django.contrib.auth.hashers import make_password
        self.assertTrue(self.staff.pin.startswith("pin_pbkdf2_sha256$"))
        started = time.perf_counter()
        self.assertTrue(self.staff.check_pin("1234"))
        self.assertLess(time.perf_counter() - started, 0.2)
        # A PIN stored the old way (a full password hash) still works and is re-hashed the fast way
        self.staff.pin = make_password("4321")
        self.staff.save()
        self.assertFalse(self.staff.check_pin("1111"))
        self.assertTrue(self.staff.check_pin("4321"))
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.pin.startswith("pin_pbkdf2_sha256$"))
        self.assertTrue(self.staff.check_pin("4321"))

    def make_staff(self, name, pin="1111"):
        user = crew(User.objects.create_user(name.lower(), password="x", is_staff=True, first_name=name))
        staff = Staff.objects.create(user=user)
        if pin:
            staff.set_pin(pin)
            staff.save()
        return staff

    def test_lists_the_last_three_users(self):
        for name in ("Ana", "Ben", "Cal", "Dee"):
            self.used_here(self.make_staff(name).user)
        self.assertEqual(self.listed(), ["Dee", "Cal", "Ben"])  # most recent first; Dana and Ana fell off
        self.used_here(self.user)  # Dana signs in again: first, and Ben falls off
        self.assertEqual(self.listed(), ["Dana", "Dee", "Cal"])

    def test_people_without_a_pin_are_listed_and_sign_in_with_their_password(self):
        """A cashier who signed in with their password but had no PIN was left off the list."""
        nopin = self.make_staff("Nopin", pin="")
        self.used_here(nopin.user)
        page = self.client.get(reverse("register_lock"))
        self.assertEqual(page.context["staff"][0], {"id": nopin.id, "name": "Nopin", "pin": False})
        self.assertContains(page, 'id="no-pin"')
        response = self.client.post(reverse("register_lock"), json.dumps({"staff": nopin.id, "pin": ""}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 403)

    def test_each_computer_has_its_own_list(self):
        """Without registered devices, everyone who used any register showed on every lock screen."""
        from django.test import Client
        olena = self.make_staff("Olena", pin="7777")
        other = Client()
        other.force_login(olena.user)
        other.get(reverse("pos"))  # she opens the register on another computer
        other.post(reverse("register_lock"), {"action": "lock"})
        self.assertEqual(self.listed(other), ["Olena"])
        self.assertEqual(self.listed(), ["Dana"])  # not on this one
        self.assertEqual(self.listed(Client()), [])  # nor on a computer nobody used

    def test_a_registered_device_keeps_its_list_across_browsers(self):
        from django.http import HttpResponse
        from django.test import Client
        from .devices import DEVICE_COOKIE, set_device_cookie
        device = EligibleDevice.objects.create(name="Register 2")
        RegisterSignIn.record(device, self.make_staff("Ana").user)
        browser = Client()
        browser.cookies[DEVICE_COOKIE] = set_device_cookie(HttpResponse(), device.token).cookies[DEVICE_COOKIE].value
        self.assertEqual(self.listed(browser), ["Ana"])
        self.assertEqual(self.listed(), ["Dana"])

    def test_a_pin_only_opens_the_register_for_its_groups(self):
        cook = self.make_staff("Kai", pin="2222")
        cook.user.groups.clear()
        crew(cook.user, "app.cookery")
        self.used_here(cook.user)
        response = self.client.post(reverse("register_lock"), json.dumps({"staff": cook.id, "pin": "2222"}),
                                    content_type="application/json")
        self.assertEqual((response.status_code, response.json()["message"]), (403, "Your groups don’t include the register. Ask a manager."))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_only_listed_staff_can_use_a_pin(self):
        other = self.make_staff("Eve", pin="5555")  # has a PIN, never used this register
        response = self.client.post(reverse("register_lock"), json.dumps({"staff": other.id, "pin": "5555"}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 403)

    def test_opening_the_register_or_drawer_lists_you(self):
        eve = self.make_staff("Eve", pin="5555")
        self.client.force_login(eve.user)
        self.client.get(reverse("pos"))
        self.client.post(reverse("register_lock"), {"action": "lock"})  # (the test client's logout() forgets every cookie)
        self.assertEqual(self.listed()[0], "Eve")
        self.client.force_login(self.user)
        self.client.get(reverse("cash_drawer"))
        self.client.post(reverse("register_lock"), {"action": "lock"})
        self.assertEqual(self.listed()[:2], ["Dana", "Eve"])

    def test_empty_list_points_to_the_password_sign_in(self):
        RegisterSignIn.objects.all().delete()
        page = self.client.get(reverse("register_lock"))
        self.assertEqual(page.context["staff"], [])
        self.assertContains(page, f'{reverse("login_view")}?next=%2Frestaurant%2Fregister')

    def test_wrong_pins_lock_the_person_out(self):
        for _ in range(5):
            self.unlock("0000")
        self.assertEqual(self.unlock("1234").status_code, 429)

    def test_customers_cannot_use_a_pin(self):
        self.user.is_staff = False
        self.user.save()
        self.assertEqual(self.unlock("1234").status_code, 403)


class ActiveOrdersFeedTests(MenuFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def test_anonymous_feed_is_redacted(self):
        create_order(lines=[self.dish(self.tea)], channel="web", initial_status=0, phone=6045550100, name="Iryna")
        data = self.client.get(reverse("active_orders")).json()
        self.assertEqual(data[0]["name"], "Iryna")
        self.assertNotIn("phone", data[0])
        self.assertNotIn("payment_id", data[0])
        self.assertNotIn("lines", data[0])
        self.assertEqual(data[0]["stations"], {"bar": 0})
        self.assertEqual(data[0]["dishes"], [{"name": "Tea", "quantity": 1}])

    def test_feed_reads_the_database_not_a_snapshot(self):
        """The feed used to serve a cached list of order IDs, which could miss an order that committed after the list
        was made, so the kitchen didn't see it until the page was reloaded."""
        later = timezone.now() + datetime.timedelta(hours=1)
        order = create_order(lines=[self.dish(self.tea)], channel="web", initial_status=0, start_time=later)
        self.assertEqual(self.client.get(reverse("active_orders")).json(), [])
        Order.objects.filter(pk=order.pk).update(start_time=timezone.now() - datetime.timedelta(minutes=1))  # no save()
        self.assertEqual([o["order_id"] for o in self.client.get(reverse("active_orders")).json()], [order.pk])


@override_settings(ENFORCE_DEVICE_CHECK=False)
class AccessTests(MenuFixture, TestCase):
    """Customers can register accounts, so staff pages must check is_staff, not just login."""

    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.customer = User.objects.create_user("customer", password="x")

    def test_customer_cannot_reach_staff_pages(self):
        self.client.force_login(self.customer)
        for name, kwargs in [("pos", {}), ("cash_drawer", {}), ("drawer_counts", {}), ("order_marking", {}), ("pos_output", {}), ("create_menu", {}),
                             ("component_availability", {}), ("crafting", {}), ("utils_get_image_colors", {}),
                             ("admin_home", {})]:
            response = self.client.get(reverse(name, kwargs=kwargs))
            self.assertIn(response.status_code, (302, 403), name)

    def test_customer_cannot_use_staff_apis(self):
        self.client.force_login(self.customer)
        for name in ("register_catalog",):
            self.assertEqual(self.client.get(reverse(name), HTTP_ACCEPT="application/json").status_code, 401, name)
        for name in ("register_quote", "register_card", "pos"):
            response = self.client.post(reverse(name), "{}", content_type="application/json", HTTP_ACCEPT="application/json")
            self.assertEqual(response.status_code, 401, name)


class DeviceSetupTests(TestCase):
    """The device setup page (/restaurant/check-device): adding a device while signing in on the spot."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("owner", "owner@example.com", "pw")

    def add(self, identifier, password="pw"):
        return self.client.post(reverse("device_elig"), {"op": "add", "name": "Front register",
                                                         "username": identifier, "password": password})

    def test_sign_in_with_email_adds_a_device(self):
        response = self.add("OWNER@example.com")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(EligibleDevice.objects.filter(name="Front register").exists())

    def test_sign_in_with_username_adds_a_device(self):
        self.add("owner")
        self.assertTrue(EligibleDevice.objects.filter(name="Front register").exists())

    def test_wrong_password_adds_nothing(self):
        response = self.add("owner@example.com", "nope")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(EligibleDevice.objects.exists())


class SeedDemoTests(TestCase):
    """seed_demo must keep working on a fresh database (CLAUDE.md: update it with every model change)."""

    def test_seed_demo_runs(self):
        from django.core.management import call_command
        from io import StringIO
        with self.settings(MEDIA_ROOT=__import__("tempfile").mkdtemp()):
            call_command("seed_demo", allow_production=True, history_days=6, stdout=StringIO())
        self.assertTrue(Order.objects.filter(channel="delivery").exists())
        self.assertEqual(Menu.active().title, "Lunch")
        self.assertTrue(Order.objects.filter(items__children__isnull=False).exists())  # a combo was sold
        self.assertTrue(Staff.objects.get(user__username="cashier").check_pin("1234"))
        from audio.models import Playlist
        self.assertEqual(Playlist.objects.get(name="Lunch rush").entries.count(), 3)  # a library to play
        self.assertEqual(list(Staff.objects.get(user__username="cashier").roles.values_list("name", flat=True)), ["Cashier", "Barista"])


class RealtimeTests(MenuFixture, TestCase):
    """Screens don't poll: whatever changes the register's catalog must send an "inventory" event."""

    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def published(self, change):
        from django.db import connection
        # The fixture's saves queued events in the test's outer transaction that never commit; publish() sends one
        # event per topic per transaction, so drop them to see what `change` sends on its own.
        connection.run_on_commit = []
        with mock.patch("pavilion.realtime.get_broker") as broker, self.captureOnCommitCallbacks(execute=True):
            change()
        return [call.args[0] for call in broker.return_value.publish.call_args_list]

    def test_running_out_sends_an_event(self):
        def run_out():
            self.gf_bun.inventory = 0
            self.gf_bun.save()
        self.assertEqual(self.published(run_out), ["inventory"])

    def test_menu_edits_send_an_event(self):
        for change in (lambda: Option.objects.create(group=self.medium.group, title="Rare"),
                       lambda: self.avocado_addon.delete(),
                       lambda: ComboSlotOption.objects.filter(dish=self.tea).delete()):
            self.assertIn("inventory", self.published(change))

class GiftCardSaleTests(MenuFixture, TestCase):
    """Gift cards bought on the register or online (pricing's gift_sales, orders.issue_gift_cards)."""
    def run(self, result=None):
        with mock.patch("payments.square.fill_card_details"):
            return super().run(result)

    @classmethod
    def setUpTestData(cls):
        from gift_cards.models import GiftCardDesign
        cls.build_menu()
        cls.staff = crew(User.objects.create_user("cashier", password="x", is_staff=True, first_name="Dana"))
        GiftCardDesign.objects.all().delete()  # the starter design gift_cards 0005 makes
        cls.design = GiftCardDesign.objects.create(name="Birthday", amounts=[25, 50], custom=True, min_amount=10, max_amount=200)

    def sale(self, amount="50", **fields):
        return {"design": self.design.id, "amount": amount, **fields}

    @mock.patch("admin_portal.store_info.tax_rate", new=lambda: Decimal("0.05"))
    def test_priced_without_tax_and_issued_once_paid(self):
        from gift_cards.models import GiftCard
        cart = price_cart([self.dish(self.burger)], gift_sales=[self.sale(to="Maya")])
        self.assertEqual((cart.tax, cart.gift_total, cart.total), (Decimal("0.73"), Decimal("50"), Decimal("65.23")))
        for bad, message in [(self.sale("5"), "can't be $5"), (self.sale("500"), "can't be $500"),
                             ({"design": 0, "amount": "25"}, "isn't on sale"), (self.sale(email="nope"), "email address")]:
            with self.assertRaisesMessage(OrderError, message):
                price_cart([], gift_sales=[bad])
        with self.assertRaisesMessage(OrderError, "Add the email"):
            price_cart([], channel="web", gift_sales=[self.sale()])
        self.design.on_register = False
        self.design.save()
        with self.assertRaisesMessage(OrderError, "isn't on sale"):
            price_cart([], gift_sales=[self.sale()])
        self.design.on_register = True
        self.design.save()
        order = create_order(lines=[], channel="store", initial_status=OrderStation.STATUS_APPROVED, gift_sales=[self.sale("120", to="Maya")],
                             payments=[{"method": "card", "amount": "120.00"}])
        card, number = order.new_gift_cards[0]
        self.assertEqual(GiftCard.find(number), card)
        self.assertEqual((card.original, card.source, card.recipient, card.sold_on, order.picked_up), (Decimal("120"), "pos", "Maya", order, True))
        from pos_server.refunds import RefundError, quote
        with self.assertRaisesMessage(RefundError, "already been refunded"):
            quote(order, whole=True)  # nothing to refund: the card still works

    def test_gift_cards_dont_buy_gift_cards(self):
        from gift_cards.models import GiftCard
        old = GiftCard.objects.create(available_balance=Decimal("100"))
        with self.assertRaisesMessage(OrderError, "can’t pay for new gift cards"):
            create_order(lines=[self.dish(self.coffee)], channel="store", initial_status=OrderStation.STATUS_APPROVED,
                         gift_sales=[self.sale("25")], gift_card_payments=[(old.number, "27.50")], payments=[])

    def test_the_register_sells_them(self):
        from unittest import mock
        self.client.force_login(self.staff)
        catalog = self.client.get(reverse("register_catalog")).json()
        tiles = [i for i in catalog["items"] if i["type"] == "gift"]
        self.assertEqual([(t["price"], t["section"]) for t in tiles], [(2500, "giftcards"), (5000, "giftcards"), (None, "giftcards")])
        body = {"lines": [], "giftSales": [{"design": self.design.id, "amount": 5000, "to": "Maya", "email": "maya@example.com"}]}
        quote_ = self.client.post(reverse("register_quote"), json.dumps(body), content_type="application/json").json()
        self.assertEqual((quote_["total"], quote_["giftTotal"]), (5000, 5000))
        with mock.patch("gift_cards.giftcards.send_email") as sent:
            answer = self.client.post(reverse("pos"), json.dumps({**body, "total": "50.00", "payments": [terminal_card("50.00")]}),
                                      content_type="application/json").json()
        card = answer["giftCards"][0]
        self.assertEqual((card["amount"], card["sent"], len(card["number"])), (5000, True, 19))
        self.assertEqual(sent.call_args.args[:2], ("gift_card", "maya@example.com"))


class OrderEmailTests(MenuFixture, TestCase):
    """Ready for pickup and refund emails (pos_server/order_emails.py)."""
    @classmethod
    def setUpTestData(cls):
        cls.build_menu()

    def test_ready_and_refunded(self):
        from types import SimpleNamespace
        from unittest import mock
        from pos_server import order_emails
        order = create_order(lines=[self.dish(self.coffee)], channel="web", initial_status=OrderStation.STATUS_PENDING,
                             verify_payment=lambda left: None, email="sam@example.com", name="Sam Lee")
        with mock.patch("misc_tools.email.send") as sent, self.captureOnCommitCallbacks(execute=True):
            order_emails.ready(order)
        kind, to, data = sent.call_args.args
        self.assertEqual((kind, to, data["name"], data["number"]), ("order_ready", "sam@example.com", "Sam", order.id))
        refund = SimpleNamespace(amount=Decimal("2.50"), reason="Wrong order", parts=[{"method": "card", "label": "Visa •• 4242"}])
        with mock.patch("misc_tools.email.send") as sent, self.captureOnCommitCallbacks(execute=True):
            order_emails.refunded(order, refund)
        kind, to, data = sent.call_args.args
        self.assertEqual((kind, data["amount"], data["to"], data["reason"]), ("refund_issued", "$2.50", "Visa •• 4242", "Wrong order"))
        store_order = create_order(lines=[self.dish(self.coffee)], channel="store", initial_status=OrderStation.STATUS_APPROVED,
                                   payments=[{"method": "card", "amount": "2.50"}], email="sam@example.com")
        with mock.patch("misc_tools.email.send") as sent, self.captureOnCommitCallbacks(execute=True):
            order_emails.ready(store_order)  # only online pickup orders
        sent.assert_not_called()


class HistoryTests(MenuFixture, TestCase):
    """The register's order history (pos_server/history.py): list, receipt, send, print and refund."""

    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.staff = crew(User.objects.create_user("dana", password="x", is_staff=True, first_name="Dana"))
        cls.cashier = crew(User.objects.create_user("sam", password="x", is_staff=True), "app.register")  # no refunds

    def setUp(self):
        from pos_server.orders import create_order
        self.client.force_login(self.staff)
        drawer = CashDrawerSession.objects.create(opening_amount=Decimal("100"))
        self.order = create_order(lines=[self.dish(self.coffee, qty=2), self.dish(self.burger)], channel="store",
                                  initial_status=OrderStation.STATUS_APPROVED, name="Priya S.", drawer=drawer,
                                  payments=[{"method": "cash", "amount": "19.50", "tendered": "20.00"}])
        self.url = reverse("register_history")

    def test_list_and_receipt(self):
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["d"]["order"], self.order)  # the newest is picked
        self.assertContains(page, "Priya S.")
        self.assertContains(page, "Print receipt")
        self.assertEqual(self.client.get(self.url, {"q": "nobody"}).context["o"]["rows"], [])
        self.assertEqual(len(self.client.get(self.url, {"q": f"#{self.order.id}"}).context["o"]["rows"]), 1)
        self.assertEqual(self.client.get(self.url, {"date": "yesterday"}).context["o"]["rows"], [])

    def test_refund_an_item_in_cash(self):
        from pos_server.models import Refund
        coffee = self.order.items.get(dish=self.coffee)
        sheet = self.client.get(self.url, {"sel": self.order.id, "sheet": "refund", "mode": "items", f"q_{coffee.id}": 1,
                                           "reason": "Quality issue", "to": "cash"}).context["refund"]
        self.assertEqual((sheet["amount"], sheet["ready"], sheet["only_cash"]), (Decimal("2.50"), True, True))
        response = self.client.post(self.url, {"op": "refund", "sel": self.order.id, "mode": "items", f"q_{coffee.id}": 1,
                                               "reason": "Quality issue", "to": "cash"}, follow=True)
        self.assertContains(response, "$2.50 refunded in cash.")
        refund = Refund.objects.get()
        self.assertEqual((refund.amount, refund.by, refund.to), (Decimal("2.50"), self.staff, Refund.CASH))
        self.assertEqual(response.context["d"]["status"], "partial")

    def test_refunds_need_the_permission(self):
        from pos_server.models import Refund
        self.client.force_login(self.cashier)
        page = self.client.get(self.url, {"sel": self.order.id, "sheet": "refund"})
        self.assertEqual((page.context["sheet"], page.context["can_refund"]), ("", False))
        self.assertContains(page, "Refunds need someone whose group allows them.")
        self.client.post(self.url, {"op": "refund", "sel": self.order.id, "mode": "whole", "reason": "Wrong order", "to": "cash"})
        self.assertFalse(Refund.objects.exists())

    def test_send_and_print(self):
        from pos_server.models import ReceiptLog
        with mock.patch("misc_tools.email.send", return_value=True) as send:
            response = self.client.post(self.url, {"op": "send", "sel": self.order.id, "to": "priya@example.com"}, follow=True)
        self.assertContains(response, "Receipt sent to priya@example.com.")
        self.assertEqual(send.call_args[0][:2], ("receipt", "priya@example.com"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.email, "priya@example.com")
        bad = self.client.post(self.url, {"op": "send", "sel": self.order.id, "to": "nope"}, follow=True)
        self.assertContains(bad, "Enter an email address.")
        printed = self.client.post(reverse("register_history_print", args=[self.order.id]))
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(list(ReceiptLog.objects.values_list("channel", flat=True).order_by("id")), [ReceiptLog.EMAIL, ReceiptLog.PRINT])

    def test_print_stays_on_the_page(self):
        """Printing a receipt loads it in the page's hidden frame (no new tab), and the receipt can be framed."""
        page = self.client.get(self.url, {"sel": self.order.id}).content.decode()
        self.assertIn('target="receipt-print"', page)
        self.assertIn('<iframe name="receipt-print"', page)
        self.assertNotIn('target="_blank"', page)
        printed = self.client.post(reverse("register_history_print", args=[self.order.id]))
        self.assertNotEqual(printed.headers.get("X-Frame-Options"), "DENY")
        self.assertContains(printed, "@page { margin: 0; }")

    def test_live_regions_follow_the_day_and_the_sheet(self):
        """Issue #62: the day buttons and the search form's hidden day are live regions (live-page.js only swaps
        regions, so they used to stay on the first day), and the refund sheet is marked data-appear so swapping it
        while it's open doesn't replay its entrance."""
        import re
        page = self.client.get(self.url, {"date": "yesterday", "sel": self.order.id, "sheet": "refund"}).content.decode()
        dates = re.search(r'<div class="hist-seg"[^>]*id="hist-dates"[^>]*>(.*?)</div>', page, re.S)
        self.assertIsNotNone(dates)
        self.assertIn("data-region", dates.group(0).split(">", 1)[0])
        self.assertRegex(dates.group(1), r'date=yesterday"[^>]*aria-pressed="true"')
        search = re.search(r'<form[^>]*id="hist-search"[^>]*>.*?</form>', page, re.S).group(0)
        self.assertIn("data-region", search.split(">", 1)[0])
        self.assertIn('name="date" value="yesterday"', search)
        self.assertIn('class="hist-overlay" data-appear="refund"', page)

    def test_nothing_to_refund_on_a_gift_card_sale(self):
        from gift_cards.models import GiftCardDesign
        from pos_server.orders import create_order
        design = GiftCardDesign.objects.first() or GiftCardDesign.objects.create(name="Classic", amounts=[25])
        sale = create_order(lines=[], channel="store", initial_status=OrderStation.STATUS_APPROVED, drawer=CashDrawerSession.objects.get(),
                            gift_sales=[{"design": design.id, "amount": "25"}], payments=[{"method": "cash", "amount": "25.00"}])
        d = self.client.get(self.url, {"sel": sale.id}).context["d"]
        self.assertEqual((d["can_refund"], d["refund_label"]), (False, "Nothing to refund"))

    def test_the_rail_links_here(self):
        page = self.client.get(reverse("pos"))
        self.assertContains(page, reverse("register_history"))
        self.assertContains(page, 'id="screen-pill-name"')  # the header's screen pairing pill


class OrdersAttentionTests(MenuFixture, TestCase):
    """views.orders_attention: what the rail's Orders dot asks about the stations a device watches."""

    @classmethod
    def setUpTestData(cls):
        cls.build_menu()
        cls.staff = crew(User.objects.create_user("dana", password="x", is_staff=True))

    def test_newest_and_waiting_for_the_watched_stations(self):
        from pos_server.orders import create_order
        url = reverse("orders_attention")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url, {"stations": self.kitchen.code}).json(), {"newest": 0, "waiting": 0})
        drawer = CashDrawerSession.objects.create(opening_amount=Decimal("100"))
        bar = create_order(lines=[self.dish(self.coffee)], channel="store", initial_status=OrderStation.STATUS_APPROVED, drawer=drawer,
                           payments=[{"method": "cash", "amount": "2.50"}])
        online = create_order(lines=[self.dish(self.burger)], channel="web", initial_status=OrderStation.STATUS_PENDING,
                              payments=[{"method": "cash", "amount": "14.50"}], drawer=drawer)
        self.assertEqual(self.client.get(url, {"stations": self.kitchen.code}).json(), {"newest": online.id, "waiting": 1})
        self.assertEqual(self.client.get(url, {"stations": self.bar.code}).json(), {"newest": bar.id, "waiting": 0})
        self.client.logout()
        self.assertIn(self.client.get(url, {"stations": self.kitchen.code}).status_code, (401, 403))

    def test_the_rail_points_the_orders_button_at_it(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse("pos")), 'data-attention="%s"' % reverse("orders_attention"))


class EstimateTests(TestCase):
    """pos_server/estimates.py: medians of recent orders and deliveries, tickets left open on the KDS left out."""
    def test_a_forgotten_ticket_doesn_t_move_the_estimates(self):
        from deliveries.models import Delivery
        from online_store import storefront
        from . import estimates
        self.assertEqual((storefront.pickup_minutes(), storefront.delivery_minutes()), (20, 40))  # no history yet
        for minutes in (9, 10, 11, 14, 2224):  # 2224: an order nobody closed for 37 hours
            Order.objects.create(total=Decimal("5"), prep_time=datetime.timedelta(minutes=minutes))
        now = timezone.now()
        for minutes in (12, 16, 300):
            Delivery.objects.create(destination="355 Railway St", phone=6045550110, picked_up_at=now,
                                    arrived_at=now + datetime.timedelta(minutes=minutes))
        estimates.forget()
        self.assertEqual((estimates.prep_minutes(), estimates.drive_minutes()), (10.5, 14))
        self.assertEqual((storefront.pickup_minutes(), storefront.drive_minutes(), storefront.delivery_minutes()), (10, 15, 25))


class MakemessagesTests(SimpleTestCase):
    def test_it_skips_virtualenvs_and_vendored_scripts(self):
        from django.core.management.commands import makemessages as django_makemessages
        from pos_server.management.commands.makemessages import Command

        seen = {}

        def fake_handle(command, *args, **options):
            seen.update(options, xgettext=command.xgettext_options)

        with mock.patch.object(django_makemessages.Command, "handle", fake_handle):
            Command().handle(domain="djangojs", ignore_patterns=["media"])
        self.assertEqual(seen["ignore_patterns"], ["media", "venv", "node_modules", "static/vendor"])
        self.assertIn("--keyword=t", seen["xgettext"])
