from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from zipfile import ZipFile
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.http import Http404
from django.test import TestCase, TransactionTestCase

from . import services as svc
from .models import ImportBatch, Item, Membership, Workspace

ROD = dict(
    classification="Seal",
    grade="Q",
    nominal_mm="10.125",
    outer_mm="20",
    width_mm="3.2",
    drawing="DEMO-PRIVATE",
    drawing_rev="B",
    notes="SECRET-ALBATROSS",
)
GASKET = dict(
    classification="Gasket", grade="X", nominal_mm="5", supplier="Vendor-demo", pack="2"
)


class DomainSetup:
    def setUp(self):
        self.w = Workspace.objects.create(name="Synthetic lab").pk
        self.other = Workspace.objects.create(name="Other lab").pk
        for role in ("operator", "reviewer", "publisher", "steward"):
            user = get_user_model().objects.create_user(role)
            Membership.objects.create(user=user, workspace_id=self.w, role=role)
            setattr(self, role, user)

    def draft(self, material_id="000073", family="rod", values=None):
        i = svc.create(self.operator, self.w, material_id, family)
        r = svc.save(
            self.operator, self.w, i.pk, 1, ROD if values is None else values, True
        )
        return i, r

    def release(self):
        i, r = self.draft()
        svc.submit(self.operator, self.w, i.pk, r.number)
        svc.review(self.reviewer, self.w, i.pk, r.number, True)
        return i, r


