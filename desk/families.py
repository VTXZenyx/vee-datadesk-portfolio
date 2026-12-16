"""Configurable product families (Session 09).

Seals (`rod`) and gaskets (`gasket`) stay code-defined. Other families are owner-configured data in
`Workspace.policy["families"]`: attributes with a type, unit, requirement, confidentiality class,
optional allowed values and search synonyms, plus a customer description format and simple
declarative rules. No executable rules are accepted.

    {"key": "bolt", "label": "Bolt", "version": 2,
     "fields": [{"key": "thread", "label": "Thread size", "type": "choice", "choices": ["M6", "M8"],
                 "required": true, "access": "public", "synonyms": ["thread", "size"]}, ...],
     "description": "{label} {thread} x {length_mm} {strength} {finish}",
     "rules": [{"type": "greater_than", "field": "outer_mm", "than": "inner_mm"}]}

access: public (customer exports, AI if the policy shares it), internal (staff only, never AI),
restricted (needs view_restricted; never AI, never customer exports).

A family key must be unique within the database (records carry only the key). Businesses that
must not share configuration use separate databases (see docs/SECURITY.md).
Every saved definition is also stored as an immutable FamilyVersion row, and approvals record the
family version they were approved under (Approval.family_version; knowledge_version is separate),
so an approved record is exported and described under its original rules after the owner edits
the family. `reuse` marks fields an approved reference may supply to a new product (default:
public choice and number fields; never text, internal or restricted fields).
"""
import contextvars
import re
from decimal import Decimal, InvalidOperation
from string import Formatter

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from .models import Workspace

BUILT_IN = ("rod", "gasket")
TYPES = ("decimal", "integer", "text", "choice")
ACCESS = ("public", "internal", "restricted")
KEY = re.compile(r"[a-z][a-z0-9_]{1,23}")
TEMPLATES = {
    "fasteners": [
        {"key": "bolt", "label": "Bolt", "fields": [
            {"key": "thread", "label": "Thread size", "type": "choice", "required": True, "access": "public",
             "choices": ["M5", "M6", "M8", "M10", "M12", "M16", "M20"], "synonyms": ["thread", "size", "dia"]},
            {"key": "pitch_mm", "label": "Pitch (mm)", "type": "decimal", "required": True, "access": "public",
             "synonyms": ["pitch"], "depends_on": ["thread"]},
            {"key": "length_mm", "label": "Length (mm)", "type": "decimal", "required": True, "access": "public",
             "synonyms": ["length", "long"]},
            {"key": "material", "label": "Material", "type": "choice", "required": True, "access": "public",
             "choices": ["Steel", "Stainless A2", "Stainless A4", "Brass"], "synonyms": ["material"]},
            {"key": "strength", "label": "Strength grade", "type": "choice", "required": True, "access": "public",
             "choices": ["4.6", "8.8", "10.9", "12.9", "A2-70", "A4-80", "N/A"], "synonyms": ["grade", "class"],
             # A strength grade belongs to its material: a steel 8.8 is never copied onto a stainless or brass variant (Session 27).
             "depends_on": ["material"]},
            {"key": "finish", "label": "Surface finish", "type": "choice", "required": True, "access": "public",
             "choices": ["Plain", "Zinc plated", "Hot-dip galvanised", "Black oxide"], "synonyms": ["finish"]},
            {"key": "supplier_code", "label": "Supplier product code", "type": "text", "required": True,
             "access": "internal", "synonyms": ["supplier"]},
            {"key": "alt_names", "label": "Other names", "type": "text", "required": False, "access": "public"},
            {"key": "cost", "label": "Supplier cost (NZD)", "type": "decimal", "required": False,
             "access": "restricted"},
        ], "description": "{label} {thread} x {length_mm} {strength} {finish}"},
        {"key": "nut", "label": "Nut", "fields": [
            {"key": "thread", "label": "Thread size", "type": "choice", "required": True, "access": "public",
             "choices": ["M5", "M6", "M8", "M10", "M12", "M16", "M20"], "synonyms": ["thread", "size"]},
            {"key": "pitch_mm", "label": "Pitch (mm)", "type": "decimal", "required": True, "access": "public",
             "depends_on": ["thread"]},
            {"key": "material", "label": "Material", "type": "choice", "required": True, "access": "public",
             "choices": ["Steel", "Stainless A2", "Stainless A4", "Brass"]},
            {"key": "strength", "label": "Property class", "type": "choice", "required": True, "access": "public",
             "choices": ["5", "8", "10", "A2-70", "A4-80", "N/A"], "depends_on": ["material"]},
            {"key": "finish", "label": "Surface finish", "type": "choice", "required": True, "access": "public",
             "choices": ["Plain", "Zinc plated", "Hot-dip galvanised", "Black oxide"]},
            {"key": "supplier_code", "label": "Supplier product code", "type": "text", "required": True,
             "access": "internal"},
            {"key": "cost", "label": "Supplier cost (NZD)", "type": "decimal", "required": False,
             "access": "restricted"},
        ], "description": "{label} {thread} class {strength} {finish}"},
        {"key": "washer", "label": "Washer", "fields": [
            {"key": "thread", "label": "For thread", "type": "choice", "required": True, "access": "public",
             "choices": ["M5", "M6", "M8", "M10", "M12", "M16", "M20"], "synonyms": ["size"]},
            {"key": "inner_mm", "label": "Inner diameter (mm)", "type": "decimal", "required": True, "access": "public",
             "depends_on": ["thread"]},
            {"key": "outer_mm", "label": "Outer diameter (mm)", "type": "decimal", "required": True, "access": "public",
             "depends_on": ["thread", "inner_mm"]},
            {"key": "thickness_mm", "label": "Thickness (mm)", "type": "decimal", "required": True, "access": "public",
             "depends_on": ["thread"]},
            {"key": "material", "label": "Material", "type": "choice", "required": True, "access": "public",
             "choices": ["Steel", "Stainless A2", "Stainless A4", "Brass"]},
            {"key": "finish", "label": "Surface finish", "type": "choice", "required": True, "access": "public",
             "choices": ["Plain", "Zinc plated", "Hot-dip galvanised", "Black oxide"]},
            {"key": "supplier_code", "label": "Supplier product code", "type": "text", "required": True,
             "access": "internal"},
            {"key": "cost", "label": "Supplier cost (NZD)", "type": "decimal", "required": False,
             "access": "restricted"},
        ], "description": "{label} {thread} {outer_mm} x {thickness_mm} {material} {finish}",
         "rules": [{"type": "greater_than", "field": "outer_mm", "than": "inner_mm"}]},
    ],
}


