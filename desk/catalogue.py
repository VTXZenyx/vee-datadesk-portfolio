"""Authorized catalogue retrieval shared by browser search, comparison and assistant tools.

Every function resolves the caller's role first and builds queries only over the revision that
role may see: the head revision for workspace editors and reviewers, the latest approval under
the current policy for publishers. Text matching, facets, counts, ranking explanations and
comparisons only ever read fields in that role's projection, so restricted values (cost, notes,
and for publishers all technical/internal fields) cannot leak through matches or derived signals.

Exact identity is kept separate from similarity. Similarity is a retrieval aid only: it never
asserts engineering equivalence and never merges, substitutes or infers facts.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Case, DecimalField, F, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Abs, Cast

from . import families, services
from .contract import REUSE_FIELDS, validate_cell
from .models import Approval, Item, Revision

PAGE_SIZE = 25
MAX_QUERY = 96
STATUSES = ("historical", "draft", "review", "returned", "approved")
SORTS = ("relevance", "identifier", "nominal", "nominal_desc", "recent")
# Free-text search reads only these facts. Editors may also match references they can already see.
PUBLIC_TEXT = ("classification", "grade")
EDITOR_TEXT = ("drawing", "supplier")
TECHNICAL = {"rod": ("classification", "grade", "nominal_mm", "outer_mm", "width_mm", "drawing_rev"),
             "gasket": ("classification", "grade", "nominal_mm", "supplier", "pack")}
WEIGHTS = {"classification": 2, "grade": 3, "nominal_mm": 4, "outer_mm": 3, "width_mm": 2,
           "drawing_rev": 1, "supplier": 2, "pack": 1}


@dataclass
class CatalogueQuery:
    q: str = ""
    family: str = ""
    classification: str = ""
    grade: str = ""
    status: str = ""
    nominal_min: str = ""
    nominal_max: str = ""
    sort: str = ""
    page: int = 1
    lifecycle: str = ""      # Session 23: "" active only, "retired" withdrawn only, "all"
    values: dict = field(default_factory=dict)      # Session 27: {field key: allowed value} for the chosen family
    ranges: dict = field(default_factory=dict)      # Session 27: {field key: (from, to)} for the chosen family


BUILT_IN_COLUMNS = {
    "rod": (("classification", "Type", "choice", ""), ("grade", "Grade", "choice", ""), ("nominal_mm", "Nominal", "decimal", "mm"),
            ("outer_mm", "Outer", "decimal", "mm"), ("width_mm", "Width", "decimal", "mm")),
    "gasket": (("classification", "Type", "choice", ""), ("grade", "Grade", "choice", ""), ("nominal_mm", "Nominal", "decimal", "mm"),
               ("pack", "Pack", "integer", "")),
}


def columns(role, family):
    """[(key, label, type, unit)] shown and filtered for one family: the fields this person may see, never a restricted or
    supplier field. Owner-configured families use their own fields (Session 27: they were listed as gaskets without details)."""
    permitted = set(services._fields(role, family))
    if family in BUILT_IN_COLUMNS:
        return [c for c in BUILT_IN_COLUMNS[family] if c[0] in permitted]
    found = families.spec(family) or {"fields": []}
    return [(f["key"], re.sub(r"\s*\(.*?\)", "", f["label"]), f["type"], families.field_unit(f)) for f in found["fields"]
            if f["access"] == "public" and f["key"] in permitted]


def table_columns(role, family):
    """The columns of one family's list: sizes and choices, without free-text names that would push them off the page."""
    return [c for c in columns(role, family) if c[2] != "text"]


def details(role, family, facts):
    """One line that says what the product is: "55 × 65 × 6.3 mm" or "M12 · 70 mm · Steel · 8.8 · Zinc plated"."""
    if family in BUILT_IN_COLUMNS:
        shown = [k for k, _l, kind, _u in columns(role, family) if kind != "choice"]
        sizes = [facts[k] for k in shown if k != "pack" and _state(facts.get(k, "")) == "known"]
        pack = facts.get("pack", "") if "pack" in shown else ""
        return " · ".join(x for x in ((" × ".join(sizes) + " mm") if sizes else "", f"pack of {pack}" if _state(pack) == "known" else "") if x)
    # Session 28: a configured size says which size it is ("bore 17 mm · outside 40 mm"); bare "17 mm · 40 mm · 12 mm" did not.
    return " · ".join(_sized(k, label, kind, unit, facts[k]) for k, label, kind, unit in columns(role, family)
                      if _state(facts.get(k) or "") == "known" and kind != "text")


