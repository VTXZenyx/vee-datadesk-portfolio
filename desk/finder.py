"""Assistant product search over approved records, with plain-language reasons. Local only.

Reuses the catalogue's authorized revision sets. The assistant only offers the latest approved
revision of each product as a result, because only approved information may be reused. Ranking
is a retrieval aid: closeness in recorded dimensions never establishes interchangeability.

Criteria come from locally extracted claims (family, nominal, outer, width, pack, grade,
classification) and description words. Description words match classification and grade
wording, approved aliases from business knowledge, and identifiers. A word that matches nothing
is reported back instead of being silently ignored or guessed.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db.models import F, Value
from django.db.models.functions import Abs

from . import services
from .catalogue import released_revisions

SHOWN = 5
DIMENSION_NAMES = {"nominal_mm": "nominal", "outer_mm": "outer", "width_mm": "width"}


@dataclass
class Criteria:
    family: str = ""
    near: str = ""
    low: str = ""
    high: str = ""
    exact: dict = field(default_factory=dict)      # outer_mm/width_mm/pack/grade/classification -> value
    words: list = field(default_factory=list)
    knowledge: dict = field(default_factory=dict)  # word -> {"field": ..., "values": [...], "item": id}
    # Session 25 (D-138): a size stated without "around/about/near" is exact. Exact matches are returned alone; when
    # there are none, the nearest sizes are returned as alternatives and the result says that nothing matched exactly.
    approximate: bool = False

    def empty(self):
        return not (self.family or self.near or self.low or self.high or self.exact or self.words)


def _dec(value):
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _mm(value):
    number = _dec(value)
    if number is None:
        return value
    text = format(number.normalize(), "f")
    return text


APPROXIMATE_WORDS = re.compile(r"(?:(?<!how\s)(?<!what\s)\b(?:around|about|near|nearly)\b(?=[^.?!,;]{0,15}(?:\d|\b(?:ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred)\b))|\b(?:approx\w*|roughly|close\s+to|similar|something\s+like|"
                               r"or\s+so|give\s+or\s+take|ish|nearest|closest)\b|~|\d-?ish\b)", re.I)


def approximate_in(text):
    """Session 25 (D-138): the employee's own words decide whether a size is a neighbourhood or exact."""
    return bool(APPROXIMATE_WORDS.search(text or ""))


def tolerance(near):
    return max(Decimal(2), near * Decimal("0.15"))


def _vocabulary(base):
    def values(name):
        return {v for v in base.order_by().values_list(f"facts__{name}", flat=True).distinct()[:500]
                if v not in ("", "?", "N/A", None)}
    return {"classification": values("classification"), "grade": values("grade")}


def _stem(word):
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def interpret_words(base, words, knowledge):
    """Map description words to exact classification/grade values. Returns (filters, unmatched, used_terms)."""
    vocab = _vocabulary(base)
    filters, unmatched, used = [], [], []
    for word in words:
        stem = _stem(word.lower())
        if word in knowledge:
            entry = knowledge[word]
            filters.append((entry["field"], set(entry["values"]), word))
            used.append(entry)
            continue
        hits = {}
        for name, values in vocab.items():
            matched = {v for v in values if stem in v.lower() or v.lower() == word.lower()}
            if matched:
                hits[name] = matched
        if hits:
            name = "grade" if "grade" in hits and any(v.lower() == word.lower() for v in hits["grade"]) else \
                next(iter(hits))
            filters.append((name, hits[name], word))
        else:
            unmatched.append(word)
    return filters, unmatched, used


