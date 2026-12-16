"""Learning from approved records across every product family (Session 17, D-71).

DataDesk learns *conventions*, never technical values. Everything here is local statistics over one
workspace's approved records (and the approved corrections between their revisions). Nothing is
sent to an AI service or used to train a model. Every finding becomes a *proposed* knowledge item
with its evidence (example records), support count and exceptions; it has no effect until a
different person with approve_knowledge activates it, and it can be revised, retired or rolled back.

What it can find
- code:        the product-code shape a family follows (e.g. RS-999999), with the share of records.
- term:        one preferred spelling for a wording field (classification, grade, configured text
               fields) when approved records or approved corrections use several spellings.
- relation:    an observed co-occurrence between two categorical fields ("when material is
               Stainless A4, strength grade is A4-80 in 18 of 18 approved bolts"). Active relations
               only ever produce an advisory check on a draft; they never fill or change a value.
- description: a description format inferred from the description column of an imported
               workbook (onboarding), matched against the same rows' mapped fields.

What it cannot learn: dimensions, materials, suitability or any value for a new product; rules from
a single correction; anything from another workspace; anything from unapproved drafts.
"""
import re
from collections import Counter, defaultdict

from . import families
from .contract import FAMILIES as BUILT_IN

MIN_CODE_SUPPORT = 5
MIN_CODE_SHARE = 0.6
MIN_TERM_SUPPORT = 3
MIN_RELATION_SUPPORT = 5
MIN_RELATION_SHARE = 0.9
MAX_RELATIONS = 12
MIN_DESCRIPTION_SUPPORT = 5
MIN_DESCRIPTION_SHARE = 0.6
BUILT_IN_LABELS = {"rod": "Rod seal", "gasket": "Gasket"}
BUILT_IN_FIELD_LABELS = {"classification": "classification", "grade": "material grade"}
EMPTY = ("", "?", "N/A")


def normal(text):
    return re.sub(r"[\s_-]+", "", str(text).lower())


def family_label(family):
    if family in BUILT_IN_LABELS:
        return BUILT_IN_LABELS[family]
    found = families.spec(family)
    return found["label"] if found else family


def field_label(family, field):
    if family in BUILT_IN:
        return BUILT_IN_FIELD_LABELS.get(field, field.replace("_", " "))
    return families.labels(family).get(field, field).lower()


def wording_fields(family):
    """Free-text fields where several spellings of one value can appear."""
    if family in BUILT_IN:
        return ("classification", "grade")
    found = families.spec(family) or {"fields": []}
    return tuple(f["key"] for f in found["fields"] if f["type"] == "text" and f["access"] != "restricted"
                 and not any(word in f["key"] for word in ("code", "supplier", "drawing")))


def categorical_fields(family):
    """Fields with a small set of values, where co-occurrence is meaningful."""
    if family in BUILT_IN:
        return ("classification", "grade")
    found = families.spec(family) or {"fields": []}
    return tuple(f["key"] for f in found["fields"] if f["type"] == "choice" and f["access"] != "restricted")


def released_rows(workspace):
    from .catalogue import released_revisions
    return list(released_revisions(workspace).values("item_id", "item__material_id", "item__family", "number", "facts"))


def cite(row, field=None):
    entry = {"item": str(row["item_id"]), "material_id": row["item__material_id"], "revision": row["number"]}
    if field:
        entry["value"] = row["facts"].get(field, "")
    return entry


def shape(code):
    return re.sub(r"\d", "9", code)


def regex(found_shape):
    return "".join(r"\d" if c == "9" else re.escape(c) for c in found_shape)


# Findings ---------------------------------------------------------------------------------------