def _sized(key, label, kind, unit, value):
    if kind == "integer" or key == "pitch_mm":
        return f"{value}{' ' + unit if unit else ''} {label.lower()}"
    if kind != "decimal":
        return str(value)
    name = re.sub(r"\s*\([^)]*\)", "", label).lower().replace(" diameter", "").replace("overall ", "").strip()
    return f"{name} {value}{' ' + unit if unit else ''}"


def _decimal(value, label):
    if value == "":
        return None
    try:
        validate_cell("nominal_mm", value)
        if value in ("?", "N/A"):
            raise ValueError
        return Decimal(value)
    except (ValueError, InvalidOperation):
        raise ValidationError(f"Enter the {label} as a positive decimal in millimetres.") from None


def latest_approved():
    """Each item's newest approved revision. The approval is looked up per revision, not joined: joined, the database
    could restart from every approval for each product, and did whenever its table statistics were stale (D-176)."""
    approved = Approval.objects.filter(
        revision_id=OuterRef("pk"), schema_version=services.SCHEMA, profile_version=services.PROFILE).values("schema_version")[:1]
    newest = (Revision.objects.filter(item_id=OuterRef("item_id"), schema_version=services.SCHEMA)
              .annotate(approved=Subquery(approved)).filter(approved=services.SCHEMA).order_by("-number").values("number")[:1])
    return services.eligible_revisions().filter(number=Subquery(newest))


def visible_revisions(user, workspace):
    """(role, queryset) of the one revision per item the caller may read."""
    role = services.role_for(user, workspace)
    if services.public_view(role):
        base = latest_approved().filter(item__workspace_id=workspace)
    else:
        base = Revision.objects.filter(item__workspace_id=workspace, number=F("item__number"))
    return role, base.select_related("item")


def released_revisions(workspace):
    """Latest approval per item: the only revisions eligible for reuse or comparison as a reference."""
    # Session 23 (D-122): a withdrawn (retired) product is never an eligible reference, comparison candidate or
    # learning example; it stays retrievable as history on its own page and in the catalogue's withdrawn filter.
    return latest_approved().filter(item__workspace_id=workspace, item__lifecycle="active").select_related("item")


def text_fields(role):
    return PUBLIC_TEXT if services.public_view(role) else PUBLIC_TEXT + EDITOR_TEXT