def field_unit(field):
    if "unit" in field:
        return field["unit"]
    if field["type"] == "decimal" and (field["key"].endswith("_mm") or "(mm)" in field["label"].lower()):
        return "mm"
    return ""


def validate_family(spec):
    """Return a cleaned family definition or raise ValidationError with plain reasons."""
    problems = []
    if not isinstance(spec, dict) or not KEY.fullmatch(str(spec.get("key", ""))) or len(spec["key"]) > 12:
        raise ValidationError("A family key is 2–12 lowercase letters, digits or underscores.")
    if spec["key"] in BUILT_IN:
        raise ValidationError("rod and gasket are built-in families.")
    fields, seen = [], set()
    for raw in spec.get("fields", []):
        key = str(raw.get("key", ""))
        if not KEY.fullmatch(key) or key in seen or key in ("material_id", "family"):
            problems.append(f"Field key “{key}” is invalid or repeated.")
            continue
        seen.add(key)
        kind, access = raw.get("type"), raw.get("access", "internal")
        if kind not in TYPES or access not in ACCESS:
            problems.append(f"{key}: choose a supported type and access class.")
            continue
        unit = field_unit(raw)
        if unit not in ("", "mm") or (unit and kind != "decimal"):
            problems.append(f"{key}: use millimetres for a decimal field or select Unitless.")
        if "unit" in raw and unit != "mm" and (key.endswith("_mm") or "(mm)" in raw["label"].lower()):
            problems.append(f"{key}: the key or label says millimetres. Select Millimetres or change the label and key.")
        choices = [str(c).strip() for c in raw.get("choices", [])] if kind == "choice" else []
        if kind == "choice" and (not choices or any(not c or len(c) > 40 for c in choices)
                                 or len({c.casefold() for c in choices}) != len(choices)):
            problems.append(f"{key}: provide distinct allowed values, each 1–40 characters.")
        synonyms = [str(s).strip().lower() for s in raw.get("synonyms", [])]
        if len(synonyms) > 8 or any(not 0 < len(term) <= 30 for term in synonyms):
            problems.append(f"{key}: provide up to eight search terms of 1–30 characters each.")
        if access == "restricted" and raw.get("required"):
            problems.append(f"{key}: restricted fields cannot be required (not everyone can see them).")
        reuse = raw.get("reuse")
        if reuse is not None and (type(reuse) is not bool or (reuse and (access != "public" or kind == "text"))):
            problems.append(f"{key}: only public choice or number fields can be reused from a reference.")
            continue
        clean = {"key": key, "label": str(raw.get("label") or key)[:60], "type": kind,
                 "required": bool(raw.get("required")), "access": access, "choices": choices,
                 "synonyms": synonyms}
        if reuse is not None:
            clean["reuse"] = reuse
        if "depends_on" in raw:
            depends = raw.get("depends_on")
            if not isinstance(depends, list) or any(not isinstance(d, str) for d in depends) or key in depends:
                problems.append(f"{key}: list the other fields this value depends on.")
            else:
                clean["depends_on"] = list(dict.fromkeys(depends))
        if "unit" in raw:
            clean["unit"] = unit
        fields.append(clean)
    if not fields:
        problems.append("Add at least one field.")
    known = {f["key"] for f in fields}
    for f in fields:
        unknown = [d for d in f.get("depends_on", []) if d not in known]
        if unknown:
            problems.append(f"{f['key']}: depends on unknown field(s) {', '.join(unknown)}.")
    description = str(spec.get("description", "{label}"))[:120]
    public = {f["key"] for f in fields if f["access"] == "public"} | {"label"}
    try:
        for _text, name, format_spec, conversion in Formatter().parse(description):
            if name is not None and (name not in public or format_spec or conversion):
                problems.append(f"The description may only use simple public fields. Check “{name}”.")
    except ValueError:
        problems.append("Use matching braces around each description field.")
    rules = []
    numeric = {f["key"]: field_unit(f) for f in fields if f["type"] in ("decimal", "integer")}
    for rule in spec.get("rules", []):
        larger, smaller = rule.get("field"), rule.get("than")
        if (rule.get("type") == "greater_than" and larger != smaller
                and larger in numeric and smaller in numeric and numeric[larger] == numeric[smaller]):
            rules.append({"type": "greater_than", "field": larger, "than": smaller})
        else:
            problems.append("Use two different numeric fields with the same measurement unit for each comparison.")
    if problems:
        raise ValidationError(problems)
    return {"key": spec["key"], "label": str(spec.get("label") or spec["key"])[:40], "fields": fields,
            "description": description, "rules": rules, "version": int(spec.get("version", 0)) + 1}


