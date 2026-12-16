"""Owner onboarding: import an existing catalogue in the business's own column layout (Session 09).

upload -> suggested column mapping (header names and configured synonyms; nothing guessed from
cell contents) -> preview with row errors, unknown families, in-file duplicates and existing codes
-> owner adjusts the mapping if needed -> confirm. Valid rows become *historical* records (imported,
unverified) with batch and row provenance. Existing products are never overwritten. Files are parsed
locally; nothing is sent to an AI service. Built-in seal/gasket workbooks keep the products-v1 importer.
"""
import re
from hashlib import sha256
from json import dumps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

from . import access, families, services
from .contract import validate_cell
from .models import Audit, ImportBatch, Item, Revision, Workspace
from .sources import MAX_BYTES, MAX_ROWS, _cell, _normal_header

PROFILE = "onboarding-v1"
CODE_NAMES = ("item no", "item number", "item code", "product code", "code", "sku", "part no", "part number",
              "material id", "material identifier")
FAMILY_NAMES = ("product type", "type", "family", "category", "product family")


def configured(workspace):
    return Workspace.objects.get(pk=workspace).policy.get("families", [])


# Session 17: catalogue imports accept larger files than supplier documents (T01 targets 10,000 rows).
IMPORT_BYTES = 5 * 1024 * 1024
IMPORT_ROWS = 10_000


def choose_sheet(data):
    """For a multi-sheet workbook: the worksheet whose first row looks most like a catalogue header."""
    from .sources import _xlsx, sheet_names
    names = sheet_names(data)
    if len(names) < 2:
        return None, names
    best, score = names[0], -1
    for name in names:
        try:
            table, _ = _xlsx(data, sheet_name=name, max_rows=IMPORT_ROWS, expanded=IMPORT_BYTES * 20)
        except ValidationError:
            continue
        header = " ".join(" ".join(_norm(h)) for h in (table[0] if table else []))
        found = sum(word in header for word in ("code", "item", "sku", "part", "description", "material", "size",
                                                "thread", "length", "bore", "type"))
        found += min(len(table), 50) / 100
        if found > score:
            best, score = name, found
    return best, names


def read_table(name, data, sheet=None):
    if not isinstance(data, bytes) or not 0 < len(data) <= IMPORT_BYTES:
        raise ValidationError("Upload one CSV or XLSX file of at most 5 MiB.")
    if name.lower().endswith(".csv"):
        import csv
        import io

        try:
            table = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True))
        except UnicodeDecodeError:
            raise ValidationError("Save the CSV as UTF-8 and try again.") from None
        except csv.Error:
            raise ValidationError("The CSV has an invalid or oversized cell. Check its quoting and try again.") from None
    elif name.lower().endswith(".xlsx"):
        from .sources import _xlsx
        table, _sheet = _xlsx(data, single_sheet=True, sheet_name=sheet, max_rows=IMPORT_ROWS,
                              expanded=IMPORT_BYTES * 20)
    else:
        raise ValidationError("Only .csv and .xlsx files are supported.")
    if len(table) > IMPORT_ROWS + 1:
        raise ValidationError(f"Use at most {IMPORT_ROWS} data rows per file. Split the workbook and try again.")
    if any(len(row) > 100 for row in table):
        raise ValidationError("Use at most 100 columns per file.")
    return table


ABBREVIATIONS = {"matl": "material", "mat": "material", "len": "length", "lg": "length", "qty": "quantity",
                 "dia": "diameter", "thk": "thickness", "fin": "finish", "ref": "code", "no": "number", "vendor": "supplier"}


def _norm(text):
    words = re.sub(r"\s*\(.*?\)\s*|[^a-z0-9 ]", " ", str(text or "").lower()).split()
    return [ABBREVIATIONS.get(w, w) for w in words]