class WorkflowTests(DomainSetup, TestCase):
    def test_revision_approval_reuse_and_publication(self):
        i, old = self.release()
        variant = svc.create(self.operator, self.w, "000074", "rod", reference_id=i.pk)
        clone = svc.detail(self.operator, self.w, variant.pk)
        self.assertEqual(clone["facts"]["grade"], "Q")
        self.assertFalse(clone["facts"].get("drawing"))
        self.assertFalse(clone["facts"].get("nominal_mm"))
        self.assertIn("grade", clone["evidence"])
        self.assertTrue(clone["issues"])
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.w, variant.pk, 1)
        e = svc.publish(self.publisher, self.w, i.pk, old.number)
        same = svc.publish(self.publisher, self.w, i.pk, old.number)
        self.assertEqual(e.pk, same.pk)
        payload = svc.download(self.publisher, self.w, e.pk)
        with ZipFile(BytesIO(payload)) as package:
            for member in package.namelist():
                data = package.read(member)
                self.assertNotIn(b"SECRET-ALBATROSS", data)
                self.assertNotIn(b"DEMO-PRIVATE", data)
        self.assertFalse(e.reconciled)
        svc.reconcile(self.publisher, self.w, e.pk)
        svc.reconcile(self.publisher, self.w, e.pk)
        e.refresh_from_db()
        self.assertTrue(e.reconciled)
        change = svc.save(self.operator, self.w, i.pk, old.number, {"grade": "X"}, True)
        self.assertGreater(change.number, old.number)
        with self.assertRaises(ValidationError):
            svc.publish(self.publisher, self.w, i.pk, old.number)
        self.assertEqual(svc.download(self.publisher, self.w, e.pk), payload)
        self.assertEqual(
            svc.detail(self.operator, self.w, i.pk)["released_number"], old.number
        )

    def test_scope_permissions_and_unknown_fields(self):
        i, rev = self.release()
        with self.assertRaises(PermissionDenied):
            svc.detail(self.operator, self.other, i.pk)
        Membership.objects.create(
            user=self.operator, workspace_id=self.other, role="operator"
        )
        with self.assertRaises(Http404):
            svc.detail(self.operator, self.other, i.pk)
        self.assertFalse(svc.search(self.publisher, self.w, "SECRET-ALBATROSS"))
        pub = svc.detail(self.publisher, self.w, i.pk)
        self.assertNotIn("notes", pub["facts"])
        self.assertNotIn("internal", pub["descriptions"])
        with self.assertRaises(PermissionDenied):
            svc.save(self.operator, self.w, i.pk, rev.number, {"cost": "0"}, True)
        with self.assertRaises(PermissionDenied):
            svc.save(
                self.steward, self.w, i.pk, rev.number, {"unclassified": "test"}, True
            )
        with self.assertRaises(PermissionDenied):
            svc.publish(self.publisher, self.w, i.pk, rev.number, "internal")
        internal = svc.publish(self.steward, self.w, i.pk, rev.number, "internal")
        with self.assertRaises(PermissionDenied):
            svc.download(self.publisher, self.w, internal.pk)

    def test_invalid_return_stale_self_review(self):
        i, rev = self.draft()
        svc.submit(self.operator, self.w, i.pk, rev.number)
        with self.assertRaises(PermissionDenied):
            svc.review(self.operator, self.w, i.pk, rev.number, True)
        svc.review(self.reviewer, self.w, i.pk, rev.number, False, "Check source")
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.w, i.pk, rev.number)
        updated = svc.save(
            self.operator, self.w, i.pk, rev.number, {"width_mm": "4"}, True
        )
        svc.submit(self.operator, self.w, i.pk, updated.number)
        with self.assertRaises(ValidationError):
            svc.review(self.reviewer, self.w, i.pk, rev.number, True)
        Membership.objects.filter(user=self.operator, workspace_id=self.w).update(
            role="reviewer"
        )
        with self.assertRaises(PermissionDenied):
            svc.review(self.operator, self.w, i.pk, updated.number, True)

    def test_strict_values_and_conflicting_dimensions(self):
        i, r = self.draft()
        with self.assertRaises(ValidationError):
            svc.save(
                self.operator, self.w, i.pk, r.number, {"nominal_mm": "12 kg"}, True
            )
        changed = svc.save(
            self.operator, self.w, i.pk, r.number, {"outer_mm": "8.00"}, True
        )
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.w, i.pk, changed.number)
        with self.assertRaises(ValidationError):
            svc.create(self.operator, self.w, "000073", "rod")
        self.assertEqual(Item.objects.count(), 1)

    def test_staged_import_is_atomic_and_replay_safe(self):
        from .contract import HEADERS
        from .workbook import write_workbook

        data = write_workbook(
            [
                dict(material_id="000073", family="rod", **ROD),
                dict(material_id="α-00002", family="gasket", **GASKET),
            ],
            HEADERS,
        )
        batch = svc.stage(self.steward, self.w, data)
        self.assertFalse(Item.objects.exists())
        self.assertEqual(len(svc.preview(self.steward, self.w, batch.pk)["rows"]), 2)
        svc.confirm(self.steward, self.w, batch.pk)
        svc.confirm(self.steward, self.w, batch.pk)
        self.assertEqual(svc.stage(self.steward, self.w, data).pk, batch.pk)
        self.assertEqual(Item.objects.count(), 2)
        record = svc.search(self.operator, self.w, "000073")[0]
        self.assertEqual(record["status"], "historical")
        with self.assertRaises(ValidationError):
            svc.create(self.operator, self.w, "NEW", "rod", reference_id=record["id"])
        batch2 = svc.stage(
            self.steward,
            self.w,
            write_workbook(
                [
                    dict(material_id="fresh", family="rod", **ROD),
                    dict(material_id="000073", family="rod", **ROD),
                ],
                HEADERS,
            ),
        )
        with self.assertRaises(ValidationError):
            svc.confirm(self.steward, self.w, batch2.pk)
        self.assertFalse(Item.objects.filter(material_id="fresh").exists())

    def test_reference_selection_rejects_replaced_release(self):
        source, original = self.release()
        newer = svc.save(
            self.operator, self.w, source.pk, original.number, {"grade": "M"}, True
        )
        svc.submit(self.operator, self.w, source.pk, newer.number)
        svc.review(self.reviewer, self.w, source.pk, newer.number, True)
        with self.assertRaises(ValidationError):
            svc.create(
                self.operator,
                self.w,
                "NEW",
                "rod",
                reference_id=source.pk,
                reference_number=original.number,
            )
        variant = svc.create(
            self.operator,
            self.w,
            "NEW",
            "rod",
            reference_id=source.pk,
            reference_number=newer.number,
        )
        self.assertEqual(variant.reference_id, newer.pk)

    def test_preview_diagnoses_scoped_duplicates_historical_gaps_and_conflicts(self):
        from .contract import HEADERS
        from .workbook import write_workbook

        svc.create(self.operator, self.w, "EXISTING", "rod")
        Membership.objects.create(
            user=self.operator, workspace_id=self.other, role="operator"
        )
        svc.create(self.operator, self.other, "OTHER", "rod")
        source = write_workbook(
            [
                dict(material_id="EXISTING", family="rod", **{**ROD, "outer_mm": "5"}),
                dict(
                    material_id="OTHER", family="gasket", **{**GASKET, "supplier": "?"}
                ),
            ],
            HEADERS,
        )
        batch = svc.stage(self.steward, self.w, source)
        preview = svc.preview(self.steward, self.w, batch.pk)
        self.assertFalse(preview["can_confirm"])
        blocking = [
            d["row"] for d in preview["diagnostics"] if d["severity"] == "blocking"
        ]
        self.assertEqual(blocking, [2])
        self.assertTrue(
            any(
                d["row"] == 2 and "diameter" in d["message"]
                for d in preview["diagnostics"]
            )
        )
        self.assertTrue(
            any(
                d["row"] == 3 and "supplier" in d["message"]
                for d in preview["diagnostics"]
            )
        )
        self.assertEqual(Item.objects.count(), 2)

    def test_description_boundaries(self):
        # "Rod seal " + grade + " 10.125 mm" adds exactly 19 Unicode code points.
        for length in (39, 40, 41):
            item, rev = self.draft(
                str(length), values={**ROD, "grade": "Ω" * (length - 19)}
            )
            view = svc.detail(self.operator, self.w, item.pk)
            self.assertEqual(len(view["descriptions"]["short"]), length)
            if length == 41:
                with self.assertRaises(ValidationError):
                    svc.submit(self.operator, self.w, item.pk, rev.number)
            else:
                svc.submit(self.operator, self.w, item.pk, rev.number)

    def test_imported_cost_requires_steward_verification_for_internal_release(self):
        from hashlib import sha256
        from .contract import HEADERS
        from .workbook import write_workbook

        source = write_workbook(
            [dict(material_id="COST", family="rod", cost="0", **ROD)], HEADERS
        )
        batch = svc.stage(self.steward, self.w, source)
        svc.confirm(self.steward, self.w, batch.pk)
        self.assertEqual(bytes(batch.original), source)
        self.assertEqual(batch.sha256, sha256(source).hexdigest())
        i = Item.objects.get(material_id="COST")
        rev = svc.save(self.operator, self.w, i.pk, 1, {}, True)
        svc.submit(self.operator, self.w, i.pk, rev.number)
        svc.review(self.reviewer, self.w, i.pk, rev.number, True)
        external = svc.publish(self.publisher, self.w, i.pk, rev.number)
        self.assertTrue(external.pk)
        with self.assertRaises(ValidationError):
            svc.publish(self.steward, self.w, i.pk, rev.number, "internal")
        rev = svc.save(self.steward, self.w, i.pk, rev.number, {"cost": "0"}, True)
        svc.submit(self.steward, self.w, i.pk, rev.number)
        svc.review(self.reviewer, self.w, i.pk, rev.number, True)
        svc.publish(self.steward, self.w, i.pk, rev.number, "internal")
        history = svc.detail(self.steward, self.w, i.pk)["exports"]
        self.assertEqual(history[0]["number"], rev.number)
        self.assertIsNotNone(history[0]["created"])

    def test_stage_rejects_incompatible_facts_before_storing(self):
        from .contract import HEADERS
        from .workbook import write_workbook

        source = write_workbook(
            [
                dict(
                    material_id="TEST",
                    family="gasket",
                    drawing="incompatible",
                    **GASKET,
                )
            ],
            HEADERS,
        )
        with self.assertRaises(ValidationError) as failure:
            svc.stage(self.steward, self.w, source)
        self.assertNotIn("incompatible", str(failure.exception))
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(Item.objects.count(), 0)

    def test_return_note_is_available_only_to_full_review_roles(self):
        i, rev = self.draft()
        svc.submit(self.operator, self.w, i.pk, rev.number)
        svc.review(self.reviewer, self.w, i.pk, rev.number, False, "Private cost query")
        for role in (self.reviewer, self.steward):
            self.assertIn(
                "Private cost query", str(svc.detail(role, self.w, i.pk)["history"])
            )
        self.assertNotIn(
            "Private cost query",
            str(svc.detail(self.operator, self.w, i.pk)["history"]),
        )

    def test_decimals_and_permission_safe_search_of_prior_release(self):
        item, rev = self.release()
        svc.save(
            self.operator, self.w, item.pk, rev.number, {"nominal_mm": "11.0"}, True
        )
        self.assertEqual(
            svc.search(self.publisher, self.w, nominal_mm="10.125")[0]["id"], item.pk
        )
        self.assertEqual(svc.search(self.publisher, self.w, nominal_mm="11.000"), [])
        self.assertEqual(
            svc.search(self.operator, self.w, nominal_mm="11.000")[0]["id"], item.pk
        )