@transaction.atomic
def install(workspace, specs, expected_version=None):
    """Validate, lock and store family definitions. An editor saves against the version it opened."""
    clean_specs = [validate_family(spec) for spec in specs]
    with connection.cursor() as cursor:
        for key in sorted({spec["key"] for spec in clean_specs}):
            cursor.execute("SELECT pg_advisory_xact_lock(1401, hashtext(%s))", [key])
    ws = Workspace.objects.select_for_update().get(pk=workspace)
    current = {f["key"]: f for f in ws.policy.get("families", [])}
    for clean in clean_specs:
        previous = current.get(clean["key"], {})
        version = previous.get("version", 0)
        if expected_version is not None and expected_version != version:
            raise ValidationError("This family changed while you were editing it. Reopen it and check the latest version.")
        for field in previous.get("fields", []):
            updated = next((f for f in clean["fields"] if f["key"] == field["key"]), None)
            if updated and (updated["type"] != field["type"] or field_unit(updated) != field_unit(field)):
                raise ValidationError(f"Keep the type and unit of “{field['key']}”. Use a new field key for a different measurement.")
        clean["version"] = version + 1
        clash = [w for w in Workspace.objects.exclude(pk=workspace)
                 if any(f["key"] == clean["key"] for f in w.policy.get("families", []))]
        if clash:
            raise ValidationError(f"The family key “{clean['key']}” is already used by another business in this "
                                  "database. Use a separate database for that business, or another key.")
        current[clean["key"]] = clean
        from .models import FamilyVersion
        FamilyVersion.objects.create(workspace=ws, key=clean["key"], version=clean["version"], definition=clean)
    ws.policy = {**ws.policy, "families": list(current.values())}
    ws.save(update_fields=["policy"])
    return list(current.values())


_cache = {}
# Session 31 (D-196): a read-only memo for one scan over many approved products (the description comparison). Set only
# inside services.memoized(); every other call reads the database as before.
MEMO = contextvars.ContextVar("desk_definition_memo", default=None)


