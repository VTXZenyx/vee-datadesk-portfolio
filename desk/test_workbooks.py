"""Session 17: onboarding workbook adaptability (multi-sheet, layout drift, larger files)."""
import io
import time

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from . import families, onboarding
from .models import Item, Membership, Revision, Workspace

HEADERS = ["Item code", "Type", "Thread", "Pitch", "Length (mm)", "Material", "Grade", "Finish", "Supplier ref"]


def row(n, code=None):
    return [code or f"BLT-{n:05d}", "Bolt", "M10", "1.5", str(20 + n % 50), "Steel", "8.8", "Zinc plated", f"S-{n}"]


def xlsx(sheets):
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for values in rows:
            sheet.append(values)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class WorkbookAdaptabilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name="Fictional Workbook Wholesale Ltd")
        families.install(cls.ws.pk, families.TEMPLATES["fasteners"])
        cls.owner = get_user_model().objects.create_user("wb_owner")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")

    def test_multi_sheet_workbook_uses_the_product_sheet_and_owner_can_choose(self):
        data = xlsx({"Read me": [["Exported from the fictional ERP"], ["Do not edit"]],
                     "Products": [HEADERS] + [row(n) for n in range(5)],
                     "Price list": [["Item code", "Unit price"], ["BLT-00000", "0.42"]]})
        batch = onboarding.stage(self.owner, self.ws.pk, "erp-export.xlsx", data)
        self.assertEqual(batch.mapping["sheet"], "Products")
        self.assertEqual(batch.mapping["sheets"], ["Read me", "Products", "Price list"])
        self.assertEqual(sum(1 for r in batch.rows if not r["errors"]), 5)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("onboarding_batch", args=[self.ws.pk, batch.pk]))
        self.assertContains(page, "This workbook has 3 worksheets")
        response = self.client.post(reverse("onboarding_batch", args=[self.ws.pk, batch.pk]),
                                    {"action": "remap", "sheet": "Price list"}, follow=True)
        self.assertEqual(response.status_code, 200)
        latest = onboarding.mapping_profiles(self.ws.pk)  # nothing confirmed yet
        self.assertFalse(latest.exists())
        with self.assertRaises(ValidationError):
            onboarding.stage(self.owner, self.ws.pk, "erp-export.xlsx", data, sheet="Missing")

    def test_saved_mapping_survives_moved_and_renamed_columns_and_reports_drift(self):
        first = onboarding.stage(self.owner, self.ws.pk, "march.csv",
                                 ("\n".join(",".join(r) for r in [HEADERS] + [row(n) for n in range(3)]) + "\n").encode())
        onboarding.confirm(self.owner, self.ws.pk, first.pk)
        # April: columns reordered, "Supplier ref" dropped, a new "Notes" column, different case.
        april = ["Grade", "item code", "Type", "Thread", "Pitch", "Length (mm)", "Material", "Finish", "Notes"]
        lines = [april] + [["8.8", f"BLT-1{n:04d}", "Bolt", "M12", "1.75", "40", "Steel", "Plain", "fictional"]
                           for n in range(4)]
        batch = onboarding.stage(self.owner, self.ws.pk, "april.csv",
                                 ("\n".join(",".join(r) for r in lines) + "\n").encode(), profile_id=first.pk)
        drift = batch.mapping["drift"]
        self.assertFalse(drift["exact"])
        self.assertEqual([m["header"] for m in drift["missing"]], ["Supplier ref"])
        self.assertEqual(drift["added"], ["Notes"])
        columns = {batch.mapping["headers"][int(i)]: key for i, key in batch.mapping["columns"].items()}
        self.assertEqual(columns["item code"], "material_id")
        self.assertEqual(columns["Grade"], "strength")
        self.assertEqual(columns["Notes"], "")
        good = [r for r in batch.rows if not r["errors"]]
        self.assertEqual(len(good), 4)
        self.assertEqual(good[0]["values"]["thread"], "M12")
        self.assertTrue(any("Supplier product code is empty" in w for w in good[0]["warnings"]))
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("onboarding_batch", args=[self.ws.pk, batch.pk])),
                            "The workbook layout changed since the saved mapping")
        # Without the code column the saved mapping cannot be applied at all.
        no_code = [h for h in april if h != "item code"]
        with self.assertRaises(ValidationError):
            onboarding.stage(self.owner, self.ws.pk, "may.csv", (",".join(no_code) + "\n8.8,Bolt\n").encode(),
                             profile_id=first.pk)

    def test_larger_import_above_the_old_limit_keeps_exact_identifiers(self):
        rows = [HEADERS] + [row(n) for n in range(2500)] + [row(9, code="007-LEADING")]
        data = ("\n".join(",".join(r) for r in rows) + "\n").encode()
        started = time.monotonic()
        batch = onboarding.stage(self.owner, self.ws.pk, "big.csv", data)
        created = onboarding.confirm(self.owner, self.ws.pk, batch.pk)
        elapsed = time.monotonic() - started
        self.assertEqual(created, 2501)
        self.assertTrue(Item.objects.filter(workspace=self.ws, material_id="007-LEADING").exists())
        self.assertEqual(Revision.objects.filter(item__workspace=self.ws).count(), 2501)
        self.assertLess(elapsed, 120)

    def test_row_and_size_limits_still_hold(self):
        rows = [HEADERS] + [row(n) for n in range(onboarding.IMPORT_ROWS + 1)]
        with self.assertRaises(ValidationError):
            onboarding.stage(self.owner, self.ws.pk, "huge.csv", ("\n".join(",".join(r) for r in rows) + "\n").encode())
        with self.assertRaises(ValidationError):
            onboarding.read_table("x.csv", b"a" * (onboarding.IMPORT_BYTES + 1))