def suggest(headers, specs):
    """{column index: target} where target is material_id, family, a field key, or ''."""
    targets = {}
    for f in (f for spec in specs for f in spec["fields"]):
        for name in [f["key"].replace("_mm", "").replace("_", " "), f["label"].lower(), *f["synonyms"]]:
            targets.setdefault(" ".join(_norm(name)), f["key"])
    mapping, used = {}, set()
    money = {"cost", "price", "prices", "nzd", "usd", "margin", "discount", "rrp", "sell", "buy"}
    restricted = next((f["key"] for spec in specs for f in spec["fields"] if f["access"] == "restricted"
                       and f["type"] == "decimal"), "")
    for index, header in enumerate(headers):
        name = " ".join(_norm(header))
        first = name.split()[0] if name else ""
        words = set(name.split())
        if words & {"tolerance", "tol", "min", "max", "minimum", "maximum", "notes", "comment", "comments"}:
            # A tolerance or limit column is not the value itself (review M6).
            mapping[index] = ""
            continue
        if words & money:
            # Money goes only to a restricted cost field, never to an internal or public one (review M6).
            target = restricted if restricted and restricted not in used else ""
            used.add(target)
            mapping[index] = target
            continue
        target = ("material_id" if name in CODE_NAMES or " ".join(_norm(header)) in ("item number", "item code")
                  else "family" if name in FAMILY_NAMES
                  else targets.get(name)
                  or next((t for n, t in targets.items() if n and n.split()[0] == name), "")
                  or targets.get(name.split()[-1] if name else "")          # Session 27.1: "Thread pitch" is a pitch, not a thread
                  or next((t for n, t in targets.items() if n and first and n.split()[0] == first), ""))
        if target in used:
            target = ""
        used.add(target)
        mapping[index] = target
    return mapping


MEASUREMENT_UNITS = {"mm", "cm", "m", "in", "inch", "inches", "ft", "feet", "mil", "mils",
                     "millimetres", "millimeters", "centimetres", "centimeters"}


def unit_mismatch(header, target, specs):
    name, unit = _normal_header(header)
    if not unit:
        last = name.split()[-1] if name else ""
        unit = last if last in MEASUREMENT_UNITS else ""
    if not unit:
        return False
    fields = [f for spec in specs for f in spec["fields"] if f["key"] == target]
    if target in {"material_id", "family"}:
        return unit in MEASUREMENT_UNITS
    if not any(f["type"] in ("decimal", "integer") for f in fields):
        return unit in MEASUREMENT_UNITS
    if unit in {"mm", "millimetres", "millimeters"}:
        return any(families.field_unit(f) != "mm" for f in fields)
    return unit in MEASUREMENT_UNITS or any(families.field_unit(f) == "mm" for f in fields)


def mapping_versions(specs):
    return {spec["key"]: spec["version"] for spec in specs}


def mapping_profiles(workspace):
    """A confirmed batch preserves its owner-checked mapping, source and schema versions."""
    return ImportBatch.objects.filter(workspace_id=workspace, profile_version=PROFILE,
                                      status="confirmed", mapping__has_key="families").defer("original", "rows")


def _check_mapping(headers, mapping, specs):
    targets = {"material_id", "family"} | {f["key"] for spec in specs for f in spec["fields"]}
    assigned = [field for field in mapping.values() if field]
    if (any(key not in range(len(headers)) for key in mapping) or set(assigned) - targets
            or len(assigned) != len(set(assigned))):
        raise ValidationError("Map each product field to at most one recognised column.")
    if "material_id" not in assigned:
        raise ValidationError("Choose which column holds the product code.")
    for index, field in mapping.items():
        if field and unit_mismatch(headers[index], field, specs):
            raise ValidationError(f"The unit in “{headers[index]}” does not match the selected field. "
                                  "Ignore the column or upload converted values with an accurate heading.")


def suggest_family(mapping, specs):
    """Session 27.1: a list of bolts rarely has a "type" column. The one family whose details the columns describe best; "" when two
    fit equally, so the owner chooses."""
    found = {field for field in mapping.values() if field} - {"material_id", "family"}
    scores = sorted(((len(found & {f["key"] for f in s["fields"]}), s["key"]) for s in specs), reverse=True)
    return scores[0][1] if scores and scores[0][0] and (len(scores) == 1 or scores[0][0] > scores[1][0]) else ""


