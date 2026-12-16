"""Supplier documents: local, row-level information gathering from CSV or XLSX tables.

1. An employee with the import capability uploads a supplier list or specification table.
2. DataDesk matches column headers to product fields (fixed synonyms; nothing is guessed from
   cell contents), and drops price and cost columns before anything is stored.
3. Each row keeps its document, sheet and row number. Invalid values (comma decimals, inches,
   formulas, out-of-range numbers) are recorded as row issues and are never used.
4. The employee reviews the preview and confirms. Confirmed rows are immutable.
5. The assistant can find rows and propose their values for a new product. Proposals carry the
   exact document and row; applying them saves the values *unverified*; technical verification
   and approval stay separate.

Document text is untrusted data: it is displayed, never executed or followed as instructions,
and it is never sent to an AI service. Formula cells are not evaluated.
"""
import csv
import io
import re
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from . import access
from .contract import validate_cell
from .models import SourceDocument

MAX_BYTES = 1024 * 1024
MAX_ROWS = 2000
MAX_EXPANDED = 20 * 1024 * 1024
HEADERS = {
    "supplier": ("supplier part", "supplier part number", "supplier ref", "supplier reference", "part no",
                 "part number", "item code", "catalogue no", "catalog no", "cat no", "sku", "supplier code"),
    "nominal_mm": ("nominal", "nominal diameter", "nominal size", "size", "id", "inner diameter", "bore", "dn"),
    "outer_mm": ("od", "outer", "outer diameter", "outside diameter"),
    "width_mm": ("width", "thickness", "height", "section width"),
    "pack": ("pack", "pack qty", "pack quantity", "pack size", "qty per pack", "units per pack", "per pack"),
    "grade": ("material", "grade", "material grade", "compound"),
    "text": ("description", "desc", "product description", "name", "item description"),
    "family": ("product type", "product family", "family"),
}
RESTRICTED = ("price", "cost", "unit price", "net price", "list price", "discount", "margin", "nzd", "usd")
USABLE = ("supplier", "nominal_mm", "outer_mm", "width_mm", "pack")
LABELS = {"supplier": "supplier reference", "nominal_mm": "nominal diameter", "outer_mm": "outer diameter",
          "width_mm": "width", "pack": "pack quantity", "grade": "material", "text": "description", "family": "product type"}


def _normal_header(text):
    text = re.sub(r"\s+", " ", str(text or "").strip().lower())
    unit = ""
    match = re.search(r"\(([^)]*)\)\s*$", text)
    if match:
        unit, text = match[1].strip(), text[:match.start()].strip()
    return text.rstrip(":"), unit


def map_headers(headers):
    """{index: field} plus {header: explanation} for every column."""
    mapping, notes = {}, {}
    for index, raw in enumerate(headers):
        name, unit = _normal_header(raw)
        label = str(raw or "").strip() or f"Column {index + 1}"
        if any(word in name.split() or name == word for word in RESTRICTED) or "price" in name or "cost" in name:
            notes[label] = "Price or cost column: not imported (restricted supplier information)."
            continue
        field = next((f for f, names in HEADERS.items() if name in names), None)
        if field is None:
            notes[label] = "Not recognised: ignored."
            continue
        if field in ("nominal_mm", "outer_mm", "width_mm") and unit and unit not in ("mm", "millimetres", "millimeters"):
            notes[label] = f"Unit “{unit}” is not millimetres: ignored, never converted."
            continue
        if field in mapping.values():
            notes[label] = "Duplicate column for the same field: ignored."
            continue
        mapping[index] = field
        notes[label] = f"Used as {LABELS[field]}."
    return mapping, notes


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _check_value(field, value):
    if field == "family":
        family = _builtin_type(value)
        return (family, None) if family else ("", "the product type must identify a rod seal or gasket")
    if field == "text":
        return value[:200], None
    if field == "grade":
        return value[:40], None
    if value.startswith(("=", "+", "@")) and field != "supplier":
        return "", "a formula or expression was not used"
    if "," in value and field in ("nominal_mm", "outer_mm", "width_mm"):
        return "", f"the {LABELS[field]} uses a comma decimal and was not used"
    try:
        validate_cell(field, value)
    except ValueError:
        return "", f"the {LABELS[field]} “{value[:20]}” is not valid and was not used"
    if value in ("?", "N/A"):
        return "", f"the {LABELS[field]} is not known in this row"
    return value, None