def search(user, workspace, query: CatalogueQuery):
    role, base = visible_revisions(user, workspace)
    q = query.q.strip()
    if len(q) > MAX_QUERY:
        raise ValidationError("Search text is limited to 96 characters.")
    known = dict(families.workspace_families(workspace))
    if query.family and query.family not in known and query.family not in services.FAMILIES:
        raise ValidationError("Select a supported family.")
    shown = table_columns(role, query.family) if query.family else []
    kinds = {key: (label, kind) for key, label, kind, _unit in shown}
    if any(k not in kinds for k in (*query.values, *query.ranges)):
        raise ValidationError("The search contains an unsupported filter. Clear the filters and try again.")
    if query.status and (services.public_view(role) or query.status not in STATUSES):
        raise ValidationError("Select a supported status.")
    if query.sort and query.sort not in SORTS:
        raise ValidationError("Select a supported sort order.")
    for value in (query.classification, query.grade):
        if len(value) > 96:
            raise ValidationError("Filter values are limited to 96 characters.")
    low = _decimal(query.nominal_min, "minimum nominal diameter")
    high = _decimal(query.nominal_max, "maximum nominal diameter")
    if low is not None and high is not None and low > high:
        raise ValidationError("The minimum nominal diameter is larger than the maximum.")

    rows = base
    if query.lifecycle not in ("", "retired", "all"):
        raise ValidationError("Select a supported lifecycle filter.")
    if services.public_view(role):
        rows = rows.filter(item__lifecycle="active")      # customer-facing accounts never see withdrawn products
    elif query.lifecycle == "retired":
        rows = rows.filter(item__lifecycle="retired")
    elif query.lifecycle == "":
        # Withdrawn products stay findable by their exact code (history), otherwise only on request.
        rows = rows.filter(Q(item__lifecycle="active") | Q(item__material_id=q))
    if query.family:
        rows = rows.filter(item__family=query.family)
    if query.status:
        rows = rows.filter(item__status=query.status)
    if query.classification:
        rows = rows.filter(facts__classification=query.classification)
    if query.grade:
        rows = rows.filter(facts__grade=query.grade)
    for key, value in query.values.items():
        if len(value) > 96:
            raise ValidationError("Filter values are limited to 96 characters.")
        rows = rows.filter(**{f"facts__{key}": value})
    for key, (start, end) in query.ranges.items():
        start, end = _decimal(start, f"smallest {kinds[key][0].lower()}"), _decimal(end, f"largest {kinds[key][0].lower()}")
        if start is not None and end is not None and start > end:
            raise ValidationError(f"The smallest {kinds[key][0].lower()} is larger than the largest.")
        # Only recorded numbers are compared; a blank, "?" or "N/A" never matches a size filter.
        text = KeyTextTransform(key, "facts")
        rows = rows.annotate(**{f"n_{key}": Case(When(**{f"facts__{key}__regex": r"^[0-9]+(\.[0-9]+)?$"}, then=Cast(text, DecimalField(
            max_digits=14, decimal_places=4))), default=None, output_field=DecimalField(max_digits=14, decimal_places=4))})
        rows = rows.filter(**({f"n_{key}__gte": start} if start is not None else {}), **({f"n_{key}__lte": end} if end is not None else {}))
    if low is not None:
        rows = rows.filter(nominal_mm__gte=low)
    if high is not None:
        rows = rows.filter(nominal_mm__lte=high)
    fields = text_fields(role)
    own = {key: label for family in known if family not in services.FAMILIES for key, label, kind, _unit in columns(role, family)
           if kind in ("choice", "text")}
    tokens = q.split()[:6]
    for token in tokens:
        match = Q(item__material_id__icontains=token)
        for name in fields:
            match |= Q(**{f"facts__{name}__icontains": token})
        for name in own:
            match |= Q(**{f"facts__{name}__icontains": token})          # "M12 zinc" in a fasteners business
        word = token.casefold().rstrip("s")
        named = [k for k, label in known.items() if len(word) >= 3 and word in [w.rstrip("s") for w in label.casefold().split()]]
        if named:
            match |= Q(item__family__in=named)                          # "bolts", "housing"
        rows = rows.filter(match)
    rank = Value(0, output_field=IntegerField())
    if q:
        rank = Case(
            When(item__material_id=q, then=Value(100)),
            When(item__material_id__istartswith=q, then=Value(60)),
            When(item__material_id__icontains=q, then=Value(40)),
            When(Q(facts__grade__iexact=q) | Q(facts__classification__iexact=q), then=Value(30)),
            default=Value(10), output_field=IntegerField(),
        )
    rows = rows.annotate(rank=rank)
    sort = query.sort or ("relevance" if q else "identifier")
    order = {
        "relevance": ("-rank", "item__material_id"),
        "identifier": ("item__material_id",),
        "nominal": (F("nominal_mm").asc(nulls_last=True), "item__material_id"),
        "nominal_desc": (F("nominal_mm").desc(nulls_last=True), "item__material_id"),
        "recent": ("-created", "item__material_id"),
    }[sort]
    paginator = Paginator(rows.order_by(*order), PAGE_SIZE)
    page = paginator.get_page(query.page)
    results = [_row(role, rev, tokens, fields, q, own) for rev in page.object_list]
    for row, rev in zip(results, page.object_list):
        row["family_label"] = known.get(rev.item.family) or services.FAMILIES.get(rev.item.family, rev.item.family)
        row["details"] = details(role, rev.item.family, rev.facts)
        row["cells"] = [(rev.facts.get(key) or "", kind in ("decimal", "integer")) for key, _l, kind, _u in shown]
    filters = []
    for key, label, kind, unit in shown:
        if query.family in services.FAMILIES and key in ("classification", "grade", "nominal_mm"):
            continue                    # these have their own filter boxes
        if kind == "choice":
            found = base.filter(item__family=query.family).order_by().values_list(f"facts__{key}", flat=True).distinct()[:201]
            filters.append({"key": key, "label": label, "options": sorted((v for v in found if _state(v or "") == "known"), key=_natural),
                            "value": query.values.get(key, "")})
        elif kind in ("decimal", "integer"):
            start, end = query.ranges.get(key, ("", ""))
            filters.append({"key": key, "label": f"{label} ({unit})" if unit else label, "low": start, "high": end})
    return {
        "role": role, "page": page, "results": results, "count": paginator.count,
        "sort": sort, "facets": facets(base), "columns": shown, "filters": filters,
        "seals": query.family in services.FAMILIES or (not query.family and any(k in services.FAMILIES for k in known)),
    }


