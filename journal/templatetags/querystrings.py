# journal/templatetags/querystring.py
from django import template

register = template.Library()

@register.simple_tag
def url_replace(request, **kwargs):
    """Return current GET params with given keys replaced (or added), ensuring
    old `page` is removed to avoid duplicates."""
    params = request.GET.copy()
    # Always drop any existing page param to prevent ?page=2&page=3
    params.pop('page', None)
    for k, v in kwargs.items():
        params[k] = v
    return params.urlencode()