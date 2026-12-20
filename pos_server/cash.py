"""
Counting cash by coin and note, and the physical cash drawers (CashBox).

A count is {"<cents>": quantity}, e.g. {"2000": 4, "25": 12}: four $20 notes and twelve quarters. It is kept on the
drawer session it opened or closed (CashDrawerSession.opening_count / closing_count) and on a deposit whose envelope
was counted (CashDeposit.count); {} means the total was typed instead. Canadian money only for now: to add a currency,
make DENOMINATIONS depend on the store.
"""
from decimal import Decimal

from django.utils.translation import gettext as _, pgettext

NOTE, COIN = "note", "coin"
# (cents, kind), biggest first within each kind
DENOMINATIONS = [(10000, NOTE), (5000, NOTE), (2000, NOTE), (1000, NOTE), (500, NOTE),
                 (200, COIN), (100, COIN), (25, COIN), (10, COIN), (5, COIN)]
KINDS = dict(DENOMINATIONS)
MAX_QUANTITY = 9999


def label(cents) -> str:
    return f"${cents // 100}" if cents >= 100 else f"{cents}¢"


def money_text(amount) -> str:
    return f"${amount:,.2f}"


def clean_count(raw) -> dict:
    """A count from a browser, tidied: known denominations with a whole quantity above zero. Raises ValueError."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("count")
    out = {}
    for cents, _kind in DENOMINATIONS:
        value = raw.get(str(cents), raw.get(cents))
        if value in (None, ""):
            continue
        quantity = int(value)
        if isinstance(value, bool) or quantity < 0 or quantity > MAX_QUANTITY or str(value).strip() != str(quantity):
            raise ValueError("count")
        if quantity:
            out[str(cents)] = quantity
    return out


def count_from_post(post, prefix="n") -> dict:
    """A count from a form's inputs named n<cents>."""
    return clean_count({str(cents): post.get(f"{prefix}{cents}", "").strip() for cents, _kind in DENOMINATIONS})


def count_total(count) -> Decimal:
    return Decimal(sum(int(cents) * quantity for cents, quantity in (count or {}).items())) / 100


def count_split(count) -> tuple:
    """(notes, coins) of a count, as Decimals."""
    count = count or {}
    cents = lambda kind: sum(c * count.get(str(c), 0) for c, k in DENOMINATIONS if k == kind)  # noqa: E731
    return Decimal(cents(NOTE)) / 100, Decimal(cents(COIN)) / 100


def count_rows(count) -> list:
    """What was counted, for a report: [{"label": "$20", "quantity": 4, "amount": "$80.00"}], biggest first."""
    count = count or {}
    return [{"label": label(cents), "quantity": count[str(cents)],
             "amount": money_text(Decimal(cents * count[str(cents)]) / 100)}
            for cents, _kind in DENOMINATIONS if count.get(str(cents))]


def count_fields(count=None) -> list:
    """The inputs of a count form: [{"title": "Notes", "rows": [{"cents", "label", "quantity"}]}], notes then coins,
    smallest first (the way a till is laid out)."""
    count = count or {}
    groups = []
    for kind, title in ((COIN, _("Coins")), (NOTE, pgettext("money", "Notes"))):
        rows = [{"cents": cents, "label": label(cents), "quantity": count.get(str(cents), "")}
                for cents, k in reversed(DENOMINATIONS) if k == kind]
        groups.append({"kind": kind, "title": title, "rows": rows})
    return groups