def code_findings(by_family):
    for family, rows in by_family.items():
        shapes = Counter(shape(r["item__material_id"]) for r in rows)
        found, support = shapes.most_common(1)[0]
        share = support / len(rows)
        if support < MIN_CODE_SUPPORT or share < MIN_CODE_SHARE:
            continue
        matching = [r for r in rows if shape(r["item__material_id"]) == found]
        yield {"kind": "code", "key": found, "family": family,
               "payload": {"regex": regex(found), "example": matching[0]["item__material_id"], "share": round(share, 3)},
               "evidence": [cite(r) for r in matching[:8]],
               "exceptions": [cite(r) for r in rows if shape(r["item__material_id"]) != found][:6],
               "support": support,
               "reason": f"{support} of {len(rows)} approved {family_label(family).lower()} codes ({share:.0%}) "
                         f"follow this pattern."}


def approved_corrections(workspace):
    """Wording changes between consecutive revisions where the later one was approved:
    {(family, field, old, new): [revision ids]}. Only same-word spelling corrections count."""
    from .models import Revision
    found = defaultdict(list)
    approved = Revision.objects.filter(item__workspace_id=workspace, approval__isnull=False, number__gt=1) \
        .select_related("item").order_by("pk")
    for rev in approved[:3000]:
        before = Revision.objects.filter(item=rev.item, number=rev.number - 1).values_list("facts", flat=True).first()
        if not before:
            continue
        for field in wording_fields(rev.item.family):
            old, new = before.get(field, ""), rev.facts.get(field, "")
            if old not in EMPTY and new not in EMPTY and old != new and normal(old) == normal(new):
                found[(rev.item.family, field, old, new)].append(rev.pk)
    return found


def term_findings(by_family, corrections):
    for family, rows in by_family.items():
        for field in wording_fields(family):
            groups = defaultdict(Counter)
            examples = defaultdict(list)
            for row in rows:
                value = row["facts"].get(field, "")
                if value in EMPTY:
                    continue
                groups[normal(value)][value] += 1
                examples[value].append(row)
            for (f, fld, old, new), revs in corrections.items():
                if f == family and fld == field:
                    groups[normal(new)][new] += 0
            for key, counts in groups.items():
                corrected = {old for (f, fld, old, new) in corrections if f == family and fld == field and normal(new) == key}
                variants = set(counts) | corrected
                if len(variants) < 2:
                    continue
                preferred, support = counts.most_common(1)[0]
                if support < MIN_TERM_SUPPORT:
                    continue
                others = sorted(v for v in variants if v != preferred)
                fixes = sum(len(r) for (f, fld, old, new), r in corrections.items()
                            if f == family and fld == field and normal(new) == key)
                exceptions = [cite(r, field) for v in others for r in examples[v][:4]]
                yield {"kind": "term", "key": preferred, "family": family,
                       "payload": {"preferred": preferred, "variants": others, "field": field},
                       "evidence": [cite(r, field) for r in examples[preferred][:8]], "exceptions": exceptions,
                       "support": support,
                       "reason": f"{support} approved records write the {field_label(family, field)} “{preferred}”; "
                                 f"{len(exceptions)} use another spelling"
                                 + (f"; {fixes} approved correction(s) changed a variant to it." if fixes else ".")}


