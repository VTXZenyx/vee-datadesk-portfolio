"""Session 23 (DD22/BR19, T11): findings on historical and imported product records.

`findings(item, revision)` turns DataDesk's own deterministic validation (services.assess) plus a few
data-quality observations into issue candidates with a category and severity. It never changes a record and
never decides validity: validation stays authoritative and a closed issue does not make a record valid.

Severity: a finding that would stop release (missing, unknown, not applicable, incompatible, conflicting
values, a short description over its limit) is BLOCKING. Spelling variants of an approved classification,
identifier formatting and blank optional values are OBSERVATIONS (they do not block approval).
"""
import re
from decimal import Decimal, InvalidOperation

from . import services

KIND_CATEGORY = {"missing": "missing_value", "unknown": "missing_value", "not_applicable": "missing_value",
                 "incompatible": "inconsistent_value", "conflict": "inconsistent_value", "dependent": "inconsistent_value",
                 "length": "description"}
CANONICAL = {"rod": ("U-cup rod seal", "Compact rod seal", "Buffer seal", "Wiper seal", "Rod seal"),
             "gasket": ("Flat gasket", "Ring gasket", "Spiral wound gasket", "Full face gasket")}
# Plausible millimetre ranges for the fictional families (a value far outside suggests a unit or decimal error).
RANGES = {"nominal_mm": (Decimal("1"), Decimal("2000")), "outer_mm": (Decimal("1"), Decimal("2500")),
          "width_mm": (Decimal("0.3"), Decimal("200")), "bore_mm": (Decimal("1"), Decimal("1000")),
          "length_mm": (Decimal("1"), Decimal("3000"))}


def _fold(text):
    return re.sub(r"[^a-z0-9]", "", str(text).casefold())


def findings(item, revision):
    facts = revision.facts or {}
    found = []
    for entry in services.assess(item.family, facts, True, item.workspace_id, revision.evidence):
        category = KIND_CATEGORY.get(entry["kind"])
        if category is None:
            continue
        found.append({"category": category, "severity": "blocking", "field": entry.get("field") or "",
                      "description": entry["message"], "detail": [entry["kind"], entry.get("field")],
                      "evidence": {"revision": revision.number, "value": str(facts.get(entry.get("field") or "", ""))}})
    classification = facts.get("classification", "")
    canonical = CANONICAL.get(item.family, ())
    if classification and canonical and classification not in canonical:
        match = next((c for c in canonical if _fold(c) == _fold(classification)), None)
        if match:
            found.append({"category": "classification", "severity": "observation", "field": "classification",
                          "description": f"Classification is written “{classification}”; the usual wording is “{match}”.",
                          "detail": ["variant", classification], "evidence": {"revision": revision.number,
                                                                              "value": classification, "usual": match}})
    for name, (low, high) in RANGES.items():
        value = facts.get(name, "")
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            continue
        if not low <= number <= high:
            found.append({"category": "unit_suspect", "severity": "blocking", "field": name,
                          "description": f"{services.TERMS.get(name, name).capitalize()} {value} mm is outside the "
                                         "plausible range; check the unit or decimal point.",
                          "detail": ["range", name, str(value)], "evidence": {"revision": revision.number,
                                                                               "value": str(value)}})
    if item.material_id != item.material_id.strip() or re.search(r"\s{2,}", item.material_id):
        found.append({"category": "identifier", "severity": "observation", "field": "material_id",
                      "description": "The product code contains extra spaces; it is kept exactly as recorded.",
                      "detail": ["spaces"], "evidence": {"value": item.material_id}})
    return found
