"""Bounded data-only OOXML intake and fresh, literal-text XLSX output."""
from io import BytesIO
from zlib import error as CompressionError
import re
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as SafeXML
from defusedxml.common import DefusedXmlException
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException, IllegalCharacterError

from .contract import (
    DIMENSION_FIELDS, HEADERS, INTERNAL_DESCRIPTION, PUBLIC_DESCRIPTIONS, PUBLIC_FIELDS,
    validate_cell,
)

MAX_BYTES = 2 * 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024
MAX_ROWS = 500
_MAX_ENTRIES = 16
_MAX_NODES = 80000
_MAX_DEPTH = 24
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
_FILES = {
    "[Content_Types].xml", "_rels/.rels", "docProps/app.xml", "docProps/core.xml",
    "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/worksheets/sheet1.xml",
    "xl/styles.xml", "xl/theme/theme1.xml", "xl/sharedStrings.xml",
}
_PART_TARGETS = {
    "_rels/.rels": {
        _DOC_REL + "officeDocument": "xl/workbook.xml",
        _PACKAGE_REL: "docProps/core.xml",
        _DOC_REL + "extended-properties": "docProps/app.xml",
    },
    "xl/_rels/workbook.xml.rels": {
        _DOC_REL + "worksheet": "xl/worksheets/sheet1.xml", _DOC_REL + "styles": "xl/styles.xml",
        _DOC_REL + "theme": "xl/theme/theme1.xml", _DOC_REL + "sharedStrings": "xl/sharedStrings.xml",
    },
}
_WORKBOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
# Keep the preflight and the downstream worksheet iterator on the same tree.
_CHILDREN = {
    "worksheet": ("sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData", "pageMargins"),
    "sheetPr": ("outlinePr", "pageSetUpPr"),
    "sheetViews": ("sheetView",), "sheetView": ("selection",), "cols": ("col",),
    "sheetData": ("row",), "row": ("c",), "c": ("v", "is"), "is": ("t",),
}
_SHEET_CHILDREN = {_MAIN + key: {_MAIN + child for child in children}
                   for key, children in _CHILDREN.items()}
_OUTPUT_PROFILES = (
    HEADERS, PUBLIC_FIELDS, (*PUBLIC_FIELDS, *PUBLIC_DESCRIPTIONS),
    (*HEADERS, *PUBLIC_DESCRIPTIONS, INTERNAL_DESCRIPTION),
)
_COORD = re.compile(r"([A-M])([1-9][0-9]{0,2})\Z")


class WorkbookValidationError(ValueError):
    """An application-authored diagnostic that is safe to show to the uploading user."""


def _check_xml(raw):
    parser = SafeXML.iterparse(BytesIO(raw), events=("start", "end"), forbid_dtd=True)
    depth = count = 0
    for event, element in parser:
        if event == "start":
            depth += 1
            count += 1
            if depth > _MAX_DEPTH or count > _MAX_NODES or len(element.attrib) > 64:
                raise WorkbookValidationError("XML structure exceeds the workbook profile.")
        else:
            depth -= 1
    return parser.root


def _relationships(root, name, names):
    allowed = _PART_TARGETS[name]
    seen = set()
    ids = set()
    for edge in root:
        kind = edge.get("Type")
        target = edge.get("Target", "")
        if name.startswith("xl/") and not target.startswith("/"):
            target = "xl/" + target
        target = target.removeprefix("/")
        if (edge.tag != _REL + "Relationship" or edge.get("TargetMode", "Internal") != "Internal"
                or allowed.get(kind) != target or target not in names
                or target in seen or edge.get("Id") in ids):
            raise WorkbookValidationError("Workbook contains an unsupported relationship.")
        seen.add(target)
        ids.add(edge.get("Id"))
    required = "xl/workbook.xml" if name == "_rels/.rels" else "xl/worksheets/sheet1.xml"
    if required not in seen:
        raise WorkbookValidationError("Workbook relationship is missing.")


def _plain_text(container):
    return (
        len(container) == 1 and container[0].tag == _MAIN + "t"
        and not len(container[0])
    )


def _shared_string_count(root):
    if root.tag != _MAIN + "sst" or len(root) > (MAX_ROWS + 1) * len(HEADERS):
        raise WorkbookValidationError("Shared strings exceed the data-only profile.")
    for item in root:
        if item.tag != _MAIN + "si" or not _plain_text(item):
            raise WorkbookValidationError("Only plain shared text is supported.")
    return len(root)