def find(user, workspace, criteria: Criteria, limit=SHOWN):
    """Return {"results": [...], "total": n, "unmatched": [...], "terms": [...], "window": ...}."""
    if criteria.low and criteria.low == criteria.high and not criteria.near:
        # Session 25 (D-138): a one-value range ("for a 50 rod", "just the 19 mm ones") is an exact size and behaves
        # like one: exact matches, or labelled nearest alternatives when there are none.
        from dataclasses import replace
        criteria = replace(criteria, near=criteria.low, low="", high="", approximate=False)
    services.role_for(user, workspace)
    base = released_revisions(workspace)
    rows = base
    if criteria.family:
        rows = rows.filter(item__family=criteria.family)
    filters, unmatched, used = interpret_words(rows, criteria.words, criteria.knowledge)
    for name, values, _word in filters:
        rows = rows.filter(**{f"facts__{name}__in": sorted(values)})
    for name in ("grade", "classification"):
        if criteria.exact.get(name):
            rows = rows.filter(**{f"facts__{name}__iexact": criteria.exact[name]})
    if criteria.exact.get("pack"):
        rows = rows.filter(facts__pack=criteria.exact["pack"])
    unmatched_sizes = []
    for name in ("outer_mm", "width_mm"):
        wanted = _dec(criteria.exact.get(name))
        if wanted is not None and not criteria.approximate:
            # Session 26 (S26-03): a stated outer diameter or width is a condition, like the nominal size (D-138). It used
            # to rank only, so "12.5 thick" was reported as found while 9.5 mm seals were listed. When nothing has it, the
            # nearest are still offered and each card says what differs.
            same = [pk for pk, value in rows.values_list("pk", f"facts__{name}") if _dec(value) == wanted]
            if same:
                rows = rows.filter(pk__in=same)
            else:
                unmatched_sizes.append(name)
    near = _dec(criteria.near)
    window = None
    exact_missing = False
    if criteria.low or criteria.high:
        low, high = _dec(criteria.low), _dec(criteria.high)
        if low is not None:
            rows = rows.filter(nominal_mm__gte=low)
        if high is not None:
            rows = rows.filter(nominal_mm__lte=high)
        window = (low, high)
    elif near is not None:
        exact = None if criteria.approximate else rows.filter(nominal_mm=near)
        if exact is not None and exact.exists():
            rows, window = exact, (near, near)
        else:
            spread = tolerance(near)
            rows = rows.filter(nominal_mm__gte=near - spread, nominal_mm__lte=near + spread)
            window = (near - spread, near + spread)
            exact_missing = not criteria.approximate
    total = rows.count()
    if near is not None:
        rows = rows.annotate(gap=Abs(F("nominal_mm") - Value(near))).order_by("gap", "item__material_id")
    else:
        rows = rows.order_by("nominal_mm", "item__material_id")
    ranked = []
    for rev in rows[:200]:
        ranked.append(_explain(rev, criteria, near, filters))
    sized = near is not None or any(criteria.exact.get(k) for k in ("outer_mm", "width_mm"))
    if sized:
        ranked.sort(key=lambda r: (r["distance"], r["material_id"]))
    else:
        # No size to measure closeness against: keep the size order, smallest first (Session 16).
        ranked.sort(key=lambda r: (_dec(r.get("dimensions", {}).get("nominal_mm")) or Decimal(10**9), r["material_id"]))
    ranking = "exact" if near is not None and window == (near, near) else "near" if near is not None else \
        "range" if window else "size" if not sized else "dimensions"
    return {"results": ranked[:limit], "total": total, "unmatched": unmatched, "ranking": ranking,
            "unmatched_sizes": unmatched_sizes,
            "exact_missing": exact_missing, "asked": str(near) if near is not None else "",
            "terms": [f"{w} → {', '.join(sorted(v))}" for _n, v, w in filters], "used_knowledge": used,
            "window": [str(window[0]) if window and window[0] is not None else "",
                       str(window[1]) if window and window[1] is not None else ""] if window else None}


def _explain(rev, criteria, near, filters):
    facts = rev.facts
    reasons, cautions = [], []
    distance = Decimal(0)
    nominal = _dec(facts.get("nominal_mm"))
    if near is not None and nominal is not None:
        gap = nominal - near
        distance += abs(gap) * 4
        if gap == 0:
            reasons.append(f"Same nominal diameter ({_mm(near)} mm)")
        else:
            reasons.append(f"Nominal {_mm(nominal)} mm, {_mm(abs(gap))} mm {'larger' if gap > 0 else 'smaller'}")
    for name in ("outer_mm", "width_mm"):
        wanted = _dec(criteria.exact.get(name))
        have = _dec(facts.get(name))
        if wanted is None:
            continue
        label = DIMENSION_NAMES[name]
        if have is None:
            cautions.append(f"No recorded {label} dimension")
            distance += 10
        elif have == wanted:
            reasons.append(f"Same {label} ({_mm(have)} mm)")
        else:
            distance += abs(have - wanted) * 2
            cautions.append(f"Different {label}: {_mm(have)} mm (you asked for {_mm(wanted)} mm)")
    for name in ("grade", "classification"):
        wanted = criteria.exact.get(name)
        if wanted and facts.get(name, "").lower() == wanted.lower():
            reasons.append(f"Same {services.TERMS[name]} ({facts[name]})")
    for name, values, word in filters:
        if facts.get(name) in values:
            reasons.append(f"{services.TERMS[name].capitalize()} matches “{word}” ({facts[name]})")
    dims = {k: facts.get(k, "") for k in ("nominal_mm", "outer_mm", "width_mm", "pack")
            if facts.get(k, "") not in services.EMPTY and k in services._fields("operator", rev.item.family)}
    return {"id": str(rev.item_id), "material_id": rev.item.material_id, "family": rev.item.family,
            "number": rev.number, "classification": facts.get("classification", ""), "grade": facts.get("grade", ""),
            "dimensions": dims, "reasons": reasons, "cautions": cautions, "distance": float(distance)}


