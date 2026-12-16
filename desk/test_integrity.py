"""Session 01 audit regressions: release integrity through write paths that bypass the services."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from . import services as svc
from .contract import HEADERS
from .models import Approval, Audit, Export, ImportBatch, Item, Membership, Revision
from .test_services import ROD, DomainSetup
from .workbook import write_workbook


def rejected(test, write):
    with test.assertRaises(DatabaseError), transaction.atomic():
        write()


class ReleaseRecordImmutabilityTests(DomainSetup, TestCase):
    """Released outputs, receipts, import evidence and audit history are append-only in PostgreSQL."""

    def test_export_payload_and_binding_cannot_be_rewritten(self):
        item, rev = self.release()
        export = svc.publish(self.publisher, self.w, item.pk, rev.number)
        original = bytes(export.payload)
        for change in (
            dict(payload=b"forged"), dict(sha256="0" * 64), dict(audience="internal"),
            dict(mapping=["material_id"]), dict(profile_version="other"),
        ):
            with self.subTest(change=list(change)):
                rejected(self, lambda: Export.objects.filter(pk=export.pk).update(**change))
        rejected(self, lambda: Export.objects.filter(pk=export.pk).delete())
        self.assertEqual(bytes(Export.objects.get(pk=export.pk).payload), original)

    def test_reconciliation_is_the_only_permitted_export_change_and_is_one_way(self):
        item, rev = self.release()
        export = svc.publish(self.publisher, self.w, item.pk, rev.number)
        svc.reconcile(self.publisher, self.w, export.pk)
        rejected(self, lambda: Export.objects.filter(pk=export.pk).update(
            reconciled=False, reconciled_at=None, reconciled_by=None))
        rejected(self, lambda: Export.objects.filter(pk=export.pk).update(reconciled_by=self.steward))

    def test_released_item_identity_cannot_be_rewritten(self):
        item, rev = self.release()
        for change in (dict(material_id="RENAMED"), dict(family="gasket"), dict(workspace_id=self.other)):
            with self.subTest(change=list(change)):
                rejected(self, lambda: Item.objects.filter(pk=item.pk).update(**change))
        rejected(self, lambda: Item.objects.filter(pk=item.pk).update(number=item.number - 1 or 0))
        self.assertEqual(Item.objects.get(pk=item.pk).material_id, "000073")

    def test_audit_history_is_append_only(self):
        item, rev = self.release()
        rejected(self, lambda: Audit.objects.filter(item=item).update(kind="saved"))
        rejected(self, lambda: Audit.objects.filter(item=item).delete())

    def test_confirmed_import_evidence_cannot_be_rewritten(self):
        data = write_workbook([dict(material_id="000073", family="rod", **ROD)], HEADERS)
        batch = svc.stage(self.steward, self.w, data)
        svc.confirm(self.steward, self.w, batch.pk)
        for change in (dict(original=b"forged"), dict(sha256="0" * 64), dict(rows=[]), dict(status="staged")):
            with self.subTest(change=list(change)):
                rejected(self, lambda: ImportBatch.objects.filter(pk=batch.pk).update(**change))
        rejected(self, lambda: ImportBatch.objects.filter(pk=batch.pk).delete())

    def test_database_rejects_an_approval_by_the_revision_author(self):
        item, rev = self.draft()
        rejected(self, lambda: Approval.objects.create(
            revision=rev, reviewer=self.operator, schema_version=svc.SCHEMA, profile_version=svc.PROFILE))

    def test_revision_and_approval_triggers_are_installed(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT event_object_table, event_manipulation FROM information_schema.triggers "
                "WHERE trigger_schema = current_schema()")
            installed = set(cursor.fetchall())
        for table in ("desk_revision", "desk_approval", "desk_export", "desk_audit", "desk_importbatch", "desk_item"):
            for action in ("UPDATE", "DELETE"):
                self.assertIn((table, action), installed)


class ApprovalStabilityTests(DomainSetup, TestCase):
    def test_unchanged_save_does_not_withdraw_an_approval(self):
        item, rev = self.release()
        for verified in (True, False):
            with self.subTest(verified=verified), self.assertRaises(ValidationError):
                svc.save(self.operator, self.w, item.pk, rev.number, dict(ROD), verified)
        item.refresh_from_db()
        self.assertEqual((item.status, item.number), ("approved", rev.number))
        svc.publish(self.publisher, self.w, item.pk, rev.number)

    def test_blank_form_values_for_absent_facts_are_not_a_change(self):
        item = svc.create(self.operator, self.w, "BLANK", "rod")
        with self.assertRaises(ValidationError):
            svc.save(self.operator, self.w, item.pk, 1, {k: "" for k in svc.editable_fields(
                self.operator, self.w, "rod")}, False)

    def test_a_returned_revision_can_be_resaved_unchanged_for_resubmission(self):
        item, rev = self.draft()
        svc.submit(self.operator, self.w, item.pk, rev.number)
        svc.review(self.reviewer, self.w, item.pk, rev.number, False, "Recheck")
        again = svc.save(self.operator, self.w, item.pk, rev.number, {}, True)
        svc.submit(self.operator, self.w, item.pk, again.number)

    def test_reviewer_who_authored_an_earlier_revision_in_the_cycle_cannot_approve(self):
        item, first = self.draft()
        second_author = self.make_member("second_operator", "operator")
        later = svc.save(second_author, self.w, item.pk, first.number, {"width_mm": "3.3"}, True)
        svc.submit(second_author, self.w, item.pk, later.number)
        Membership.objects.filter(user=self.operator, workspace_id=self.w).update(role="reviewer")
        with self.assertRaises(PermissionDenied):
            svc.review(self.operator, self.w, item.pk, later.number, True)
        svc.review(self.reviewer, self.w, item.pk, later.number, True)

    def make_member(self, name, role):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_user(name)
        Membership.objects.create(user=user, workspace_id=self.w, role=role)
        return user


class RevisionCountTests(DomainSetup, TestCase):
    def test_rejected_save_creates_no_revision(self):
        item, rev = self.draft()
        before = Revision.objects.count()
        with self.assertRaises(ValidationError) as failure:
            svc.save(self.operator, self.w, item.pk, rev.number,
                     {"nominal_mm": "12 kg", "outer_mm": "PRIVATE-NOT-ECHOED"}, True)
        self.assertEqual(set(failure.exception.message_dict), {"nominal_mm", "outer_mm"})
        self.assertNotIn("PRIVATE-NOT-ECHOED", str(failure.exception))
        self.assertEqual(Revision.objects.count(), before)


class StaleApprovalRaceTests(DomainSetup, TransactionTestCase):
    """Separate PostgreSQL connections racing review decisions, edits, imports and variants."""

    def race(self, *fns):
        gate = Barrier(len(fns))

        def run(fn):
            try:
                gate.wait(timeout=8)
                fn()
                return "ok"
            except (ValidationError, PermissionDenied):
                return "rejected"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(len(fns)) as pool:
            return list(pool.map(run, fns))

    def submitted(self):
        item, rev = self.draft()
        svc.submit(self.operator, self.w, item.pk, rev.number)
        return item, rev

    def test_approval_racing_an_edit_never_approves_unreviewed_content(self):
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                item, rev = self.draft(material_id=f"RACE-{attempt}")
                # Five identical products by design (the subject is the approval race, not descriptions): D-196 fixture.
                svc.submit(self.operator, self.w, item.pk, rev.number, _existing_catalogue=True)
                self.race(
                    lambda: svc.review(self.reviewer, self.w, item.pk, rev.number, True),
                    lambda: svc.save(self.operator, self.w, item.pk, rev.number, {"width_mm": "9.9"}, True),
                )
                item.refresh_from_db()
                approved = list(Approval.objects.filter(revision__item=item).values_list("revision__number", flat=True))
                self.assertIn(approved, ([], [rev.number]))
                if item.number > rev.number:
                    self.assertEqual(item.status, "draft")
                else:
                    self.assertEqual((item.status, approved), ("approved", [rev.number]))

    def test_two_reviewers_cannot_both_decide(self):
        second = get_user_model().objects.create_user("second_reviewer")
        Membership.objects.create(user=second, workspace_id=self.w, role="reviewer")
        item, rev = self.submitted()
        outcome = self.race(
            lambda: svc.review(self.reviewer, self.w, item.pk, rev.number, True),
            lambda: svc.review(second, self.w, item.pk, rev.number, False, "Recheck"),
        )
        self.assertEqual(sorted(outcome), ["ok", "rejected"])
        self.assertEqual(Audit.objects.filter(item=item, kind__in=("approved", "returned")).count(), 1)

    def test_identical_uploads_resolve_to_one_staged_batch(self):
        data = write_workbook([dict(material_id="000073", family="rod", **ROD)], HEADERS)
        self.race(lambda: svc.stage(self.steward, self.w, data), lambda: svc.stage(self.steward, self.w, data))
        self.assertEqual(ImportBatch.objects.count(), 1)

    def test_two_variants_cannot_claim_the_same_new_identifier(self):
        source, rev = self.release()
        outcome = self.race(*[
            lambda: svc.create(self.operator, self.w, "VARIANT-1", "rod", source.pk, rev.number)
            for _ in range(2)
        ])
        self.assertEqual(sorted(outcome), ["ok", "rejected"])
        self.assertEqual(Item.objects.filter(material_id="VARIANT-1").count(), 1)


class GoldenImportTests(DomainSetup, TestCase):
    def test_checked_in_fixture_imports_with_exact_value_states_and_provenance(self):
        from hashlib import sha256
        from django.conf import settings
        path = settings.BASE_DIR / "fixtures" / "catalogue.xlsx"
        data = path.read_bytes()
        self.assertEqual(sha256(data).hexdigest(),
                         "6a9588e4b6a1e46de8c7985cb27e2bde6fce87a081a6649f53fb0ece9a271815")
        batch = svc.stage(self.steward, self.w, data)
        svc.confirm(self.steward, self.w, batch.pk)
        self.assertEqual(path.read_bytes(), data)
        rod = Item.objects.get(material_id="000073")
        gasket = Item.objects.get(material_id="Δ-GK-000000000000000000047")
        self.assertEqual((rod.family, rod.status, gasket.family, gasket.status),
                         ("rod", "historical", "gasket", "historical"))
        rod_facts = rod.revisions.get().facts
        gasket_facts = gasket.revisions.get().facts
        # Known zero, unknown, missing and not-applicable stay distinct, with exact spellings.
        self.assertEqual((rod_facts["cost"], rod_facts["nominal_mm"], rod_facts["width_mm"], rod_facts["supplier"]),
                         ("0.00", "24.500", "4.0", "N/A"))
        self.assertEqual((gasket_facts["notes"], gasket_facts["cost"], gasket_facts["outer_mm"]), ("?", "", "N/A"))
        self.assertFalse(rod.revisions.get().verified)
        self.assertEqual(rod.revisions.get().evidence["cost"],
                         {"source": "workbook", "batch": str(batch.pk), "row": 2})
        self.assertEqual(gasket.revisions.get().evidence["notes"]["row"], 3)
        # A historical import never counts as a verified, publishable record.
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.w, rod.pk, 1)

    def test_short_description_counts_combining_marks_as_separate_code_points(self):
        # "Rod seal " + grade + " 10.125 mm" adds 19 code points. 11 x (e + U+0301) = 22 -> 41.
        item, rev = self.draft("COMBINING", values={**ROD, "grade": "é" * 11})
        view = svc.detail(self.operator, self.w, item.pk)
        self.assertEqual(len(view["descriptions"]["short"]), 41)
        self.assertIn("Short description exceeds 40 Unicode code points. Review verified wording.", view["issues"])
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.w, item.pk, rev.number)

    def test_staged_batch_is_invisible_from_another_workspace(self):
        from django.urls import reverse
        data = write_workbook([dict(material_id="000073", family="rod", **ROD)], HEADERS)
        batch = svc.stage(self.steward, self.w, data)
        foreign = get_user_model().objects.create_user("foreign")
        Membership.objects.create(user=foreign, workspace_id=self.other, role="steward")
        self.client.force_login(foreign)
        self.assertEqual(self.client.get(reverse("preview", args=[self.other, batch.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("preview", args=[self.w, batch.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("preview", args=[self.other, batch.pk]), {"confirm": "yes"}).status_code, 404)
        self.assertFalse(Item.objects.exists())


class RuntimeRoleTests(TestCase):
    """The runtime role (desk_app) is not the table owner, so it cannot bypass integrity triggers."""

    def test_non_owner_runtime_role_cannot_disable_drop_or_truncate(self):
        from django.db import ProgrammingError
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_has_role(current_user, 'desk_app', 'SET')")
            self.assertTrue(cursor.fetchone()[0], "Run scripts/localdb.py so the test role may SET ROLE desk_app.")
            for statement in (
                "ALTER TABLE desk_revision DISABLE TRIGGER ALL",
                "DROP TRIGGER desk_revision_immutable ON desk_revision",
                "ALTER TABLE desk_export DISABLE TRIGGER desk_export_guard",
                "DROP FUNCTION desk_reject_change() CASCADE",
                "TRUNCATE desk_audit",
                "DROP TABLE desk_approval",
                "CREATE TABLE desk_shadow (id int)",
            ):
                with self.subTest(statement=statement), self.assertRaises(ProgrammingError), transaction.atomic():
                    cursor.execute("SET LOCAL ROLE desk_app")
                    cursor.execute(statement)
            cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'desk_revision_immutable' AND tgenabled = 'O'")
            self.assertEqual(cursor.fetchone()[0], 1)