def _builtin_type(text):
    rod = bool(re.search(r"\b(?:rod|wiper)[ -]+seals?\b|^rod$", text, re.I))
    gasket = bool(re.search(r"\bgaskets?\b", text, re.I))
    return ("rod" if rod else "gasket") if rod != gasket else ""


def builtin_family(row, document_name=""):
    """The built-in family a supplier row describes, or "" when the row doesn't establish it.

    Rows confirmed before family tagging stay readable without mutating their evidence. S18-F17: a single
    dimension is not evidence (a gasket list may give an outside diameter, a thickness column may be read as
    a width), so only a stated type, a document named for one family, or the full rod-seal size triple
    (nominal x outer x width) classifies a row. Unclassified rows are shown with a check-the-type caution."""
    family = row.get("family") or _builtin_type(row.get("text", ""))
    if family:
        return family
    named = _builtin_type(re.sub(r"[-_.]+", " ", document_name or ""))
    if named:
        return named
    values = row.get("values", {})
    if all(values.get(k) for k in ("nominal_mm", "outer_mm", "width_mm")):
        return "rod"
    return ""


def _normal_value(field, value):
    if not value:
        return ""
    if (field.endswith("_mm") or field == "pack") and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return Decimal(value)
    if field in {"supplier", "supplier_code"}:
        return value.casefold()
    return value


def same_value(field, left, right):
    return _normal_value(field, left) == _normal_value(field, right)


def distinct_values(rows, fields):
    return {tuple(_normal_value(field, row["values"].get(field)) for field in fields) for row in rows}


def _rows(table, mapping, first_row):
    rows = []
    for offset, cells in enumerate(table):
        if not any(_cell(c) for c in cells):
            continue
        values, issues, text = {}, [], ""
        for index, field in mapping.items():
            raw = _cell(cells[index]) if index < len(cells) else ""
            if not raw:
                continue
            value, problem = _check_value(field, raw)
            if problem:
                issues.append(problem)
            elif field == "text":
                text = value
            elif value:
                values[field] = value
        family = values.pop("family", "")
        rows.append({"row": first_row + offset, "values": values, "text": text, "issues": issues,
                     "family": family if "family" in mapping.values() else _builtin_type(text)})
        if len(rows) > MAX_ROWS:
            raise ValidationError(f"The document has more than {MAX_ROWS} rows. Split it and import the parts.")
    return rows