def closest(results):
    """The best-ranked result and the runner-up, for an explained recommendation."""
    if not results:
        return None, None
    ordered = sorted(results, key=lambda r: (r["distance"], r["material_id"]))
    return ordered[0], (ordered[1] if len(ordered) > 1 else None)


def by_identifier(user, workspace, material_id):
    """Exact identity first, then a case-insensitive exact match. Returns (item, latest approved revision)."""
    services.role_for(user, workspace)
    from .models import Item
    item = (Item.objects.filter(workspace_id=workspace, material_id=material_id).first()
            or Item.objects.filter(workspace_id=workspace, material_id__iexact=material_id).first())
    if item is None:
        return None, None
    return item, services.latest_release(item)



WIDEN = re.compile(r"\b(?:all|every|across|regardless|whole|entire|everything|any\s+family|start\s+(?:again|over)|"
                   r"new\s+search|forget\s+(?:that|those))\b", re.I)


def find_configured(user, workspace, text, limit=SHOWN, previous=None, structured=None):
    """Search configured (non-built-in) families from plain words, using each family's definition:
    family names, allowed values typed in full or by a distinctive word ("zinc", "a4", "galv"),
    named numbers ("30 long", "pitch 1.25") and size notation ("M8x30"). A word shared by several
    allowed values ("stainless") matches any of them and says so. `previous` (the filters of the
    last configured search) lets a short follow-up such as "how about 40 long" refine it.
    Returns None when nothing in the text refers to a configured family or value."""
    from . import families
    from .ai import schema as schemas
    from .models import Workspace
    specs = Workspace.objects.get(pk=workspace).policy.get("families", [])
    if not specs:
        return None
    services.role_for(user, workspace)
    built = [schemas.build(s) for s in specs]
    if structured is not None:
        # Session 24 (D-130): criteria the model stated and DataDesk validated (desk/ai/criteria.py). The sentence is
        # not re-read: every condition, including ranges, comes from the validated structure.
        wanted_family = structured["family"]
        filters = {k: _plain(v) for k, v in structured.get("equals", {}).items()}
        ranges = {k: (op, _plain(v)) for k, (op, v) in structured.get("ranges", {}).items()}
        return _configured_rows(workspace, specs, wanted_family, filters, {}, ranges, [], False, {}, limit)
    wanted_family, _span = schemas.detect_family(text, built)
    filters, any_of, notes = {}, {}, []
    # S18-F23: comparisons ("longer than 60", "length over 40", "at least 25 mm bore") become ranges, and their
    # numbers are removed before the exact-value reading so "60" is never also read as "length 60".
    focus = wanted_family or (previous or {}).get("family", "")
    ranges, text = _comparisons(text, [b for b in built if b.key == focus] if focus else built, single=bool(focus))
    consider = [b for b in built if not wanted_family or b.key == wanted_family]
    for b in consider:
        understood = schemas.understand(text, b)
        for key, claim in understood.claims.items():
            f = b.field(key)
            if f.access != "public" or claim.get("conflict") or key in filters:
                continue
            filters[key] = claim["value"]
        for amb in understood.ambiguous:
            if amb["field"] not in filters and b.field(amb["field"]).access == "public":
                any_of[amb["field"]] = amb["options"]
        notes += [n for n in understood.notes if n not in notes]
        for u in understood.unplaced:
            numeric = next((f.name for f in b.fields if f.type in ("decimal", "integer") and f.access == "public"), "size")
            note = (f"I didn't use “{u['value']}” because I couldn't tell which detail it is; name it, for example "
                    f"“{numeric} {u['value'].split()[0]}”.")
            if note not in notes and b is consider[0]:
                notes.append(note)
    refined = False
    if previous and not wanted_family and ranges and not filters and not any_of:
        wanted_family = previous.get("family", "")
        filters = dict(previous.get("filters", {}))
        any_of = dict(previous.get("any_of", {}))
        ranges = {**previous.get("ranges", {}), **ranges}
        for key in ranges:
            filters.pop(key, None)
        refined = True
    # Session 19.2: any family-less filter refines the active search ("ok just the zinc plated ones from that
    # list"); only an explicit widening starts over. The reply says the earlier details were kept.
    if previous and not wanted_family and (filters or any_of) and not WIDEN.search(text):
        wanted_family = previous.get("family", "")
        filters = {**previous.get("filters", {}), **filters}
        any_of = {k: v for k, v in {**previous.get("any_of", {}), **any_of}.items() if k not in filters}
        refined = True
    kept = {}
    if (previous and wanted_family and previous.get("family") and previous["family"] != wanted_family
            and MATCHING.search(text)):
        # S18-F07: "M8 washers" then "and nuts to match?": carry the shared details the new family also has.
        target = next(b for b in built if b.key == wanted_family)
        for key, value in previous.get("filters", {}).items():
            f = next((x for x in target.fields if x.key == key), None)
            if f is not None and f.access == "public" and key not in filters and (
                    f.type != "choice" or value in f.choices):
                filters[key] = kept[key] = value
        if kept:
            refined = True
    if not wanted_family and not filters and not any_of and not ranges:
        return None
    return _configured_rows(workspace, specs, wanted_family, filters, any_of, ranges, notes, refined, kept, limit)


