"""Version 1 of the fictional product facts and workbook contract."""
import re
from decimal import Decimal
from unicodedata import category

PROFILE_VERSION = "products-v1"
HEADERS = (
    "material_id", "family", "classification", "grade", "nominal_mm",
    "outer_mm", "width_mm", "drawing", "drawing_rev", "supplier", "pack", "notes", "cost",
)
PUBLIC_FIELDS = ("material_id", "family", "classification", "grade", "nominal_mm")
REUSE_FIELDS = ("classification", "grade")
DIMENSION_FIELDS = ("nominal_mm", "outer_mm", "width_mm")
STATE_MARKERS = ("", "?", "N/A")
FAMILIES = ("rod", "gasket")
PUBLIC_DESCRIPTIONS = ("short_description", "customer_description")
INTERNAL_DESCRIPTION = "internal_description"

_LENGTH = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,3})?\Z")
_MONEY = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,2})?\Z")
_PACK = re.compile(r"[1-9][0-9]{0,5}\Z")


def validate_cell(field, value):
    """Validate a source spelling without trimming or rewriting the recorded evidence."""
    if field not in HEADERS:
        raise ValueError("Unrecognized field.")
    if not isinstance(value, str):
        raise ValueError("Use a text value.")
    if field not in ("material_id", "family") and value in STATE_MARKERS:
        return value
    limit = 500 if field == "notes" else 96
    if len(value) > limit or value != value.strip() or any(
        category(c) in {"Cc", "Cf", "Cs"} for c in value
    ):
        raise ValueError(f"{field}: check length, spaces and control characters.")
    if value[:1] in ("=", "+", "@") and field in ("classification", "grade", "drawing", "drawing_rev", "notes"):
        # S18-F14: spreadsheet formula characters in descriptive text. Exports write text cells, but a value that
        # starts a formula becomes one as soon as someone edits the cell in Excel. Identifiers and supplier codes
        # are kept exactly as issued (BR01), so they are not restricted here.
        raise ValueError(f"{field}: a value can't start with =, + or @ (spreadsheet formula characters).")
    if field == "material_id" and value in STATE_MARKERS:
        raise ValueError("material_id: supply an exact text identifier.")
    if field == "family" and value not in FAMILIES:
        raise ValueError("family: select rod or gasket.")
    if field in DIMENSION_FIELDS and (
        not _LENGTH.fullmatch(value) or Decimal(value) <= 0
    ):
        raise ValueError(f"{field}: use a positive decimal in millimetres, up to three decimal places.")
    if field == "cost" and not _MONEY.fullmatch(value):
        raise ValueError("cost: use a nonnegative NZD amount, up to two decimal places.")
    if field == "pack" and not _PACK.fullmatch(value):
        raise ValueError("pack: use a whole number from 1 to 999999.")
    return value