def relation_findings(by_family):
    findings = []
    for family, rows in by_family.items():
        fields = categorical_fields(family)
        for left in fields:
            for right in fields:
                if left == right:
                    continue
                spread = Counter(r["facts"].get(right, "") for r in rows if r["facts"].get(right, "") not in EMPTY)
                if len(spread) < 2:
                    continue  # every record has the same value: nothing to learn
                by_value = defaultdict(list)
                for row in rows:
                    a, b = row["facts"].get(left, ""), row["facts"].get(right, "")
                    if a not in EMPTY and b not in EMPTY:
                        by_value[a].append(row)
                for value, matched in by_value.items():
                    if len(matched) < MIN_RELATION_SUPPORT:
                        continue
                    counts = Counter(r["facts"][right] for r in matched)
                    then, support = counts.most_common(1)[0]
                    share = support / len(matched)
                    if share < MIN_RELATION_SHARE or spread[then] == sum(spread.values()):
                        continue
                    label = family_label(family).lower()
                    findings.append({
                        "kind": "relation", "key": f"{left}={value} -> {right}", "family": family,
                        "payload": {"if_field": left, "if_value": value, "then_field": right, "then_value": then,
                                    "support": support, "total": len(matched), "share": round(share, 3)},
                        "evidence": [cite(r, right) for r in matched if r["facts"][right] == then][:8],
                        "exceptions": [cite(r, right) for r in matched if r["facts"][right] != then][:6],
                        "support": support,
                        "reason": f"In {support} of {len(matched)} approved {label} records with "
                                  f"{field_label(family, left)} {value}, the {field_label(family, right)} is {then}. "
                                  f"An observed pattern, not a technical rule: it only prompts a check."})
    findings.sort(key=lambda f: (-f["support"], f["key"]))
    return findings[:MAX_RELATIONS]


def findings(workspace):
    rows = released_rows(workspace)
    by_family = defaultdict(list)
    for row in rows:
        by_family[row["item__family"]].append(row)
    yield from code_findings(by_family)
    # S18-F16: the same product recorded twice (identical facts under another code) is one piece of evidence.
    # Wording and relation support count distinct records, so duplicates can't manufacture a convention.
    distinct = {family: list({_signature(r): r for r in rows}.values()) for family, rows in by_family.items()}
    yield from term_findings(distinct, approved_corrections(workspace))
    yield from relation_findings(distinct)


def _signature(row):
    facts = row["facts"]
    return tuple(sorted((k, v) for k, v in facts.items() if k not in ("cost", "notes", "supplier", "supplier_code",
                                                                      "drawing", "drawing_rev") and v not in EMPTY))


# Description formats from an imported workbook --------------------------------------------------

def description_template(rows, family, field_keys):
    """Infer a description format from imported rows: [{"text": description, "facts": {...}}].
    Each mapped value found in the text becomes a placeholder; the most common resulting format wins.
    Returns (template, support, total, examples) or None."""
    label = family_label(family)
    found = Counter()
    examples = defaultdict(list)
    usable = 0
    for row in rows:
        text = (row.get("text") or "").strip()
        if not text or len(text) > 120:
            continue
        usable += 1
        values = {k: str(v) for k, v in row["facts"].items() if k in field_keys and str(v) not in EMPTY and len(str(v)) > 0}
        template = text
        # Longest values first so "Stainless A4" is replaced before "A4".
        for key, value in sorted(values.items(), key=lambda kv: -len(kv[1])):
            # A number may be followed directly by its unit ("30mm"); the unit stays literal text.
            tail = r"(?=(?:mm)?(?![\w.]))" if re.fullmatch(r"[0-9.]+", value) else r"(?![\w.])"
            pattern = re.compile(r"(?<![\w.])" + re.escape(value) + tail, re.IGNORECASE)
            template, n = pattern.subn("{" + key + "}", template, count=1)
        template = re.sub(r"(?<![\w])" + re.escape(label) + r"(?![\w])", "{label}", template, count=1, flags=re.I)
        if "{" not in template:
            continue
        found[template] += 1
        examples[template].append(row)
    if not found:
        return None
    template, support = found.most_common(1)[0]
    if support < MIN_DESCRIPTION_SUPPORT or support / max(usable, 1) < MIN_DESCRIPTION_SHARE:
        return None
    return template, support, usable, examples[template][:8]


# Using approved knowledge on a draft ------------------------------------------------------------

def _highest(workspace, family, pattern):
    from .models import Item
    best, best_number = None, -1
    for code in Item.objects.filter(workspace_id=workspace, family=family).values_list("material_id", flat=True):
        if re.fullmatch(pattern, code):
            digits = "".join(re.findall(r"\d+", code))
            if digits and int(digits) > best_number:
                best, best_number = code, int(digits)
    return best