def _plain(value):
    text = str(value)
    return text[:-2] if text.endswith(".0") and _is_number(text) else text


def _configured_rows(workspace, specs, wanted_family, filters, any_of, ranges, notes, refined, kept, limit):
    from . import families
    rows = released_revisions(workspace)
    keys = [s["key"] for s in specs]
    rows = rows.filter(item__family=wanted_family) if wanted_family else rows.filter(item__family__in=keys)
    base = rows
    for key, value in filters.items():
        rows = rows.filter(**{f"facts__{key}": value})
    for key, options in any_of.items():
        rows = rows.filter(**{f"facts__{key}__in": options})
    ranged = None
    if ranges:
        ranged = [rev for rev in rows.select_related("item").order_by("item__material_id")[:5000]
                  if all(_within(rev.facts.get(k.split("__")[0]), op, v) for k, (op, v) in ranges.items())]
    total = len(ranged) if ranged is not None else rows.count()
    nearest = None
    numeric = {k: v for k, v in filters.items() if _is_number(v) and _numeric_field(specs, wanted_family, k)}
    if not total and numeric and wanted_family:
        # S18-F07: no exact size match. Keep every other detail and rank by closeness instead of saying "none".
        relaxed = base
        for key, value in filters.items():
            if key not in numeric:
                relaxed = relaxed.filter(**{f"facts__{key}": value})
        for key, options in any_of.items():
            relaxed = relaxed.filter(**{f"facts__{key}__in": options})
        candidates = list(relaxed.select_related("item")[:2000])
        candidates.sort(key=lambda rev: (sum(_gap(rev.facts.get(k), v) for k, v in numeric.items()), rev.item.material_id))
        # Session 22: "ones with a 90 mm bore" listed 25 mm bearings as "closest", and "use the first one" then
        # chose one. Only sizes reasonably near the request count as close; otherwise nothing is shown.
        far = [rev for rev in candidates if any(_gap(rev.facts.get(k), v) > _tolerance(v) for k, v in numeric.items())]
        if candidates and len(far) == len(candidates):
            closest = candidates[0]
            notes.insert(0, "Nothing has " + ", ".join(
                f"{families.labels(wanted_family).get(k, k).lower()} near {v}" for k, v in numeric.items())
                + "; the closest in the catalogue is " + ", ".join(
                f"{closest.facts.get(k, '?')}" for k in numeric) + ".")
            candidates = []
        else:
            candidates = [rev for rev in candidates if rev not in far] or candidates
        if candidates:
            nearest = numeric
            total = len(candidates)
            notes.insert(0, "Nothing matches " + ", ".join(f"{families.labels(wanted_family).get(k, k).lower()} {v}"
                                                           for k, v in numeric.items())
                         + " exactly, so these are the closest with everything else you asked for.")
            for k in numeric:
                filters.pop(k)
    ordered = candidates[:limit] if nearest else ranged[:limit] if ranged is not None \
        else rows.order_by("item__material_id")[:limit]
    results = []
    for rev in ordered:
        spec = families.spec(rev.item.family)
        public = [f for f in spec["fields"] if f["access"] == "public" and f["key"] != "alt_names"]
        summary = " · ".join(rev.facts.get(f["key"], "") for f in public if rev.facts.get(f["key"]))
        results.append({"id": str(rev.item_id), "material_id": rev.item.material_id, "family": rev.item.family,
                        "number": rev.number, "classification": spec["label"], "grade": "", "dimensions": {},
                        "summary": summary, "facts": {f["key"]: rev.facts.get(f["key"], "") for f in public},
                        "labels": {f["key"]: re.sub(r"\s*\(.*?\)", "", f["label"]) for f in public},
                        "reasons": [f"{families.labels(rev.item.family).get(k, k)} {v}"
                                    for k, v in filters.items()],
                        "cautions": [], "distance": 0})
    label = next((s["label"].lower() + "s" for s in specs if s["key"] == wanted_family), "products")
    for key, options in any_of.items():
        notes.append(f"“{key.replace('_mm', '').replace('_', ' ')}” could be {' or '.join(options)}, so both are "
                     "shown. Say which one to narrow it down.")
    if kept:
        notes.insert(0, "I kept " + ", ".join(f"{families.labels(wanted_family).get(k, k).lower()} {v}"
                                              for k, v in kept.items()) + " from the previous search.")
    return {"results": results, "total": total, "filters": filters, "label": label, "notes": notes,
            "any_of": any_of, "family": wanted_family, "refined": refined, "nearest": nearest or {},
            "ranges": ranges}


