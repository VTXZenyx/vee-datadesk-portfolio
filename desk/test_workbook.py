"""Golden cases for the fictional data-only workbook contract."""
import hashlib
from io import BytesIO
from pathlib import Path
import unittest
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

from desk.contract import HEADERS, PUBLIC_FIELDS, validate_cell
from desk.workbook import read_workbook, write_workbook


EXPECTED_HEADERS = (
    "material_id", "family", "classification", "grade", "nominal_mm",
    "outer_mm", "width_mm", "drawing", "drawing_rev", "supplier", "pack", "notes", "cost",
)
CANARY = "PRIVATE-DEMO-CANARY-8472"
ROD = ("000073", "rod", "Seal", "P-7", "24.500", "32.25", "4.0",
       "DRAW-DEMO-7", "A", "N/A", "N/A", CANARY, "0.00")
GASKET = ("Δ-GK-000000000000000000047", "gasket", "Gasket", "G-9", "18.75",
          "N/A", "N/A", "N/A", "N/A", "SOURCE-DEMO-5", "8", "?", "")
EXPECTED = [dict(zip(EXPECTED_HEADERS, row)) for row in (ROD, GASKET)]


def source(change=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Products"
    for row in (EXPECTED_HEADERS, ROD, GASKET):
        sheet.append(row)
    if change:
        change(book, sheet)
    file = BytesIO()
    book.save(file)
    return file.getvalue()


class ContractTests(unittest.TestCase):
    def test_headers_match_signed_fixture(self):
        self.assertEqual(tuple(HEADERS), EXPECTED_HEADERS)

    def test_four_states_remain_distinct(self):
        for value in ("", "?", "N/A", "0.00"):
            self.assertEqual(validate_cell("cost", value), value)

    def test_decimal_and_pack_constraints(self):
        for field, value in (("width_mm", "1.0004"), ("outer_mm", "1E3"),
                             ("nominal_mm", "1,02"), ("pack", "1.5"),
                             ("nominal_mm", "0"), ("cost", "-1"), ("cost", "NaN"),
                             ("material_id", " 000073"), ("family", "seal")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                validate_cell(field, value)


class WorkbookTests(unittest.TestCase):
    def test_read_fixture_preserves_semantics_and_source(self):
        data = source()
        before = hashlib.sha256(data).digest()
        self.assertEqual(read_workbook(data), EXPECTED)
        self.assertEqual(hashlib.sha256(data).digest(), before)

    def test_both_families_round_trip(self):
        data = write_workbook(EXPECTED, EXPECTED_HEADERS)
        self.assertEqual(read_workbook(data), EXPECTED)

    def test_distribution_fixture_matches_golden_rows(self):
        path = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue.xlsx"
        self.assertEqual(read_workbook(path.read_bytes()), EXPECTED)

    def test_public_output_is_literal_and_clean_in_every_part(self):
        public = dict(EXPECTED[0], grade="=SUM(1,1)", short_description="@demo",
                      customer_description="+demo", internal_description=CANARY)
        fields = (*PUBLIC_FIELDS, "short_description", "customer_description")
        data = write_workbook([public], fields)
        with ZipFile(BytesIO(data)) as package:
            for name in package.namelist():
                self.assertNotIn(CANARY.encode(), package.read(name), name)
        book = load_workbook(BytesIO(data))
        self.assertEqual(book.sheetnames, ["Products"])
        values = list(book.active.values)
        self.assertEqual(values[0], ("material_id", "family", "classification", "grade",
                                     "nominal_mm", "short_description", "customer_description"))
        self.assertEqual(values[1][-2:], ("@demo", "+demo"))
        self.assertEqual(book.active["D2"].data_type, "s")
        self.assertEqual(book.active["D2"].value, "=SUM(1,1)")

    def test_rejects_inexact_mapping(self):
        for header in ("supplier", "Material ID", None):
            with self.subTest(header=header), self.assertRaises(ValueError):
                read_workbook(source(lambda b,s: setattr(s["A1"], "value", header)))

    def test_rejects_ambiguous_ids_and_duplicate_rows(self):
        for value in (73, "000073", "", "?", "N/A", "000073 "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                read_workbook(source(lambda b,s: setattr(s["A3"], "value", value)))

    def test_rejects_formula_without_reporting_private_value(self):
        with self.assertRaises(ValueError) as caught:
            read_workbook(source(lambda b,s: setattr(s["L2"], "value", "=" + CANARY)))
        self.assertNotIn(CANARY, str(caught.exception))

    def test_rejects_unrecognized_features_and_hidden_data(self):
        cases = [lambda b,s: b.create_sheet("extra"),
                 lambda b,s: setattr(s.row_dimensions[2], "hidden", True),
                 lambda b,s: setattr(s.column_dimensions["C"], "hidden", True),
                 lambda b,s: s.merge_cells("A4:B4"),
                 lambda b,s: setattr(s["J2"], "hyperlink", "https://example.invalid"),
                 lambda b,s: setattr(s["D2"], "comment", __import__("openpyxl").comments.Comment("note","demo")),
                 lambda b,s: setattr(s["Z99"], "value", CANARY)]
        for change in cases:
            with self.subTest(case=change), self.assertRaises(ValueError):
                read_workbook(source(change))

    def test_rejects_malformed_and_oversized_data(self):
        for data in (b"", b"plain text", b"0" * (2 * 1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                read_workbook(data)

    def test_unknown_output_field_fails_closed(self):
        with self.assertRaises(ValueError):
            write_workbook(EXPECTED, ("material_id", "new_private_field"))


    def test_reads_supported_numeric_quantities_from_source_spelling(self):
        def numeric_values(book, sheet):
            sheet["E2"] = 24.125
            sheet["M2"] = 0
            sheet["K3"] = 8
        rod, gasket = read_workbook(source(numeric_values))
        self.assertEqual((rod["nominal_mm"], rod["cost"], gasket["pack"]), ("24.125", "0", "8"))

    def test_numeric_identity_with_excel_padding_is_ambiguous(self):
        def padded(book, sheet):
            sheet["A2"] = 73
            sheet["A2"].number_format = "000000"
        with self.assertRaises(ValueError):
            read_workbook(source(padded))

    def test_excel_literal_prefix_and_unicode_identity_round_trip(self):
        for prefix in ("=", "+", "-", "@"):
            original = dict(EXPECTED[0], material_id=prefix + "Ω01234567890123456789")
            with self.subTest(prefix=prefix):
                self.assertEqual(read_workbook(write_workbook([original], HEADERS)), [original])

    def test_rejects_row_limit_and_unavailable_profile(self):
        def extra_rows(book, sheet):
            for n in range(499):
                sheet.append((f"TEST-{n}", "rod"))
        with self.assertRaises(ValueError):
            read_workbook(source(extra_rows))
        with self.assertRaises(ValueError):
            write_workbook(EXPECTED, HEADERS, sheet=CANARY)

    def test_rejects_unknown_metadata_part_in_source(self):
        destination = BytesIO(source())
        with ZipFile(destination, "a") as archive:
            archive.writestr("customXml/demo.xml", b"<fixture/>")
        with self.assertRaises(ValueError):
            read_workbook(destination.getvalue())

    def test_rejects_data_validation_and_dates(self):
        from datetime import date
        from openpyxl.worksheet.datavalidation import DataValidation
        def validation(book, sheet):
            rule = DataValidation(type="whole", operator="greaterThan", formula1=0)
            sheet.add_data_validation(rule)
            rule.add("A2")
        for change in (validation, lambda b,s: setattr(s["D2"], "value", date(2026, 1, 1))):
            with self.assertRaises(ValueError):
                read_workbook(source(change))

    def test_rejects_nonempty_workbook_protection(self):
        with self.assertRaises(ValueError):
            read_workbook(source(lambda b,s: setattr(b.security, "lockStructure", True)))

    def test_fresh_workbook_has_one_visible_sheet_and_generic_metadata(self):
        book = load_workbook(BytesIO(write_workbook(EXPECTED, PUBLIC_FIELDS)))
        self.assertEqual(book.properties.creator, "VEE DataDesk")
        self.assertIsNone(book.properties.description)
        self.assertEqual(book.active.sheet_state, "visible")
        self.assertFalse(any(dim.hidden for dim in book.active.column_dimensions.values()))
        for row in book.active:
            for cell in row:
                self.assertIsNone(cell.hyperlink)
                self.assertIsNone(cell.comment)

    def test_distinct_case_sensitive_ids_survive(self):
        rows = [dict(EXPECTED[0], material_id=name) for name in ("demo-A", "demo-a", "DEMO-A")]
        self.assertEqual(read_workbook(write_workbook(rows, HEADERS)), rows)

    def test_ambiguous_cell_children_are_rejected(self):
        from xml.etree import ElementTree as ET
        from copy import deepcopy
        def repeated_string(root):
            cell = root.find(".//{*}c[@r='A2']")
            cell.append(deepcopy(cell[0]))
        def two_numeric_nodes(root):
            cell = root.find(".//{*}c[@r='E2']")
            cell.clear()
            cell.set("r", "E2")
            for val in ["24", "25"]:
                ET.SubElement(cell, main("v")).text = val
        for edit in (repeated_string, two_numeric_nodes):
            with self.assertRaises(ValueError):
                read_workbook(edit_xml(source(), {"xl/worksheets/sheet1.xml": edit}))

    def test_shared_strings_preserve_exact_identity_and_reject_invalid_indices(self):
        for idx in ("-1", "01", "1", "", "1.0"):
            with self.subTest(index=idx), self.assertRaises(ValueError):
                read_workbook(shared_identity(idx))
        self.assertEqual(read_workbook(shared_identity("0")), EXPECTED)

    def test_rows_outside_the_product_table_are_rejected(self):
        from xml.etree import ElementTree as ET
        def misplaced(root):
            ET.SubElement(root, main("row"), r="4")
        with self.assertRaisesRegex(ValueError, "structure"):
            read_workbook(edit_xml(source(), {"xl/worksheets/sheet1.xml": misplaced}))

    def test_zip_expansion_and_xml_depth_limits(self):
        from zipfile import ZIP_DEFLATED
        from xml.etree import ElementTree as ET
        def extra_depth(root):
            node = root
            for unused in range(25):
                node = ET.SubElement(node, "fixture")
        with self.assertRaises(ValueError):
            read_workbook(edit_xml(source(), {"docProps/app.xml": extra_depth}))
        raw = BytesIO()
        with ZipFile(raw, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("xl/styles.xml", b" " * (8 * 1024 * 1024 + 1))
        self.assertLess(len(raw.getvalue()), 2 * 1024 * 1024)
        with self.assertRaises(ValueError):
            read_workbook(raw.getvalue())


def main(tag):
    return "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}" + tag


def edit_xml(data, changes, additions=None):
    from xml.etree import ElementTree as ET
    out = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(out, "w") as revised:
        for name in original.namelist():
            raw = original.read(name)
            if name in changes:
                root = ET.fromstring(raw)
                changes[name](root)
                raw = ET.tostring(root, encoding="utf-8")
            revised.writestr(name, raw)
        for name, raw in (additions or {}).items():
            revised.writestr(name, raw)
    return out.getvalue()


def shared_identity(index):
    from xml.etree import ElementTree as ET
    def use_shared(root):
        cell = root.find(".//{*}c[@r='A2']")
        cell.clear()
        cell.set("r", "A2")
        cell.set("t", "s")
        ET.SubElement(cell, main("v")).text = index
    def add_type(root):
        ET.SubElement(root, root.tag.replace("}Types", "}Override"),
                      PartName="/xl/sharedStrings.xml", ContentType=(
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"))
    def add_rel(root):
        ET.SubElement(root, root[0].tag, Id="rId50", Type=(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"),
            Target="sharedStrings.xml")
    sst = ET.Element(main("sst"))
    ET.SubElement(ET.SubElement(sst, main("si")), main("t")).text = "000073"
    return edit_xml(source(), {
        "xl/worksheets/sheet1.xml": use_shared,
        "[Content_Types].xml": add_type,
        "xl/_rels/workbook.xml.rels": add_rel,
    }, {"xl/sharedStrings.xml": ET.tostring(sst, encoding="utf-8")})