def preview(workspace, table, mapping, every=""):
    specs = {s["key"]: s for s in configured(workspace)}
    by_label = {**{s["label"].lower(): k for k, s in specs.items()}, **{k: k for k in specs}}
    existing = set(Item.objects.filter(workspace_id=workspace).values_list("material_id", flat=True))
    seen, rows = set(), []
    code_column = next((index for index, field in mapping.items() if field == "material_id"), None)
    for number, cells in enumerate(table[1:], 2):
        if not any(_cell(c) for c in cells):
            continue
        values = {target: _cell(cells[i]) if i < len(cells) else "" for i, target in mapping.items() if target}
        code, errors = values.pop("material_id", ""), []
        family = by_label.get(values.pop("family", "").lower(), "") if "family" in mapping.values() else (
            next(iter(specs)) if len(specs) == 1 else every if every in specs else "")
        try:
            if not code:
                errors.append("No product code.")
            else:
                validate_cell("material_id", code)
        except ValueError as exc:
            errors.append(str(exc).replace("material_id: ", "Product code: "))
        raw_code = cells[code_column] if code_column is not None and code_column < len(cells) else None
        if code and (not isinstance(raw_code, str) or raw_code != code or code.startswith("=")):
            errors.append("Supply the exact product code as literal text without surrounding spaces.")
        if code in existing:
            errors.append("Already in the catalogue: skipped, nothing is overwritten.")
        elif code in seen:
            errors.append("Repeated in this file: only the first row is imported.")
        seen.add(code)
        if not family:
            errors.append("Unknown product type." if "family" in mapping.values() else "Choose above which product type these rows are.")
        else:
            allowed = set(families.field_keys(family))
            for key, value in list(values.items()):
                if key not in allowed:
                    values.pop(key)
                    continue
                problem = ("Use a literal value, not a formula." if value.startswith("=")
                           else families.check(family, key, value))
                if problem:
                    errors.append(f"{families.labels(family)[key]} “{value[:40]}”: {problem[0].lower() + problem[1:]}")
        warnings = [f"{families.labels(family)[k]} is empty; the record will be incomplete."
                    for k in families.required(family) if family and not values.get(k)] if family else []
        rows.append({"row": number, "code": code, "family": family, "values": values, "errors": errors,
                     "warnings": warnings})
    return rows


def description_column(headers, mapping):
    """An unmapped column holding the business's existing product descriptions, if any."""
    for index, header in enumerate(headers):
        words = _norm(header)
        if not mapping.get(index) and ("description" in words or "desc" in words):
            return index
    return None


def description_conventions(table, headers, mapping, rows):
    """Session 17 (D-71): the description format the business already uses, inferred per family
    from the workbook's own description column and the same rows' mapped values."""
    from . import learning
    column = description_column(headers, {int(k): v for k, v in mapping.items()})
    if column is None:
        return []
    by_family = {}
    for row in rows:
        if row["errors"] or not row["family"]:
            continue
        cells = table[row["row"] - 1]
        text = _cell(cells[column]) if column < len(cells) else ""
        public = families.field_keys(row["family"], ("public",))
        by_family.setdefault(row["family"], []).append(
            {"code": row["code"], "text": text, "facts": {k: v for k, v in row["values"].items() if k in public}})
    found = []
    for family, items in by_family.items():
        result = learning.description_template(items, family, families.field_keys(family, ("public",)))
        if result:
            template, support, total, examples = result
            found.append({"family": family, "label": learning.family_label(family), "template": template,
                          "support": support, "total": total, "column": headers[column],
                          "examples": [{"code": e["code"], "text": e["text"]} for e in examples]})
    return found


def apply_profile(profile, headers):
    """Re-use a confirmed mapping on a workbook whose columns may have moved or been renamed slightly.
    Columns are matched by normalised header text, never by position alone. Returns (mapping, drift)."""
    old_headers = profile.mapping["headers"]
    old_columns = {int(index): key for index, key in profile.mapping["columns"].items()}
    by_name, repeated = {}, set()
    for index, header in enumerate(headers):
        name = " ".join(_norm(header))
        if name in by_name:
            repeated.add(name)
        by_name.setdefault(name, index)
    mapping, missing = {index: "" for index in range(len(headers))}, []
    for index, key in old_columns.items():
        if not key:
            continue
        header = old_headers[index] if index < len(old_headers) else ""
        found = by_name.get(" ".join(_norm(header)))
        if " ".join(_norm(header)) in repeated:
            # S18-F15: two columns now carry the saved heading. Picking one would be a guess.
            raise ValidationError(f"Two columns in this workbook are called “{header}”. Upload without the saved "
                                  "mapping and choose the columns again.")
        if found is None:
            missing.append({"header": header, "field": key})
            continue
        if _normal_header(headers[found])[1] != _normal_header(header)[1]:
            # Same heading, different unit: never reinterpret values (review M6 / Session 14 rule).
            raise ValidationError(f"The unit in “{headers[found]}” changed from the saved mapping (“{header}”). "
                                  "Upload without the saved mapping and check the values.")
        if not mapping[found]:
            mapping[found] = key
    old_names = {" ".join(_norm(h)) for h in old_headers}
    added = [h for h in headers if " ".join(_norm(h)) not in old_names]
    moved = [h for index, h in enumerate(headers) if index < len(old_headers) and old_headers[index] != h
             and " ".join(_norm(h)) in old_names]
    drift = {"missing": missing, "added": added, "moved": moved, "exact": not (missing or added or moved)
             and old_headers == headers}
    return mapping, drift