def _tolerance(value):
    """How far (relative, like _gap) a size may be from the request and still count as close (Session 22):
    25%, or 3 units for small sizes."""
    try:
        return max(0.25, 3.0 / max(float(value), 1.0))
    except (TypeError, ValueError):
        return 0.25


COMPARE_WORDS = {"longer": ">", "over": ">", "above": ">", "more": ">", "bigger": ">", "larger": ">", "greater": ">",
                 "shorter": "<", "under": "<", "below": "<", "less": "<", "smaller": "<",
                 "least": ">=", "minimum": ">=", "min": ">=", "most": "<=", "maximum": "<=", "max": "<=", "up": "<=",
                 "thicker": ">", "thinner": "<", "wider": ">", "narrower": "<"}
COMPARISON = re.compile(r"(?:\b(?P<label>[a-z][a-z ]{1,20}?)\s+)?\b(?P<word>longer|shorter|thicker|thinner|wider|narrower|bigger|larger|smaller|greater|"
                        r"over|under|above|below|more|less|(?:at\s+)?least|(?:at\s+)?most|minimum|maximum|min|max|up)"
                        r"(?:\s+(?:than|to|of))?\s*(?P<value>\d+(?:\.\d+)?)(?:\s*mm\b)?(?:\s+(?P<after>[a-z]+))?", re.I)


