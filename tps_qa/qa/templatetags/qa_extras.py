import re

from django import template
from django.utils.safestring import mark_safe

from ..services import svg

register = template.Library()


@register.filter
def pct(v, nd=2):
    if v is None or v == "":
        return "—"
    v = float(v)
    if abs(v) >= 1e8:
        return "∞ %"
    return f"{v:+.{nd}f} %" if v else f"0 %"


@register.filter
def apct(v, nd=2):
    """Unsigned percent."""
    if v is None or v == "":
        return "—"
    v = float(v)
    if abs(v) >= 1e8:
        return "∞ %"
    return f"{v:.{nd}f} %"


@register.filter
def cgy(v, nd=2):
    if v is None or v == "":
        return "—"
    v = float(v)
    return f"{v:+.{nd}f} cGy" if v else "0 cGy"


@register.filter
def acgy(v, nd=2):
    if v is None or v == "":
        return "—"
    return f"{float(v):.{nd}f} cGy"


@register.filter
def num(v, nd=2):
    if v is None or v == "":
        return "—"
    try:
        return f"{float(v):.{nd}f}".rstrip("0").rstrip(".") if nd else f"{float(v):.0f}"
    except (TypeError, ValueError):
        return v


@register.filter
def refword(v):
    """Show the older calculation as 'reference' in text that was saved with the word 'old'."""
    if not isinstance(v, str):
        return v
    v = re.sub(r"\bOld\b", "Reference", v)
    return re.sub(r"\bold\b", "reference", v)


@register.filter
def get(d, key):
    try:
        return d.get(key)
    except AttributeError:
        return None


@register.simple_tag
def svg_histogram(hist, tol, unit="%"):
    return mark_safe(svg.histogram(hist or {}, tol, unit))


@register.simple_tag
def svg_scatter(points, tol, mode_label, which=1, unit="%"):
    return mark_safe(svg.scatter(points or [], tol, mode_label, which, unit))


@register.simple_tag
def svg_plane(plane, tol, marker, key="pct", unit="%"):
    return mark_safe(svg.plane_map(plane, tol, marker, key, unit))


@register.simple_tag
def svg_fixed_histogram(hist):
    return mark_safe(svg.fixed_histogram(hist or {}))


@register.simple_tag
def svg_profile(prof, axis, tol):
    return mark_safe(svg.profile(prof or {}, axis, tol))


@register.filter
def worst_at(dr):
    """'x, y, z' (mm) of the point with the largest difference, only when the result has points outside tolerance."""
    if not isinstance(dr, dict) or not dr.get("points_outside"):
        return ""
    if dr.get("worst_x") is not None:
        c = (dr["worst_x"], dr["worst_y"], dr["worst_z"])
    elif dr.get("planes_through"):
        pt = dr["planes_through"]
        c = (pt.get("x"), pt.get("y"), pt.get("z"))
    else:
        return ""
    return ", ".join(f"{float(v):g}" for v in c)
