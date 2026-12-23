"""Template filters: Turkish number format and texts for codes ({% load dashboard_format %}).

NEDEN plain strings: the output is escaped by the template like every other value.
"""

from datetime import date
from decimal import Decimal

from django import template

from dashboard.labels import LABELS

register = template.Library()
MISSING = "–"


@register.filter
def label(code):
    """SUCCEEDED -> Tamamlandı; an unknown code is shown as it is."""
    return LABELS.get(code, code)


@register.filter
def number(value):
    """1234567.50 -> 1.234.567,50 (at least two decimals, but no row of zeros at the end)."""
    if value in (None, ""):  # "" = a metric this kind of field does not have
        return MISSING
    whole, dot, decimals = f"{Decimal(value):,f}".partition(".")
    whole = whole.replace(",", ".")
    return f"{whole},{decimals.rstrip('0').ljust(2, '0')}" if dot else whole


@register.filter
def percent(rate):
    """0.455 -> %45,50 (rates are stored as fractions)."""
    return MISSING if rate is None else f"%{number(Decimal(rate) * 100)}"


@register.filter
def profile_value(value, kind):
    """The min or max of a field: a number, or an ISO date written the Turkish way."""
    if value is not None and kind == "date":
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    return number(value)


@register.filter
def duration(job):
    """How long the job ran, e.g. 0,84 sn."""
    if not job["started_at"] or not job["finished_at"]:
        return MISSING
    seconds = (job["finished_at"] - job["started_at"]).total_seconds()
    return f"{seconds:.2f} sn".replace(".", ",")