def _comparisons(text, schemas, single=False):
    """({field: (operator, value)}, text without the comparisons) for numeric public fields."""
    found, spans = {}, []

    def field_for(hint):
        for schema in schemas:
            numeric = [f for f in schema.fields if f.type in ("decimal", "integer") and f.access == "public"]
            target = next((f for f in numeric if any(re.search(r"\b" + re.escape(a) + r"(?:s|es)?\b", hint)
                                                     for a in f.aliases) or f.key.split("_")[0] in hint.split()), None)
            if target is None and single and len(numeric) == 1:
                target = numeric[0]
            if target is not None:
                return target
        return None

    # Session 25 (D24-05, F24-15): "from 12 up to 25 long", "25 to 40 long", "between 20 and 30 mm length" are
    # inclusive ranges on one field; they are read first so neither number is read on its own.
    for match in RANGE_WORDS.finditer(text):
        low, high = sorted((match["low"], match["high"]), key=float)
        if low == high:
            continue
        target = field_for(" ".join(x for x in (match["label"], match["after"]) if x).lower())
        if target is None or target.key in found:
            continue
        found[target.key + "__min"] = (">=", low)
        found[target.key + "__max"] = ("<=", high)
        # The label in front ("open bearings 15-17 bore") may hold other conditions: only the range is removed.
        spans.append((match.start("pre") if match["pre"] else match.start("low"), match.end()))
    for match in COMPARISON.finditer(text):
        if any(s < match.end() and match.start() < e for s, e in spans):
            continue
        word = match["word"].lower().split()[-1]
        op = COMPARE_WORDS.get(word)
        if op is None:
            continue
        hint = " ".join(x for x in (match["label"], match["after"]) if x).lower()
        hint += {"longer": " length long", "shorter": " length long", "thicker": " thickness thick",
                 "thinner": " thickness thick", "wider": " width wide", "narrower": " width wide"}.get(word, "")
        target = None
        for schema in schemas:
            numeric = [f for f in schema.fields if f.type in ("decimal", "integer") and f.access == "public"]
            target = next((f for f in numeric if any(re.search(r"\b" + re.escape(a) + r"(?:s|es)?\b", hint) for a in f.aliases)
                           or f.key.split("_")[0] in hint.split()), None)
            if target is None and single and len(numeric) == 1:
                target = numeric[0]
            if target is not None:
                break
        if target is None:
            continue
        found[target.key] = (op, match["value"])
        # Session 25: the label in front ("zinc plated bolts longer than 60") may hold other conditions; only the
        # comparison itself is removed from the text read for exact values.
        spans.append((match.start("word"), match.end()))
    # Session 22 (F22-09): "40 mm or longer", "30 or more", "20 mm and under" put the value first.
    for match in VALUE_FIRST.finditer(text):
        if any(s < match.end() and match.start() < e for s, e in spans):
            continue
        word = match["word"].lower()
        op = ">=" if word in ("longer", "more", "over", "above", "bigger", "larger", "greater", "wider", "thicker",
                              "up") else "<="
        hint = (match["label"] or "").lower() + {"longer": " length long", "shorter": " length long",
                                                "thicker": " thickness thick", "thinner": " thickness thick",
                                                "wider": " width wide", "narrower": " width wide"}.get(word, "")
        target = None
        for schema in schemas:
            numeric = [f for f in schema.fields if f.type in ("decimal", "integer") and f.access == "public"]
            target = next((f for f in numeric if any(re.search(r"\b" + re.escape(a) + r"(?:s|es)?\b", hint)
                                                     for a in f.aliases) or f.key.split("_")[0] in hint.split()), None)
            if target is None and single and len(numeric) == 1:
                target = numeric[0]
            if target is not None:
                break
        if target is None or target.key in found:
            continue
        found[target.key] = (op, match["value"])
        spans.append(match.span())
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + " " + text[end:]
    return found, text


RANGE_WORDS = re.compile(r"(?:\b(?P<label>[a-z][a-z ]{1,20}?)\s+)?(?P<pre>\b(?:from|between)\s+)?(?<![\w.])(?P<low>\d+(?:\.\d+)?)"
                         r"\s*(?:mm\s*)?(?:to|-|–|and|up\s+to|through|till|until)\s*(?P<high>\d+(?:\.\d+)?)(?![\w.])"
                         r"(?:\s*mm\b)?(?:\s+(?P<after>[a-z]+))?", re.I)
VALUE_FIRST = re.compile(r"(?:\b(?P<label>[a-z][a-z ]{1,20}?)\s+(?:of\s+)?)?(?<![\w.])(?P<value>\d+(?:\.\d+)?)\s*(?:mm\b)?\s+"
                         r"(?:or|and)\s+(?P<word>longer|shorter|more|less|over|under|above|below|bigger|smaller|larger|"
                         r"greater|wider|narrower|thicker|thinner|up)\b", re.I)


def _within(value, op, wanted):
    try:
        number, limit = float(value), float(wanted)
    except (TypeError, ValueError):
        return False
    return {">": number > limit, "<": number < limit, ">=": number >= limit, "<=": number <= limit}[op]


MATCHING = re.compile(r"\b(?:to\s+match|matching|that\s+match|same\s+(?:size|thread|bore|one)|to\s+suit|to\s+go\s+with|"
                      r"for\s+(?:those|them|these|that|it)|^\W*(?:and|also|plus)\b)", re.I)


def _is_number(value):
    return bool(re.fullmatch(r"\d+(?:\.\d+)?", str(value or "")))


def _numeric_field(specs, family, key):
    spec = next((s for s in specs if s["key"] == family), None)
    field = next((f for f in (spec or {}).get("fields", []) if f["key"] == key), None)
    return bool(field and field["type"] in ("decimal", "integer"))


def _gap(value, wanted):
    try:
        return abs(float(value) - float(wanted)) / max(float(wanted), 1.0)
    except (TypeError, ValueError):
        return 1e9
