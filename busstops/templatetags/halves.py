from django import template
from django.utils.html import format_html

register = template.Library()


@register.filter
def halves(text):
    spaces = [i for i, c in enumerate(text) if c == " "]
    if not spaces:
        return text
    i = min(spaces, key=lambda i: abs(i - len(text) / 2))
    return format_html("<span>{}</span> <span>{}</span>", text[:i], text[i + 1 :])