def _sheet(root, shared_count):
    numeric = {}
    if root.tag != _MAIN + "worksheet":
        raise WorkbookValidationError("Expected a worksheet structure.")
    for element in root.iter():
        children = _SHEET_CHILDREN.get(element.tag, ())
        if any(child.tag not in children for child in element):
            raise WorkbookValidationError("Unsupported worksheet structure. Use plain cells in the Products table.")
        if element.get("hidden", "0") not in ("0", "false") or element.get("zeroHeight", "0") not in ("0", "false"):
            raise WorkbookValidationError("Hidden worksheet data is unsupported.")
        if element.tag == _MAIN + "col" and element.get("width") is not None and float(element.get("width")) <= 0:
            raise WorkbookValidationError("Hidden worksheet columns are unsupported.")
        if element.tag == _MAIN + "row" and element.get("ht") is not None and float(element.get("ht")) <= 0:
            raise WorkbookValidationError("Hidden worksheet rows are unsupported.")
    data = root.findall(_MAIN + "sheetData")
    if len(data) != 1:
        raise WorkbookValidationError("Workbook data region is missing or repeated.")
    for row_number, row in enumerate(data[0], start=1):
        if row.tag != _MAIN + "row" or row.get("r") != str(row_number) or row_number > MAX_ROWS + 1:
            raise WorkbookValidationError("Use consecutive rows within the supported row limit.")
        previous = ""
        for cell in row:
            ref = cell.get("r", "")
            match = _COORD.fullmatch(ref)
            if (cell.tag != _MAIN + "c" or not match or int(match[2]) != row_number
                    or match[1] <= previous):
                raise WorkbookValidationError("Cell coordinates are repeated or outside the supported table.")
            previous = match[1]
            cell_type = cell.get("t", "n")
            if cell_type not in ("n", "s", "inlineStr"):
                raise WorkbookValidationError(f"Row {row_number}: use literal text or a supported numeric cell.")
            if cell_type == "inlineStr":
                if len(cell) and (len(cell) != 1 or cell[0].tag != _MAIN + "is" or not _plain_text(cell[0])):
                    raise WorkbookValidationError(f"Row {row_number}: expected one plain text value.")
            else:
                if len(cell) > 1 or any(child.tag != _MAIN + "v" or len(child) for child in cell):
                    raise WorkbookValidationError(f"Row {row_number}: expected a single cell value.")
                raw = cell.findtext(_MAIN + "v")
                if cell_type == "s":
                    if not re.fullmatch(r"0|[1-9][0-9]{0,4}", raw or "") or int(raw) >= shared_count:
                        raise WorkbookValidationError(f"Row {row_number}: invalid shared text reference.")
                elif raw is not None:
                    numeric[ref] = raw
    return numeric