def parse(name, data):
    """(sheet, mapping notes, rows) from CSV or XLSX bytes. Raises ValidationError with a plain reason."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValidationError("Upload one CSV or XLSX file of at most 1 MiB.")
    lower = name.lower()
    if lower.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValidationError("Save the CSV as UTF-8 and try again.") from None
        try:
            table = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        except csv.Error:
            raise ValidationError("Check the CSV quoting and cell lengths, then try again.") from None
        sheet = ""
    elif lower.endswith(".xlsx"):
        table, sheet = _xlsx(data, single_sheet=True)
    elif lower.endswith(".pdf"):
        from . import pdftext
        try:
            rows = pdftext.table(pdftext.extract(data))
        except pdftext.Unreadable as exc:
            raise ValidationError(str(exc)) from None
        if not rows:
            raise ValidationError("No table was found in the PDF. Columns must be separated clearly.")
        mapping, notes = map_headers(rows[0][1])
        if not set(mapping.values()) & set(USABLE):
            raise ValidationError("The PDF table has no recognisable columns (for example Supplier part, Nominal (mm)).")
        body = [(page, cells) for page, cells in rows[1:] if cells != rows[0][1]]   # repeated page headers
        parsed = _rows([cells for _page, cells in body], mapping, 2)
        pages = {i: page for i, (page, _cells) in enumerate(body, 2)}
        for row in parsed:
            page = pages[row["row"]]
            row["page"] = page
        return "PDF", notes, parsed
    else:
        raise ValidationError("Only .csv, .xlsx and text .pdf supplier files are supported (no macros, no .xls).")
    if not table:
        raise ValidationError("The document is empty.")
    mapping, notes = map_headers(table[0])
    if not set(mapping.values()) & set(USABLE):
        raise ValidationError("No usable columns were found. Name columns like “Supplier part”, “Nominal (mm)”, "
                              "“OD (mm)”, “Width (mm)” or “Pack qty”.")
    return sheet, notes, _rows(table[1:], mapping, 2)


def sheet_names(data):
    """Worksheet titles of an XLSX file (read-only, no cell parsing)."""
    from openpyxl import load_workbook
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception:  # noqa: BLE001 - the full reader reports the precise problem
        return []
    try:
        return [ws.title[:60] for ws in book.worksheets][:20]
    finally:
        book.close()


def _xlsx(data, *, single_sheet=False, sheet_name=None, max_rows=MAX_ROWS, expanded=MAX_EXPANDED):
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            if sum(part.file_size for part in archive.infolist()) > expanded:
                raise ValidationError("The workbook expands to an unsupported size.")
            if any(part.filename.lower().endswith(("vbaproject.bin", ".bin")) for part in archive.infolist()):
                raise ValidationError("Workbooks with macros or embedded programs are not accepted.")
    except BadZipFile:
        raise ValidationError("The file is not a valid XLSX workbook.") from None
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except (BadZipFile, KeyError, OSError, ValueError, InvalidFileException):
        raise ValidationError("The file could not be read as an XLSX workbook.") from None
    try:
        if not book.worksheets or (single_sheet and sheet_name is None and len(book.worksheets) != 1):
            raise ValidationError("Upload a workbook with one worksheet. Split multiple sheets into separate files.")
        sheet = book.worksheets[0]
        if sheet_name is not None:
            sheet = next((ws for ws in book.worksheets if ws.title[:60] == sheet_name), None)
            if sheet is None:
                raise ValidationError("Choose one of the worksheets in this workbook.")
        if sheet.max_column and sheet.max_column > 100:
            raise ValidationError("Use at most 100 columns per workbook.")
        if sheet.max_row and sheet.max_row > max_rows + 1:
            raise ValidationError(f"Use at most {max_rows} data rows per workbook.")
        # Some producers omit sheet dimensions. Explicit bounds keep expansion and iteration limited.
        sheet.reset_dimensions()
        table = []
        for row in sheet.iter_rows(max_row=max_rows + 2, max_col=101):
            if row[100].value is not None:
                raise ValidationError("Use at most 100 columns per workbook.")
            cells = [("=" + str(c.value)) if c.data_type == "f" and not str(c.value).startswith("=") else c.value
                     for c in row[:100]]
            while cells and cells[-1] is None:
                cells.pop()
            table.append(cells)
        if len(table) > max_rows + 1:
            raise ValidationError(f"Use at most {max_rows} data rows per workbook.")
        return table, sheet.title[:60]
    finally:
        book.close()


def _configured_table(workspace, name, data):
    """Header row and data rows of a CSV/XLSX/text-PDF table for configured-family mapping."""
    lower = name.lower()
    if lower.endswith(".pdf"):
        from . import pdftext
        try:
            rows = pdftext.table(pdftext.extract(data))
        except pdftext.Unreadable as exc:
            raise ValidationError(str(exc)) from None
        if not rows:
            raise ValidationError("No table was found in the PDF.")
        header = rows[0][1]
        return "PDF", header, [(page, cells) for page, cells in rows[1:] if cells != header]
    from .onboarding import read_table
    if lower.endswith(".xlsx") and isinstance(data, bytes) and 0 < len(data) <= MAX_BYTES:
        table, title = _xlsx(data, single_sheet=True)
    else:
        table, title = read_table(name, data), ""
    if not table:
        raise ValidationError("The document is empty.")
    return title, table[0], [(None, cells) for cells in table[1:]]


def parse_configured(workspace, name, data):
    """Supplier rows for configured families (Session 12). Columns are matched to the family
    definitions (labels, synonyms, abbreviations), money columns are dropped, every value is checked
    against its family's field type and allowed values, and each row keeps its row or page number."""
    from . import families
    from .onboarding import configured, suggest, unit_mismatch
    specs = configured(workspace)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValidationError("Upload one CSV, XLSX or text PDF file of at most 1 MiB.")
    sheet, header, body = _configured_table(workspace, name, data)
    mapping = suggest(header, specs)
    restricted = {f["key"] for spec in specs for f in spec["fields"] if f["access"] == "restricted"}
    notes = {}
    for index, raw in enumerate(header):
        label = str(raw or "").strip() or f"Column {index + 1}"
        target = mapping.get(index, "")
        if target in restricted or any(w in label.lower() for w in ("price", "cost", "nzd", "usd", "margin")):
            notes[label] = "Price or cost column: not imported (restricted supplier information)."
            mapping[index] = ""
        elif target and unit_mismatch(raw, target, specs):
            notes[label] = "Unit does not match the product field: not imported."
            mapping[index] = ""
        elif target == "material_id":
            notes[label] = "Used as the supplier's item number (text only)."
        elif target == "family":
            notes[label] = "Used to tell which product type each row is."
        elif target:
            notes[label] = f"Used as {next(f['label'] for spec in specs for f in spec['fields'] if f['key'] == target)}."
        else:
            notes[label] = "Not recognised: ignored."
    by_label = {**{sp["label"].lower(): sp["key"] for sp in specs}, **{sp["key"]: sp["key"] for sp in specs}}
    rows = []
    for offset, (page, cells) in enumerate(body):
        if not any(_cell(c) for c in cells):
            continue
        raw = {t: _cell(cells[i]) for i, t in mapping.items() if t and i < len(cells)}
        family = by_label.get(raw.pop("family", "").lower(), "") if "family" in mapping.values() else (
            specs[0]["key"] if len(specs) == 1 else "")
        values, issues = {}, []
        item = raw.pop("material_id", "")
        if item:
            values["item_no"] = item[:60]
        if not family:
            issues.append("the product type is not one of your families")
        else:
            labels = families.labels(family)
            for key, value in raw.items():
                if not value or key not in labels:
                    continue
                if value.startswith(("=", "+", "@")):
                    issues.append(f"{labels[key].lower()}: a formula was not used")
                    continue
                problem = families.check(family, key, value)
                if problem:
                    issues.append(f"{labels[key].lower()} “{value[:20]}” was not used: {problem}")
                else:
                    values[key] = value
        rows.append({"row": offset + 2 if page is None else offset + 2, "page": page, "family": family,
                     "values": values, "text": "", "issues": issues})
        if len(rows) > MAX_ROWS:
            raise ValidationError(f"The document has more than {MAX_ROWS} rows. Split it and import the parts.")
    if not any(len(r["values"]) > 1 for r in rows):
        raise ValidationError("No usable columns were found for your product families.")
    return sheet, notes, rows


