"""Write the fictional demonstration files in fixtures/demo/ (deterministic; safe to re-run).

  .venv/bin/python scripts/make_demo_fixtures.py

Every value is invented. Supplier names, part numbers and descriptions do not refer to real companies.
"""
import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("DATADESK_SECRET_KEY", "fixture-generation-only")

from openpyxl import Workbook  # noqa: E402

OUT = ROOT / "fixtures" / "demo"
SEAL_HEADERS = ("material_id", "family", "classification", "grade", "nominal_mm", "outer_mm", "width_mm", "drawing",
                "drawing_rev", "supplier", "pack", "notes", "cost")


def seal_update():
    """Products-v1 workbook: eight new fictional records from the 'old spreadsheet', with realistic gaps."""
    import django
    django.setup()
    from desk.workbook import write_workbook
    rows = [
        ("RS-209001", "rod", "U-cup rod seal", "PU93", "21", "29", "5", "DRW-21029", "A"),
        ("RS-209002", "rod", "U-cup rod seal", "N70", "23", "31", "5", "DRW-23031", "B"),
        ("RS-209003", "rod", "U-Cup rod seal", "PU93", "26", "34", "5.5", "DRW-26034", "A"),   # wording variant
        ("RS-209004", "rod", "Compact rod seal", "FKM75", "28", "36", "", "DRW-28036", "A"),   # width missing
        ("ROD-9005", "rod", "Compact rod seal", "N70", "30", "38", "6", "DRW-30038", "C"),     # legacy code shape
        ("GK-209006", "gasket", "Flat gasket", "CNAF-1", "40", "N/A", "N/A", "N/A", "N/A"),
        ("GK-209007", "gasket", "Flat gasket", "EPDM70", "45", "N/A", "N/A", "N/A", "N/A"),
        ("000209008", "gasket", "Full face gasket", "CNAF-1", "50", "N/A", "N/A", "N/A", "N/A"),  # leading zeros
    ]
    out = []
    for code, family, cls, grade, nominal, outer, width, drawing, rev in rows:
        gasket = family == "gasket"
        out.append(dict(zip(SEAL_HEADERS, (code, family, cls, grade, nominal, outer, width, drawing, rev,
                                           "SUP-FICT-" + code[-3:] if gasket else "N/A", "25" if gasket else "N/A",
                                           "Imported from the old spreadsheet", ""))))
    (OUT / "seal-catalogue-update.xlsx").write_bytes(write_workbook(out, SEAL_HEADERS))


def supplier_issue_2():
    """A newer issue of fixtures/supplier-rodseals.csv: one width corrected, one part added, one withdrawn."""
    source = (ROOT / "fixtures" / "supplier-rodseals.csv").read_text().splitlines()
    lines = []
    for line in source:
        if line.startswith("RX-2028,"):
            line = "RX-2028,20,28,5.5,10,PU93,1.18"
        if line.startswith("RX-1 inch"):
            continue
        lines.append(line)
    lines.append("RX-2432,24,32,5,10,N70,0.95")
    (OUT / "supplier-rodseals-issue-2.csv").write_text("\n".join(lines) + "\n")


def fastener_export():
    """A multi-sheet 'ERP export' for onboarding: notes sheet, product sheet with a Description column, prices."""
    book = Workbook()
    notes = book.active
    notes.title = "Read me"
    notes.append(["Fictional ERP export for the DataDesk demonstration. Values are invented."])
    products = book.create_sheet("Products")
    products.append(["Item code", "Type", "Thread", "Pitch", "Length (mm)", "Material", "Grade", "Finish",
                     "Supplier ref", "Description"])
    plan = [("M8", "1.25"), ("M10", "1.5"), ("M12", "1.75")]
    n = 0
    for thread, pitch in plan:
        for length in (25, 30, 40, 50):
            for material, grade, finish in (("Steel", "8.8", "Zinc plated"), ("Stainless A4", "A4-80", "Plain")):
                n += 1
                code = f"FB-{7000 + n:05d}"
                products.append([code, "Bolt", thread, pitch, str(length), material, grade, finish, f"FS-{n:04d}",
                                 f"Bolt {thread} x {length}mm {grade} {finish}"])
    products.append(["FB-07999", "Bolt", "M16", "2", "80", "Steel", "10.9", "Black oxide", "FS-9999",
                     "Special order high tensile"])
    products.append(["FB-07998", "Bolt", "M16", "2", "", "Steel", "10.9", "Black oxide", "FS-9998", ""])  # no length
    prices = book.create_sheet("Prices")
    prices.append(["Item code", "Unit price (NZD)"])
    prices.append(["FB-07001", "0.42"])
    out = io.BytesIO()
    book.save(out)
    (OUT / "fastener-erp-export.xlsx").write_bytes(out.getvalue())


def main():
    OUT.mkdir(exist_ok=True)
    seal_update()
    supplier_issue_2()
    fastener_export()
    for path in sorted(OUT.iterdir()):
        print(f"{path.relative_to(ROOT)} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
