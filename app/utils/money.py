"""Money helpers.

The single source of truth for currency conversion. Internally everything is
integer **paise**; these helpers convert to rupees only at display boundaries.
Never store or compute currency as a float.
"""

import re
from decimal import Decimal

# Rupees at the form boundary only: up to 7 digits and 2 decimal places.
_RUPEES = re.compile(r"^\d{1,7}(\.\d{1,2})?$")


def paise_to_rupees(paise: int | None) -> Decimal:
    """Convert integer paise to a rupee Decimal (e.g. 7900 -> Decimal('79.00'))."""
    if paise is None:
        return Decimal(0)
    return Decimal(paise) / Decimal(100)


def format_inr(paise: int | None) -> str:
    """Format integer paise as an Indian-rupee string, e.g. 7900 -> '₹79.00'.

    Returns '—' for None so an unpriced item (Crispy Burger) renders cleanly.
    """
    if paise is None:
        return "—"
    rupees = paise_to_rupees(paise)
    sign = "-" if rupees < 0 else ""
    rupees = abs(rupees)
    integer = int(rupees)
    frac = f"{int((rupees - integer) * 100):02d}"

    # Indian digit grouping: a final group of 3, then groups of 2 to its left,
    # taken from the right.
    str_int = str(integer)
    if len(str_int) <= 3:
        grouped = str_int
    else:
        head, tail = str_int[:-3], str_int[-3:]
        groups, rem = [], head
        while rem:
            groups.insert(0, rem[-2:])
            rem = rem[:-2]
        grouped = ",".join(groups + [tail])

    return f"{sign}₹{grouped}.{frac}"


def rupees_to_paise(value) -> int:
    """Convert a rupee string from a form into integer paise.

    Floats are rejected so currency never enters the app as binary floating
    point. Integer inputs are rejected too: callers that already hold paise
    must not pass them through this helper.
    """
    if isinstance(value, float):
        raise ValueError("Enter rupees as text such as 79.00, not a float.")
    if isinstance(value, bool) or isinstance(value, int):
        raise ValueError("Enter rupees as text such as 79.00.")
    text = str(value).strip().replace("₹", "").replace(",", "").replace(" ", "")
    if not _RUPEES.fullmatch(text):
        raise ValueError("Enter rupees with at most 2 decimal places.")
    return int((Decimal(text) * 100).to_integral_value())


def format_inr_plain(paise: int | None) -> str:
    """Like :func:`format_inr` but without the grouping, for receipts/CSV."""
    if paise is None:
        return "0.00"
    rupees = paise_to_rupees(paise)
    return f"{rupees:.2f}"