def spec(family, version=None):
    """The configured definition of a non-built-in family, or None.

    version=None: the current definition. A positive version: that exact historical definition.
    version=0: an approval recorded before versions existed; the earliest recorded definition."""
    if family in BUILT_IN:
        return None
    memo = MEMO.get()
    if memo is not None:
        key = ("spec", family, version)
        if key not in memo:
            memo[key] = _spec(family, version)
        return memo[key]
    return _spec(family, version)


def _spec(family, version=None):
    if version is not None:
        from .models import FamilyVersion
        rows = FamilyVersion.objects.filter(key=family).order_by("version")
        row = rows.filter(version=version).first() if version else rows.first()
        if row is not None:
            return row.definition
    for ws in Workspace.objects.exclude(policy={}).only("policy"):
        for f in ws.policy.get("families", []):
            if f["key"] == family:
                return f
    return None


def workspace_families(workspace):
    """[(key, label)] the business actually uses: its configured families, plus the built-in seal
    and gasket families when it has such records or has configured nothing else."""
    from .models import Item
    configured = [(f["key"], f["label"]) for f in Workspace.objects.get(pk=workspace).policy.get("families", [])]
    built_in = [("rod", "Manufactured rod seal"), ("gasket", "Purchased gasket")]
    if not configured or Item.objects.filter(workspace_id=workspace, family__in=BUILT_IN).exists():
        return built_in + configured
    return configured


def examples(workspace):
    """Starter requests for the assistant, written for the business's own families."""
    keys = [k for k, _l in workspace_families(workspace)]
    if "rod" in keys:
        return ["What can you help me with?", "Do we have any rod seals around 18 mm?",
                "Find gaskets between 15 and 25 mm", "Create a new rod seal"]
    found = [spec(k) for k in keys[:2]]
    first = found[0]["label"].lower() if found and found[0] else "product"
    second = found[1]["label"].lower() if len(found) > 1 and found[1] else first
    return ["What can you help me with?", f"Do we have any M10 {first}s in zinc?" if first == "bolt"
            else f"Find {first}s", f"Create a new {second}", f"Create a new {first}"]


def current_version(family):
    found = spec(family)
    return int(found.get("version", 1)) if found else 0


def reuse_fields(family):
    """Fields an approved reference may supply to a new product of this family."""
    if family in BUILT_IN:
        from .contract import REUSE_FIELDS
        return REUSE_FIELDS
    found = spec(family)
    if not found:
        return ()
    return tuple(f["key"] for f in found["fields"]
                 if f.get("reuse", f["access"] == "public" and f["type"] in ("choice", "decimal", "integer")))


def dependencies(family, version=None):
    """{field: determinants} for values that a reference may only supply while their basis is unchanged
    (Session 18, D-75). A bearing's outside diameter depends on its bore; a pulley's outside diameter on its
    tooth count and pitch. Families declare this per field (`depends_on`). A family that declares nothing
    gets the conservative default: every reusable measurement depends on every other measurement, so
    changing one never leaves another silently copied. Built-in seals and gaskets copy no dimensions."""
    if family in BUILT_IN:
        return {}
    found = spec(family, version)
    if not found:
        return {}
    reusable = set(reuse_fields(family))
    if any("depends_on" in f for f in found["fields"]):
        return {f["key"]: tuple(f.get("depends_on", ())) for f in found["fields"]
                if f["key"] in reusable and f.get("depends_on")}
    measures = [f["key"] for f in found["fields"] if f["key"] in reusable and f["type"] in ("decimal", "integer")]
    return {key: tuple(m for m in measures if m != key) for key in measures if len(measures) > 1}


def declared(family):
    """True when the family definition states its dependencies (as opposed to the conservative default)."""
    found = spec(family)
    return bool(found) and any("depends_on" in f for f in found["fields"])


def dependents(family, changed):
    """Reusable fields whose basis is among `changed` (and that were not changed themselves)."""
    changed = set(changed)
    return {key for key, basis in dependencies(family).items() if key not in changed and changed & set(basis)}