def _natural(value):
    """M5 before M10, 4.6 before 10.9."""
    return [(0, float(p), "") if re.fullmatch(r"\d+(?:\.\d+)?", p) else (1, 0.0, p.casefold()) for p in re.findall(r"\d+(?:\.\d+)?|\D+", value)]


def _row(role, rev, tokens, fields, q, own=None):
    facts = rev.facts
    matched = []
    if q and rev.item.material_id == q:
        matched.append("Exact product code")
    elif any(t.lower() in rev.item.material_id.lower() for t in tokens):
        matched.append("Product code")
    for name in fields:
        if any(t.lower() in facts.get(name, "").lower() for t in tokens):
            matched.append(services.TERMS[name].capitalize())
    labels = families.labels(rev.item.family) if own else {}
    for name, label in (own or {}).items():
        label = labels.get(name, label)
        if any(t.lower() in (facts.get(name) or "").lower() for t in tokens) and label not in matched:
            matched.append(label)
    return {
        "id": rev.item_id, "material_id": rev.item.material_id, "family": rev.item.family,
        "number": rev.number, "status": "approved" if services.public_view(role) else rev.item.status,
        "classification": facts.get("classification", ""), "grade": facts.get("grade", ""),
        "nominal_mm": facts.get("nominal_mm", ""), "updated": rev.created, "matched": matched,
        "retired": rev.item.lifecycle == "retired",
    }


def facets(base, limit=200):
    """Distinct public classification and grade values within the caller's visible revisions."""
    def values(name):
        found = (base.order_by().values_list(f"facts__{name}", flat=True).distinct()[: limit + 1])
        return sorted(v for v in found if v not in ("", "?", "N/A", None))[:limit]
    return {"classification": values("classification"), "grade": values("grade")}


def _state(value):
    return {"": "missing", "?": "unknown", "N/A": "not_applicable"}.get(value, "known")


def similar(user, workspace, family, facts, exclude=None, limit=5, *, include_near=False):
    """Rank approved, reusable products of the same family against a set of target facts.

    Returns explanations: matched, differing and unknown attributes, reusable fields and the
    exact approved revision. Only fields in the caller's projection are compared.
    """
    role = services.role_for(user, workspace)
    from . import families
    if not families.exists(family):
        raise ValidationError("Choose a supported product family.")
    permitted = set(services._fields(role, family))
    if family in TECHNICAL:
        compared = [f for f in TECHNICAL[family] if f in permitted]
    else:
        from . import families
        compared = [f for f in families.field_keys(family, ("public",)) if f in permitted and f != "alt_names"]
    candidates = released_revisions(workspace).filter(item__family=family)
    if exclude:
        candidates = candidates.exclude(item_id=exclude)
    nominal = facts.get("nominal_mm", "")
    if _state(nominal) == "known":
        candidates = candidates.exclude(nominal_mm=None).annotate(
            distance=Abs(F("nominal_mm") - Value(Decimal(nominal)))).order_by("distance", "item__material_id")
    elif family in TECHNICAL:
        for name in ("grade", "classification"):
            if _state(facts.get(name, "")) == "known":
                candidates = candidates.filter(**{f"facts__{name}": facts[name]})
        candidates = candidates.order_by("item__material_id")
    else:
        # Session 25: configured families have no nominal size to order by. The first 200 records by code were scored,
        # so in a larger catalogue (800 fasteners) an exact duplicate further down the code order was never seen. The
        # database now ranks candidates by how many of the stated values they share before the top 200 are explained.
        from django.db.models import Case, IntegerField, When
        known = [(f, str(facts[f])) for f in compared if _state(facts.get(f, "")) == "known"]
        if known:
            shared = sum((Case(When(**{f"facts__{f}": v}, then=Value(1)), default=Value(0), output_field=IntegerField())
                          for f, v in known), Value(0))
            candidates = candidates.annotate(shared=shared).order_by("-shared", "item__material_id")
        else:
            candidates = candidates.order_by("item__material_id")
    ranked = []
    for rev in candidates[:200]:
        explanation = explain(compared, facts, rev.facts)
        score = sum(WEIGHTS.get(f, 2) for f in explanation["matches"])
        if _state(nominal) == "known" and rev.nominal_mm is not None:
            gap = abs(rev.nominal_mm - Decimal(nominal))
            score += max(Decimal(0), Decimal(4) - gap) if gap else 0
        ranked.append({
            "id": rev.item_id, "material_id": rev.item.material_id, "number": rev.number,
            "score": float(score), **explanation,
            # Session 25: the candidate's own value of each differing field, for "differs in length (40 mm)".
            "different_values": {f: rev.facts.get(f, "") for f in explanation["differences"]},
            "reusable": [f for f in REUSE_FIELDS if _state(rev.facts.get(f, "")) == "known"],
            "duplicate": bool(compared) and len(explanation["matches"]) == len(compared),
            "near_duplicate": _near_duplicate(explanation, facts, rev.facts) if include_near else None,
        })
    ranked.sort(key=lambda r: (-r["duplicate"], -bool(r["near_duplicate"]), -r["score"], r["material_id"]))
    return ranked[:limit]


