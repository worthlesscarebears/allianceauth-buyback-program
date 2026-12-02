from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def price(value):
    if value is None or value is False or value == "":
        return "-"
    return f"{value} ISK"


@register.filter
def tax(value):
    if value is None or value is False or value == "":
        return "-"
    return f"{value} %"


@register.filter
def comparison(value):
    if value is None or value is False or value == "":
        return "-"
    try:
        numeric_value = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return "-"
    if numeric_value > 0:
        return f"+ {value} %"
    return f"{value} %"


@register.filter
def custom_number_format(value, decimal_places=2):
    if value is None or value is False or value == "":
        return ""
    try:
        numeric_value = Decimal(str(value))
        places = int(decimal_places)
        return f"{numeric_value:,.{places}f}".replace(",", " ")
    except (InvalidOperation, ValueError, TypeError):
        return ""