class RaceTests(DomainSetup, TransactionTestCase):
    def race(self, fn):
        gate = Barrier(2)

        def run(_):
            try:
                gate.wait(timeout=8)
                fn()
                return "ok"
            except ValidationError:
                return "stale"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            return sorted(pool.map(run, range(2)))

    def test_concurrent_duplicate_identity(self):
        self.assertEqual(
            self.race(lambda: svc.create(self.operator, self.w, "RACE", "rod")),
            ["ok", "stale"],
        )

    def test_concurrent_edit(self):
        item, rev = self.draft()
        self.assertEqual(
            self.race(
                lambda: svc.save(
                    self.operator, self.w, item.pk, rev.number, {"grade": "M"}, True
                )
            ),
            ["ok", "stale"],
        )

    def test_concurrent_publication_and_reconciliation(self):
        item, rev = self.release()
        from .models import Export, Audit

        self.assertEqual(
            self.race(lambda: svc.publish(self.publisher, self.w, item.pk, rev.number)),
            ["ok", "ok"],
        )
        self.assertEqual(Export.objects.count(), 1)
        export = Export.objects.get()
        self.assertEqual(
            self.race(lambda: svc.reconcile(self.publisher, self.w, export.pk)),
            ["ok", "ok"],
        )
        self.assertEqual(Audit.objects.filter(kind="reconciled").count(), 1)

    def test_concurrent_confirmation(self):
        from .contract import HEADERS
        from .workbook import write_workbook

        data = write_workbook(
            [dict(material_id="000073", family="rod", **ROD)], HEADERS
        )
        batch = svc.stage(self.steward, self.w, data)
        self.assertEqual(
            self.race(lambda: svc.confirm(self.steward, self.w, batch.pk)), ["ok", "ok"]
        )
        self.assertEqual(Item.objects.count(), 1)
        self.assertEqual(Item.objects.get().events.filter(kind="imported").count(), 1)