def explain(compared, target, candidate):
    result = {"matches": [], "differences": [], "unknown": []}
    for name in compared:
        mine, theirs = target.get(name, ""), candidate.get(name, "")
        if _state(mine) != "known" or _state(theirs) != "known":
            result["unknown"].append(name)
        elif _equal(name, mine, theirs):
            result["matches"].append(name)
        else:
            result["differences"].append(name)
    return result


def _equal(name, a, b):
    if name in ("nominal_mm", "outer_mm", "width_mm", "pack"):
        return Decimal(a) == Decimal(b)
    return a == b


def _near_duplicate(explanation, target, candidate):
    """A narrow review signal: one small dimensional difference, with several known matches."""
    matches, differing = explanation["matches"], explanation["differences"]
    if explanation["unknown"] or len(matches) < 3 or len(differing) != 1:
        return None
    field = differing[0]
    if not field.endswith("_mm") or not any(k.endswith("_mm") for k in matches):
        return None
    try:
        left, right = Decimal(target[field]), Decimal(candidate[field])
    except InvalidOperation:
        return None
    if abs(left - right) <= min(Decimal("0.5"), min(left, right) * Decimal("0.05")):
        return {"field": field, "draft": target[field], "approved": candidate[field]}
    return None


def possible_duplicates(user, workspace, item_id, *, include_near=False):
    """Flag exact duplicates and, if requested, close dimensional differences for employee review."""
    role = services.role_for(user, workspace)
    if services.public_view(role):
        return []
    item = Item.objects.get(pk=item_id, workspace_id=workspace)
    head = item.revisions.get(number=item.number)
    ranked = similar(user, workspace, item.family, head.facts, exclude=item.pk, limit=5, include_near=include_near)
    return [c for c in ranked if c["duplicate"] or (include_near and c["near_duplicate"])]


def compare(user, workspace, item_ids):
    """Side-by-side comparison of 2–4 products using each caller-visible revision."""
    ids = list(dict.fromkeys(item_ids))
    if not 2 <= len(ids) <= 4:
        raise ValidationError("Select between two and four products to compare.")
    role, base = visible_revisions(user, workspace)
    revisions = {rev.item_id: rev for rev in base.filter(item_id__in=ids)}
    if len(revisions) != len(ids):
        raise ValidationError("One or more selected products are unavailable.")
    ordered = [revisions[i] for i in ids]
    fields = []
    for rev in ordered:
        for name in services._fields(role, rev.item.family):
            if name not in fields:
                fields.append(name)
    rows = []
    for name in fields:
        cells = []
        for rev in ordered:
            applicable = name in services._fields(role, rev.item.family)
            value = rev.facts.get(name, "") if applicable else None
            cells.append({"value": value, "state": "not_applicable" if value is None else _state(value)})
        known = [c["value"] for c in cells if c["state"] == "known"]
        if any(c["state"] in ("missing", "unknown") for c in cells):
            verdict = "incomplete"
        elif len(known) == len(cells) and all(_equal(name, known[0], v) for v in known[1:]):
            verdict = "match"
        elif all(c["value"] == "N/A" for c in cells):
            verdict = "match"           # Session 27: recorded as not applicable on every product is the same, not a difference
        else:
            verdict = "differs"
        rows.append({"field": name, "cells": cells, "verdict": verdict})
    releases = {r.item_id: r.number for r in released_revisions(workspace).filter(item_id__in=ids)}
    products = [{
        "id": rev.item_id, "material_id": rev.item.material_id, "family": rev.item.family,
        "number": rev.number, "status": "approved" if services.public_view(role) else rev.item.status,
        "released_number": releases.get(rev.item_id), "verified": rev.verified,
        "descriptions": services._description(rev.item.family, rev.facts, internal=not services.public_view(role),
                                             workspace=workspace)
        if rev.verified and (rev.item.family not in services.FAMILIES or all(
            _state(rev.facts.get(k, "")) == "known" for k in ("grade", "nominal_mm"))) else {},
    } for rev in ordered]
    return {"role": role, "products": products, "rows": rows}