def _preflight(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise WorkbookValidationError("Upload one .xlsx file of at most 2 MiB.")
    with ZipFile(BytesIO(data)) as archive:
        parts = archive.infolist()
        names = set(archive.namelist())
        if (len(parts) > _MAX_ENTRIES or len(names) != len(parts) or not names <= _FILES
                or sum(part.file_size for part in parts) > MAX_EXPANDED):
            raise WorkbookValidationError("Unsupported package parts or expanded workbook size.")
        required = set(_PART_TARGETS) | {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"}
        if not required <= names:
            raise WorkbookValidationError("Required workbook parts are missing.")
        numeric = {}
        # Check shared-string bounds before accepting worksheet indices.
        shared_count = 0
        ordered = sorted(parts, key=lambda part: part.filename != "xl/sharedStrings.xml")
        for part in ordered:
            if part.flag_bits & 1 or part.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                raise WorkbookValidationError("Unsupported archive compression or encryption.")
            root = _check_xml(archive.read(part))
            name = part.filename
            if name in _PART_TARGETS:
                _relationships(root, name, names)
            elif name == "[Content_Types].xml":
                types = {entry.get("PartName"): entry.get("ContentType")
                         for entry in root.findall(_TYPES + "Override")}
                if types.get("/xl/workbook.xml") != _WORKBOOK_TYPE:
                    raise WorkbookValidationError("Only standard data-only XLSX workbooks are supported.")
            elif name == "xl/workbook.xml":
                sheets = root.findall(_MAIN + "sheets/" + _MAIN + "sheet")
                if (len(sheets) != 1 or sheets[0].get("name") != "Products"
                        or sheets[0].get("state", "visible") != "visible"):
                    raise WorkbookValidationError("Use exactly one visible sheet named Products.")
                forbidden = {"definedName", "externalReferences", "pivotCaches", "extLst"}
                protection = root.find(_MAIN + "workbookProtection")
                if (protection is not None and protection.attrib) or any(
                    node.tag in {_MAIN + tag for tag in forbidden} for node in root.iter()
                ):
                    raise WorkbookValidationError("Workbook settings are outside the data-only profile.")
            elif name == "xl/worksheets/sheet1.xml":
                numeric = _sheet(root, shared_count)
            elif name == "xl/sharedStrings.xml":
                shared_count = _shared_string_count(root)
        return numeric


def read_workbook(data: bytes) -> list[dict[str, str]]:
    """Return exact or raw numeric spellings. A rejected batch yields no records."""
    try:
        numeric = _preflight(data)
        book = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            sheet = book["Products"]
            # The XML preflight bounded every coordinate. Ignore a stale dimension hint.
            sheet.reset_dimensions()
            iterator = sheet.iter_rows(max_col=len(HEADERS))
            header = next(iterator, ())
            if tuple(cell.value for cell in header) != HEADERS:
                raise WorkbookValidationError("Match the 13 profile headers exactly, in the published order.")
            rows = []
            identities = set()
            for number, cells in enumerate(iterator, start=2):
                row = {}
                for field, cell in zip(HEADERS, cells):
                    value = cell.value
                    if value is None:
                        value = ""
                    elif cell.number_format not in ("General", "@"):
                        raise WorkbookValidationError(f"Row {number}, {field}: use General or Text cell formatting.")
                    elif cell.data_type == "n" and field in (*DIMENSION_FIELDS, "cost", "pack"):
                        value = numeric[cell.coordinate]
                    elif cell.data_type != "s" or not isinstance(value, str):
                        raise WorkbookValidationError(f"Row {number}, {field}: use literal text.")
                    try:
                        row[field] = validate_cell(field, value)
                    except ValueError as exc:
                        raise WorkbookValidationError(f"Row {number}: {exc}") from None
                if row["material_id"] in identities:
                    raise WorkbookValidationError(f"Row {number}: repeated material identifier.")
                identities.add(row["material_id"])
                rows.append(row)
            if not rows:
                raise WorkbookValidationError("Add at least one product row.")
            return rows
        finally:
            book.close()
    except WorkbookValidationError:
        raise
    except (ValueError, AttributeError, BadZipFile, ParseError, DefusedXmlException, KeyError,
            IndexError, TypeError, InvalidFileException, OSError, EOFError, ArithmeticError,
            CompressionError, NotImplementedError):
        raise WorkbookValidationError("Could not read this file as a supported data-only XLSX.") from None


def write_workbook(rows, fields, sheet="Products", allowed=None, headings=None) -> bytes:
    """Write a fresh envelope for one known projection. Callers authorize each row.

    `allowed` is the exact permitted column set for a configured product family (Session 09);
    otherwise only the fixed products-v1 projections are accepted."""
    fields = tuple(fields)
    known = set(fields) <= set(allowed) and len(set(fields)) == len(fields) if allowed is not None else (
        fields in _OUTPUT_PROFILES)
    if not known or sheet != "Products":
        raise WorkbookValidationError("Unrecognized workbook output profile.")
    if headings is not None:
        # Session 23 (D-126): a governed export profile's headings, already validated (no formula characters).
        headings = tuple(str(h) for h in headings)
        if allowed is None or len(headings) != len(fields) or any(
                not h or len(h) > 60 or h[0] in "=+-@\t\r" for h in headings):
            raise WorkbookValidationError("Unrecognized workbook output profile.")
    book = Workbook()
    book.properties.creator = "VEE DataDesk"
    book.properties.lastModifiedBy = None
    target = book.active
    target.title = sheet
    target.append(headings or fields)
    if headings:
        for cell in target[1]:
            cell.data_type = "s"
    for index, row in enumerate(rows, start=2):
        if index > MAX_ROWS + 1:
            raise WorkbookValidationError("Export exceeds the supported row limit.")
        for col, field in enumerate(fields, start=1):
            raw = row.get(field, "")
            if not isinstance(raw, str) or len(raw) > 2000:
                raise WorkbookValidationError("Output value exceeds its text contract.")
            if raw:
                try:
                    cell = target.cell(index, col, raw)
                    cell.data_type = "s"
                except IllegalCharacterError:
                    raise WorkbookValidationError("Output contains unsupported characters.") from None
    out = BytesIO()
    book.save(out)
    return out.getvalue()