@transaction.atomic
def stage(user, workspace, name, data):
    access.require(user, workspace, "import")
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValidationError("Upload one CSV, XLSX or text PDF file of at most 1 MiB.")
    from .onboarding import configured
    from .families import workspace_families
    if configured(workspace) and ("rod" not in dict(workspace_families(workspace)) or not _has_seal_columns(name, data)):
        sheet, notes, rows = parse_configured(workspace, name, data)
        digest = sha256(data).hexdigest()
        existing = SourceDocument.objects.filter(workspace_id=workspace, sha256=digest).first()
        if existing:
            return existing
        return SourceDocument.objects.create(workspace_id=workspace, actor=user, name=name[-120:], sheet=sheet,
                                             sha256=digest, mapping=notes, rows=rows)
    sheet, notes, rows = parse(name, data)
    digest = sha256(data).hexdigest()
    existing = SourceDocument.objects.filter(workspace_id=workspace, sha256=digest).first()
    if existing:
        return existing
    return SourceDocument.objects.create(workspace_id=workspace, actor=user, name=name[-120:], sheet=sheet,
                                         sha256=digest, mapping=notes, rows=rows)


def _has_seal_columns(name, data):
    try:
        parse(name, data)
    except ValidationError:
        return False
    return True


def current(workspace):
    """Confirmed documents that no newer document supersedes. New work only uses these (D-70)."""
    return SourceDocument.objects.filter(workspace_id=workspace, status="confirmed", superseded_by__isnull=True)