def stale_dependents(family, facts, evidence):
    """Assessment entries for values copied from a reference after a value they depend on changed and
    not verified since. The employee re-enters or verifies them; nothing is changed automatically."""
    found = []
    names = {k: re.sub(r"\s*\(.*?\)", "", v) for k, v in labels(family).items()}
    for key, basis in dependencies(family).items():
        entry = evidence.get(key) or {}
        if entry.get("source") != "approved reference" or entry.get("verified_by") or facts.get(key, "") in ("", "?", "N/A"):
            continue
        moved = [b for b in basis if facts.get(b, "") not in ("", "?", "N/A") and (
            (evidence.get(b) or {}).get("source") != "approved reference"
            or (evidence.get(b) or {}).get("item") != entry.get("item"))]
        if moved:
            found.append({"kind": "dependent", "field": key, "message": (
                f"The {names.get(key, key).lower()} was copied from the reference product, but the "
                f"{', '.join(names.get(b, b).lower() for b in moved)} changed since. Check it and enter the right "
                "value (or verify it if it still applies).")})
    return found


def exists(family):
    return family in BUILT_IN or spec(family) is not None


def field_keys(family, access=("public", "internal", "restricted"), version=None):
    found = spec(family, version)
    return tuple(f["key"] for f in found["fields"] if f["access"] in access) if found else ()


def export_keys(family, access, version):
    """Fields of the approved (pinned) definition that are allowed under BOTH the pinned and the
    current access classes: a field the owner later makes stricter is no longer exported (review L7)."""
    pinned = field_keys(family, access, version)
    current = spec(family)
    if not current:
        return pinned
    permitted = {f["key"] for f in current["fields"] if f["access"] in access}
    return tuple(k for k in pinned if k in permitted)


def required(family):
    found = spec(family)
    return tuple(f["key"] for f in found["fields"] if f["required"]) if found else ()


def labels(family):
    found = spec(family)
    return {f["key"]: f["label"] for f in found["fields"]} if found else {}


def check(family, name, value):
    """Problem text for one value, or None. Blank, ? and N/A are state markers as elsewhere."""
    found = spec(family)
    field = next((f for f in found["fields"] if f["key"] == name), None) if found else None
    if field is None:
        return "This field is not part of the product family."
    if not isinstance(value, str) or value != value.strip() or len(value) > 200:
        return "Check length and spaces."
    if value in ("", "?", "N/A"):
        return None
    if value[:1] in ("=", "+", "@") and field["type"] == "text" and field["key"] != "supplier_code":
        return "A value can't start with =, + or @ (spreadsheet formula characters)."
    if field["type"] == "decimal":
        if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", value):
            return "Use a positive decimal with a dot, up to three decimal places."
    elif field["type"] == "integer" and not re.fullmatch(r"[0-9]{1,9}", value):
        return "Use a whole number."
    elif field["type"] == "choice" and value not in field["choices"]:
        return f"Choose one of: {', '.join(field['choices'])}."
    return None


def assess(family, facts):
    found = spec(family)
    issues = []
    for f in found["fields"]:
        value = facts.get(f["key"], "")
        if f["required"] and value == "":
            issues.append({"kind": "missing", "field": f["key"], "message": f"Enter the {f['label'].lower()}."})
        elif f["required"] and value == "?":
            issues.append({"kind": "unknown", "field": f["key"],
                           "message": f"The {f['label'].lower()} is unknown. Provide a verified value."})
    for rule in found.get("rules", []):
        try:
            if Decimal(facts.get(rule["field"], "")) <= Decimal(facts.get(rule["than"], "")):
                issues.append({"kind": "conflict", "field": rule["field"],
                               "message": f"{labels(family)[rule['field']]} must exceed {labels(family)[rule['than']].lower()}."})
        except InvalidOperation:
            pass
    return issues


def longest_short_description(definition):
    """Session 25: the longest short description the template can produce from its allowed values (numbers taken as
    six characters), so an owner sees a too-long format when saving it, not when every imported row fails."""
    longest = {}
    for f in definition.get("fields", []):
        if f.get("access") != "public":
            continue
        longest[f["key"]] = max(f.get("choices") or [], key=len) if f.get("choices") else (
            "123.45" if f["type"] in ("decimal", "integer") else "x" * 12)
    text = definition.get("description", "")
    for key, value in {"label": definition.get("label", ""), **longest}.items():
        text = text.replace("{" + key + "}", value)
    return len(re.sub(r"\s+", " ", text).strip())


def describe(family, facts, version=None):
    found = spec(family, version)
    values = {"label": found["label"], **{f["key"]: facts.get(f["key"], "") for f in found["fields"]
                                          if f["access"] == "public"}}
    text = found["description"]
    for key, value in values.items():
        text = text.replace("{" + key + "}", value if value not in ("?", "N/A") else "")
    text = re.sub(r"\s+", " ", text).strip()
    # Session 17: never truncated silently; assess() reports a short description over the limit.
    return {"short": text, "long": text + "."}