def advice(workspace, family, material_id, facts, items=None):
    """Advisory checks from ACTIVE knowledge for a product being prepared. Never blocking, never a
    value change: each entry says which approved convention it comes from."""
    from .knowledge import snapshot
    items = snapshot(workspace) if items is None else items
    found = []
    for item in items:
        if item["family"] not in ("", family):
            continue
        payload = item["payload"]
        if item["kind"] == "code" and material_id and not re.fullmatch(payload["regex"], material_id):
            highest = _highest(workspace, family, payload["regex"])
            found.append({"kind": "code", "field": "material_id", "rule": item["id"],
                          "message": f"Approved {family_label(family).lower()} codes follow {payload['example']} "
                                     f"(pattern {item['key']}); {material_id} does not."
                                     + (f" The highest code in that pattern is {highest}." if highest else "")})
        elif item["kind"] == "term":
            field = payload.get("field", "classification")
            value = facts.get(field, "")
            if value not in EMPTY and value != payload["preferred"] and normal(value) == normal(payload["preferred"]):
                found.append({"kind": "term", "field": field, "rule": item["id"],
                              "message": f"The approved wording for the {field_label(family, field)} is "
                                         f"“{payload['preferred']}” (not “{value}”). Descriptions already use it."})
        elif item["kind"] == "relation":
            left, right = payload["if_field"], payload["then_field"]
            if facts.get(left) == payload["if_value"] and facts.get(right, "") not in EMPTY \
                    and facts.get(right) != payload["then_value"]:
                found.append({"kind": "relation", "field": right, "rule": item["id"],
                              "message": f"Approved {family_label(family).lower()} records with "
                                         f"{field_label(family, left)} {payload['if_value']} use "
                                         f"{field_label(family, right)} {payload['then_value']} "
                                         f"({payload['support']} of {payload['total']}). "
                                         f"This one has {facts.get(right)}: check it is intended."})
    return found


def code_suggestion(workspace, family, items=None):
    """The approved code pattern and the highest code currently using it, for a new product."""
    from .knowledge import snapshot
    for item in snapshot(workspace) if items is None else items:
        if item["kind"] == "code" and item["family"] == family:
            return {"pattern": item["key"], "example": item["payload"]["example"],
                    "highest": _highest(workspace, family, item["payload"]["regex"])}
    return None


def next_code(workspace, family, items=None):
    """Session 23 (BR02, D-127): the next free code in the approved pattern, as a SUGGESTION only.

    The highest code in the active approved pattern has its last number group increased by one, keeping its width
    (leading zeros) and every other character exactly; a code that already exists is skipped. Nothing is reserved:
    the identifier is assigned only when someone creates the draft, and the database's unique identity constraint
    makes a concurrent second creation fail cleanly (the employee then takes the next suggestion). Returns None when
    there is no approved pattern for the family (no universal policy is invented)."""
    from .models import Item
    found = code_suggestion(workspace, family, items)
    if not found or not found.get("highest"):
        return None
    from .knowledge import snapshot
    pattern = next(i["payload"]["regex"] for i in (snapshot(workspace) if items is None else items)
                   if i["kind"] == "code" and i["family"] == family)
    candidate = found["highest"]
    for _attempt in range(50):
        groups = list(re.finditer(r"\d+", candidate))
        if not groups:
            return None
        last = groups[-1]
        bumped = str(int(last.group()) + 1).zfill(len(last.group()))
        if len(bumped) > len(last.group()):
            return None                     # the pattern's number range is exhausted; a person decides
        candidate = candidate[:last.start()] + bumped + candidate[last.end():]
        if re.fullmatch(pattern, candidate) and not Item.objects.filter(workspace_id=workspace,
                                                                         material_id=candidate).exists():
            return {"code": candidate, "pattern": found["pattern"], "example": found["example"],
                    "highest": found["highest"], "status": "suggested"}
    return None