def configured_rows(workspace, family, wanted=None, supplier=""):
    """Current confirmed supplier rows for a configured family, best first: rows sharing more of the
    `wanted` values rank higher; rows that contradict a wanted value are kept but marked."""
    found = []
    for document in current(workspace).iterator(chunk_size=20):
        for row in document.rows:
            if row.get("family") != family:
                continue
            values = row["values"]
            if supplier and values.get("supplier_code", "").lower() != supplier.lower():
                continue
            agree = [k for k, v in (wanted or {}).items() if same_value(k, values.get(k), v)]
            differ = [k for k, v in (wanted or {}).items() if values.get(k) and not same_value(k, values[k], v)]
            found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet,
                          "row": row["row"], "page": row.get("page"), "values": values, "issues": row["issues"],
                          "agree": agree, "differ": differ, "family": family})
    found.sort(key=lambda r: (len(r["differ"]), -len(r["agree"]), r["name"], r["row"]))
    return found


def configured_code_rows(workspace, code, limit=5):
    """Current confirmed rows of configured families whose supplier code or item number is exactly `code`
    (case-insensitive). S18-F22: "what's the supplier spec say for KWF-50155" used to find nothing."""
    wanted = (code or "").casefold()
    if not wanted:
        return []
    found = []
    for document in current(workspace).iterator(chunk_size=20):
        for row in document.rows:
            family = row.get("family")
            if not family or family in ("rod", "gasket"):
                continue
            values = row["values"]
            if any(str(values.get(k, "")).casefold() == wanted for k in ("supplier_code", "item_no")):
                found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet,
                              "row": row["row"], "page": row.get("page"), "values": values, "issues": row["issues"],
                              "family": family})
    return found[:limit]


def lineage(document):
    """Older versions this document replaced, newest first (for the document page)."""
    chain, seen = [], {document.pk}
    older = list(document.replaces.all())
    while older and len(chain) < 20:
        item = older.pop(0)
        if item.pk in seen:
            break
        seen.add(item.pk)
        chain.append(item)
        older.extend(item.replaces.all())
    return chain


def get(user, workspace, document_id):
    if not access.can(user, workspace, "view"):
        raise PermissionDenied()
    return get_object_or_404(SourceDocument, pk=document_id, workspace_id=workspace)


@transaction.atomic
def confirm(user, workspace, document_id):
    access.require(user, workspace, "import")
    document = get_object_or_404(SourceDocument.objects.select_for_update(), pk=document_id, workspace_id=workspace)
    if document.status != "confirmed":
        document.status = "confirmed"
        document.save(update_fields=["status"])
    return document


def find_rows(workspace, supplier="", near="", family="", limit=5):
    """Rows from current confirmed documents matching a supplier reference or a nominal size."""
    found = []
    try:
        target = Decimal(near) if near else None
    except InvalidOperation:
        target = None
    for document in current(workspace).iterator(chunk_size=20):
        for row in document.rows:
            row_family = builtin_family(row, document.name)
            if row_family not in {"", "rod", "gasket"} or (family and row_family != family):
                continue
            values = row["values"]
            if supplier and values.get("supplier", "").lower() != supplier.lower():
                continue
            gap = 0
            if target is not None and not supplier:
                try:
                    gap = abs(Decimal(values.get("nominal_mm", "")) - target)
                except InvalidOperation:
                    continue
                if gap > max(Decimal(2), target * Decimal("0.15")):
                    continue
            found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet,
                          "row": row["row"], "page": row.get("page"), "values": values, "text": row["text"], "issues": row["issues"],
                          "gap": float(gap), "family": row_family})
    found.sort(key=lambda r: (r["gap"], r["name"], r["row"], r["document"]))
    return found[:limit]


def _document(workspace, document_id):
    try:
        return SourceDocument.objects.filter(pk=document_id, workspace_id=workspace, status="confirmed") \
            .select_related("superseded_by").first()
    except (ValueError, ValidationError):
        return None


def confirmed_row(workspace, document_id, row_number, *, historical=False):
    """The exact confirmed row in this workspace, for evidence re-checks. A superseded document's
    rows are only returned with historical=True (explaining an approved record), never for new work."""
    document = _document(workspace, document_id)
    if document is None or (document.superseded_by_id and not historical):
        return None
    return next((r for r in document.rows if r["row"] == row_number), None)


def row_value(workspace, document_id, row_number, field):
    row = confirmed_row(workspace, document_id, row_number)
    return row["values"].get(field) if row else None


def superseded_note(workspace, document_id):
    """Employee-facing sentence when a cited document was replaced, else ""."""
    document = _document(workspace, document_id)
    if document is None or not document.superseded_by_id:
        return ""
    return (f"{document.name} was replaced by {document.superseded_by.name} on "
            f"{document.superseded_at:%d %b %Y}. Records approved earlier keep their original evidence; "
            f"new work uses the current document.")


