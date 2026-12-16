import re

from django import template
from django.utils.html import format_html

register = template.Library()


@register.filter
def get_item(mapping, key):
    return mapping.get(key, key)


BUILT_IN = (("classification", "Type"), ("grade", "Grade"), ("nominal_mm", "Nominal"), ("outer_mm", "Outer"), ("width_mm", "Width"), ("pack", "Pack"))


@register.filter
def results_table(results):
    """The products of one answer side by side: what they all share is said once, the columns show only what differs.

    Session 27: five tall cards repeated the same six facts. Returns {"common": [(label, value)], "columns": [label],
    "rows": [{"r", "cells"}]}; every value comes from the stored result, nothing is looked up or computed here."""
    facts, labels = [], {}
    for r in results:
        if r.get("facts"):
            facts.append({k: v for k, v in r["facts"].items() if v})
            labels.update(r.get("labels") or {})
        else:
            known = {**{k: r.get(k) for k in ("classification", "grade")}, **(r.get("dimensions") or {})}
            facts.append({k: known[k] for k, _l in BUILT_IN if known.get(k)})
            labels.update(dict(BUILT_IN))
    keys = list(dict.fromkeys(k for k, _l in BUILT_IN if any(k in f for f in facts)) if not any(r.get("facts") for r in results)
                else dict.fromkeys(k for f in facts for k in f))
    family = results[0].get("family") if results else ""
    if any(r.get("facts") for r in results):
        from desk import families
        order = [f["key"] for f in (families.spec(family) or {"fields": []})["fields"]]      # the family's own field order
        keys.sort(key=lambda k: order.index(k) if k in order else len(order))
    name = lambda k: re.sub(r"\s*\(.*?\)", "", str(labels.get(k, k)))
    shown = lambda k, v: f"{v} mm" if k.endswith("_mm") else v
    same = [k for k in keys if len({str(f.get(k, "")).casefold() for f in facts}) == 1]
    differ = [k for k in keys if k not in same]
    said = lambda k, v: f"{name(k)} {shown(k, v)}" if re.fullmatch(r"[\d.]+", str(v)) else v      # "Pitch 1.75 mm", but plain "Zinc plated"
    return {"common": [(name(k), said(k, facts[0][k])) for k in same], "columns": [name(k) + (" (mm)" if k.endswith("_mm") else "") for k in differ],
            "rows": [{"r": r, "cells": [(f.get(k, ""), k.endswith("_mm") or k == "pack") for k in differ]} for r, f in zip(results, facts)]}


EVENTS = {"created": "Draft created", "saved": "Draft saved", "imported": "Imported", "submitted": "Sent for review", "approved": "Approved",
          "returned": "Returned for correction", "exported": "Workbook made", "downloaded": "Workbook downloaded", "reconciled": "Export checked",
          "issue_recorded": "Data issue recorded", "issue_updated": "Data issue updated", "issue_resolved": "Data issue resolved",
          "retirement_requested": "Withdrawal requested", "retired": "Withdrawn", "reinstated": "Reinstated",
          "reinstatement_requested": "Reinstatement requested", "retirement_declined": "Withdrawal declined",
          "retirement_cancelled": "Withdrawal request cancelled", "relation_proposed": "Related product suggested",
          "relation_confirmed": "Related product confirmed", "relation_ended": "Product link ended", "duplicate_decided": "Duplicate check decided"}


@register.filter
def event_label(kind):
    """What happened, in words an employee uses."""
    return EVENTS.get(kind) or str(kind).replace("_", " ").capitalize()


ICONS = {"overview": "M3 10.5 12 3l9 7.5M5 9v11h5v-6h4v6h5V9", "assistant": "M4 5h16v11H9l-5 4zM8 9h8M8 12h5", "catalogue": "M4 5h16M4 10h16M4 15h16M4 20h10",
         "new": "M12 5v14M5 12h14", "queue": "M5 12l4 4 10-10M5 20h14", "transfers": "M4 4h16v16H4zM4 10h16M10 4v16",
         "knowledge": "M5 4h9a4 4 0 0 1 4 4v12H8a3 3 0 0 1-3-3zM5 17a3 3 0 0 1 3-3h10", "activity": "M3 12h4l3-7 4 14 3-7h4",
         "onboarding": "M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4", "team": "M9 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7M3 20c0-3.5 2.500-6 6-6s6 2.500 6 6M16 5a3 3 0 0 1 0 6M18 14c2 .8 3 3 3 6"}


@register.simple_tag
def icon(name):
    """A small line drawing beside a navigation entry; decoration only, the text names it."""
    return format_html('<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="{}"/></svg>', ICONS[name])


@register.filter
def one_source(groups):
    """The evidence note when every recorded value has the same one, so it is said once instead of on every line."""
    notes = {f.get("source") or "" for g in groups for f in g["fields"] if f.get("value")}
    return notes.pop() if len(notes) == 1 else ""


@register.filter
def thousands(value):
    return f"{value:,}" if isinstance(value, int) else value


@register.filter
def names_product(text):
    """True when a reply quotes a product code or a size, so it is never labelled as using no product data."""
    return bool(re.search(r"(?<![\w-])(?=[\w/-]*\d)[A-Z0-9][A-Z0-9/]*-[\w/-]+|(?<![\w.])\d{8}(?!\d)|\d\s?mm\b", str(text)))


# Session 32 (D-204): every page shows the same revision number as the product page, counted from the first
# submission. Stored numbers stay the internal identifiers in links and records.
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _item_id(context, ref):
    ref = str(ref or "")
    if UUID.match(ref):
        return ref
    workspace = context.get("workspace")
    if not ref or workspace in (None, ""):
        return None
    from ..models import Item
    found = Item.objects.filter(workspace_id=workspace, material_id=ref).values_list("pk", flat=True).first()
    return str(found) if found else None


@register.simple_tag(takes_context=True)
def revno(context, ref, number):
    """The user-facing number of an approved or submitted revision; `ref` is the product's id or code."""
    from .. import services
    item = _item_id(context, ref)
    return services.revision_no(item, number) if item and str(number).isdigit() else number


@register.simple_tag(takes_context=True)
def revlabel(context, ref, number):
    """"Revision 2", or "Draft save 3" / "Created" before the first submission."""
    from .. import services
    item = _item_id(context, ref)
    if not item or not str(number).isdigit():
        return f"Revision {number}"
    firsts = {str(k): v for k, v in services.revision_labels([item]).items()}
    return services.shown_revision(int(number), firsts.get(item))