@transaction.atomic
def stage(user, workspace, name, data, mapping=None, *, profile_id=None, sheet=None, every=None):
    access.require(user, workspace, "manage")
    sheets = []
    if name.lower().endswith(".xlsx") and sheet is None:
        sheet, sheets = choose_sheet(data)
    elif name.lower().endswith(".xlsx"):
        from .sources import sheet_names
        sheets = sheet_names(data)
    table = read_table(name, data, sheet)
    if len(table) < 2:
        raise ValidationError("The file has no data rows.")
    specs = configured(workspace)
    if not specs:
        raise ValidationError("Set up the product families first.")
    headers = [str(h) for h in table[0]]
    versions = mapping_versions(specs)
    drift = None
    if profile_id:
        profile = get_object_or_404(mapping_profiles(workspace), pk=profile_id)
        if profile.mapping["families"] != versions:
            raise ValidationError("The product families changed. Upload without the saved mapping and review it again.")
        mapping, drift = apply_profile(profile, headers)
        every = profile.mapping.get("every", "") if every is None else every
        if not any(key == "material_id" for key in mapping.values()):
            raise ValidationError("The product code column of the saved mapping is missing from this workbook. "
                                  "Upload without the saved mapping and choose the columns again.")
    if mapping is None:
        mapping = suggest(headers, specs)
        mapping = {index: key if not unit_mismatch(headers[index], key, specs) else ""
                   for index, key in mapping.items()}
    _check_mapping(headers, mapping, specs)
    if "family" in mapping.values() or len(specs) == 1:
        every = ""
    elif every is None:
        every = suggest_family(mapping, specs)
    elif every and every not in versions:
        raise ValidationError("Choose a product type of this business.")
    rows = preview(workspace, table, mapping, every)
    conventions = description_conventions(table, headers, mapping, rows)
    digest = sha256(data + dumps({"columns": mapping, "families": versions, "sheet": sheet, **({"every": every} if every else {})},
                                 sort_keys=True).encode()).hexdigest()
    batch = ImportBatch.objects.filter(workspace_id=workspace, sha256=digest, profile_version=PROFILE).first()
    if batch:
        return batch
    return ImportBatch.objects.create(workspace_id=workspace, actor=user, original=data, rows=rows, sha256=digest,
                                      profile_version=PROFILE,
                                      mapping={"headers": headers, "columns": mapping, "families": versions,
                                               "reused_from": str(profile_id) if profile_id else "", "every": every,
                                               "name": name[-120:], "conventions": conventions,
                                               "sheet": sheet or "", "sheets": sheets, "drift": drift})


@transaction.atomic
def confirm(user, workspace, batch_id):
    access.require(user, workspace, "manage")
    batch = get_object_or_404(ImportBatch.objects.select_for_update(), pk=batch_id, workspace_id=workspace,
                              profile_version=PROFILE)
    if batch.status == "confirmed":
        return 0
    Workspace.objects.select_for_update().get(pk=workspace)
    if batch.mapping.get("families") != mapping_versions(configured(workspace)):
        raise ValidationError("The product families changed after preview. Preview this workbook again before confirming.")
    existing = set(Item.objects.filter(workspace_id=workspace).values_list("material_id", flat=True))
    created = 0
    for row in batch.rows:
        if row["errors"] or row["code"] in existing:
            continue
        try:
            item = services._insert(workspace, row["code"], row["family"], status="historical")
        except ValidationError:
            if Item.objects.filter(workspace_id=workspace, material_id=row["code"]).exists():
                continue
            raise
        facts = dict(row["values"])
        Revision.objects.create(item=item, number=1, schema_version=services.SCHEMA, actor=user, facts=facts,
                                evidence={k: {"source": "workbook", "batch": str(batch.pk), "row": row["row"]}
                                          for k in facts},
                                verified=False, issues=services._issues(item.family, facts, False, workspace))
        Audit.objects.create(item=item, actor=user, number=1, kind="imported")
        existing.add(row["code"])
        created += 1
    batch.status = "confirmed"
    batch.save(update_fields=["status"])
    return created