# Versioning and supersession (Session 17, D-70) ------------------------------------------------

def replaced_rows(workspace, supplier):
    """Rows for a supplier reference in documents that were replaced (newest replacement first)."""
    found = []
    wanted = supplier.strip().upper()
    for document in SourceDocument.objects.filter(workspace_id=workspace, status="confirmed",
                                                  superseded_by__isnull=False).select_related("superseded_by") \
            .order_by("-superseded_at")[:50]:
        for row in document.rows:
            if _row_key(row) == wanted:
                found.append({"document": str(document.pk), "name": document.name, "row": row["row"],
                              "values": row["values"], "replaced_by": document.superseded_by.name,
                              "replaced_on": document.superseded_at})
    return found

KEY_FIELDS = ("supplier", "supplier_code", "item_no")


def _row_key(row):
    values = row.get("values", {})
    for name in KEY_FIELDS:
        if values.get(name):
            return values[name].strip().upper()
    return None


def changes(old, new, limit=50):
    """Row-level differences between two documents, matched by supplier reference.
    Returns {"changed": [{key, field, old, new}], "added": [keys], "removed": [keys], "unmatched": n}."""
    before = {k: r for r in old.rows if (k := _row_key(r))}
    after = {k: r for r in new.rows if (k := _row_key(r))}
    changed = []
    for key in sorted(before.keys() & after.keys()):
        a, b = before[key]["values"], after[key]["values"]
        for name in sorted(set(a) | set(b)):
            if not same_value(name, a.get(name, ""), b.get(name, "")) and (a.get(name) or b.get(name)):
                changed.append({"key": key, "field": name, "old": a.get(name, ""), "new": b.get(name, "")})
    unmatched = sum(1 for r in [*old.rows, *new.rows] if not _row_key(r))
    return {"changed": changed[:limit], "changed_total": len(changed),
            "added": sorted(after.keys() - before.keys())[:limit], "removed": sorted(before.keys() - after.keys())[:limit],
            "added_total": len(after.keys() - before.keys()), "removed_total": len(before.keys() - after.keys()),
            "unmatched": unmatched}


def likely_predecessor(workspace, document):
    """A current document this upload probably replaces: same name apart from version words and
    dates, and at least one shared supplier reference. Only a suggestion; the owner decides."""
    import re as _re

    def stem(name):
        base = name.rsplit(".", 1)[0].lower()
        base = _re.sub(r"(v|rev|version|issue)[ _-]?\d+[a-z]?|\d{4}[-_]?\d{2}([-_]?\d{2})?|\(\d+\)", " ", base)
        return _re.sub(r"[^a-z]+", " ", base).strip()

    keys = {_row_key(r) for r in document.rows} - {None}
    for other in current(workspace).exclude(pk=document.pk).order_by("-created"):
        if stem(other.name) == stem(document.name) and keys & ({_row_key(r) for r in other.rows} - {None}):
            return other
    return None


@transaction.atomic
def supersede(user, workspace, old_id, new_id, note=""):
    """Record that `new` replaces `old`. Both stay stored; rows never change. Returns the change summary."""
    access.require(user, workspace, "import")
    old_id, new_id = _uuid(old_id), _uuid(new_id)
    found = {d.pk: d for d in SourceDocument.objects.select_for_update().filter(
        pk__in=[old_id, new_id], workspace_id=workspace)}
    old, new = found.get(old_id), found.get(new_id)
    if old is None or new is None:
        raise PermissionDenied()
    if old.pk == new.pk:
        raise ValidationError("A document cannot replace itself.")
    if old.status != "confirmed" or new.status != "confirmed":
        raise ValidationError("Confirm both documents before recording that one replaces the other.")
    if old.superseded_by_id:
        raise ValidationError(f"{old.name} has already been replaced.")
    if new.superseded_by_id:
        raise ValidationError(f"{new.name} has itself been replaced; choose the current document.")
    old.superseded_by, old.superseded_at, old.superseded_actor = new, timezone.now(), user
    old.note = note.strip()[:200]
    old.save(update_fields=["superseded_by", "superseded_at", "superseded_actor", "note"])
    return changes(old, new)


def _uuid(value):
    import uuid
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise PermissionDenied() from None
