"""V131: +50 / −20 / ±0 for score changes."""
from django import template

register = template.Library()


@register.filter
def signed(value):
    if value is None or value == "":
        return ""
    value = int(value)
    return f"+{value}" if value > 0 else ("±0" if value == 0 else f"−{abs(value)}")


@register.filter
def trend(value):
    """CSS class for a change: up / down / flat."""
    if value is None or value == "":
        return ""
    return "up" if int(value) > 0 else ("down" if int(value) < 0 else "flat")
