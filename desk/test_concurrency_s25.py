"""T08 (Session 25): concurrent races on separate PostgreSQL connections and multi-feature workflow combinations.

Races: two or more threads start together (a barrier) and call the same services the pages call; afterwards the
database must hold exactly one consistent outcome. Combinations: sequences that cross withdrawal, data issues, export
profiles, knowledge, identifiers, relations and the review workflow. Fictional data only; developer-written.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connections
from django.test import TestCase, TransactionTestCase

from . import knowledge, lifecycle, profiles, services as svc
from .models import (Approval, Audit, ExportProfile, Item, KnowledgeItem, Membership, ProductIssue, ProductRelation,
                     Retirement, Workspace)
from .test_services import ROD


class Business:
    def setUp(self):
        User = get_user_model()
        self.ws = Workspace.objects.create(name="Fictional concurrency business")
        self.w = self.ws.pk
        for role in ("operator", "reviewer", "publisher", "steward", "owner"):
            user = User.objects.create_user(f"t08_{role}")
            Membership.objects.create(user=user, workspace=self.ws, role=role)
            setattr(self, role, user)
        self.reviewer2 = User.objects.create_user("t08_reviewer_two")
        Membership.objects.create(user=self.reviewer2, workspace=self.ws, role="reviewer")
        self.operator2 = User.objects.create_user("t08_operator_two")
        Membership.objects.create(user=self.operator2, workspace=self.ws, role="operator")
        from .access import PRESETS
        self.curator, self.curator2 = (User.objects.create_user(f"t08_curator_{n}") for n in (1, 2))
        for user in (self.curator, self.curator2):
            Membership.objects.create(user=user, workspace=self.ws, role="employee",
                                      capabilities=list(PRESETS["Reviewer"]))

    def draft(self, code):
        item = svc.create(self.operator, self.w, code, "rod")
        return item, svc.save(self.operator, self.w, item.pk, 1, ROD, True)

    def release(self, code):
        item, rev = self.draft(code)
        svc.submit(self.operator, self.w, item.pk, rev.number, _existing_catalogue=True)
        svc.review(self.reviewer, self.w, item.pk, rev.number, True)
        item.refresh_from_db()
        return item


class ConcurrencyRaceTests(Business, TransactionTestCase):
    """20 races; every one must end in exactly one consistent outcome."""

    def race(self, *fns):
        gate = Barrier(len(fns))

        def run(fn):
            try:
                gate.wait(timeout=8)
                fn()
                return "ok"
            except (ValidationError, PermissionDenied, IntegrityError, OperationalError):
                return "rejected"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(len(fns)) as pool:
            return sorted(pool.map(run, fns))

    def test_r01_r03_two_reviewers_decide_one_revision(self):
        for n in range(3):
            with self.subTest(race=n + 1):
                item, rev = self.draft(f"R1-{n}")
                svc.submit(self.operator, self.w, item.pk, rev.number, _existing_catalogue=True)
                outcome = self.race(lambda: svc.review(self.reviewer, self.w, item.pk, rev.number, True),
                                    lambda: svc.review(self.reviewer2, self.w, item.pk, rev.number, False, "Recheck"))
                self.assertEqual(outcome, ["ok", "rejected"])
                self.assertEqual(Audit.objects.filter(item=item, kind__in=("approved", "returned")).count(), 1)

    def test_r04_r06_two_employees_claim_one_new_code(self):
        for n in range(3):
            with self.subTest(race=n + 4):
                outcome = self.race(lambda: svc.create(self.operator, self.w, f"R4-{n}", "rod"),
                                    lambda: svc.create(self.operator2, self.w, f"R4-{n}", "rod"))
                self.assertEqual(outcome, ["ok", "rejected"])
                self.assertEqual(Item.objects.filter(workspace=self.ws, material_id=f"R4-{n}").count(), 1)

    def test_r07_r08_two_edits_from_the_same_revision(self):
        for n in range(2):
            with self.subTest(race=n + 7):
                item, rev = self.draft(f"R7-{n}")
                outcome = self.race(
                    lambda: svc.save(self.operator, self.w, item.pk, rev.number, {"width_mm": "4.4"}, True),
                    lambda: svc.save(self.operator2, self.w, item.pk, rev.number, {"width_mm": "5.5"}, True))
                self.assertEqual(outcome, ["ok", "rejected"])
                item.refresh_from_db()
                self.assertEqual(item.number, rev.number + 1)

    def test_r09_approval_racing_an_edit(self):
        item, rev = self.draft("R9")
        svc.submit(self.operator, self.w, item.pk, rev.number)
        self.race(lambda: svc.review(self.reviewer, self.w, item.pk, rev.number, True),
                  lambda: svc.save(self.operator2, self.w, item.pk, rev.number, {"width_mm": "9.9"}, True))
        item.refresh_from_db()
        approved = list(Approval.objects.filter(revision__item=item).values_list("revision__number", flat=True))
        self.assertIn(approved, ([], [rev.number]))
        if approved:
            self.assertEqual(item.revisions.get(number=rev.number).facts["width_mm"], ROD["width_mm"])

    def test_r10_two_withdrawal_requests_for_one_product(self):
        item = self.release("R10")
        outcome = self.race(
            lambda: lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued"),
            lambda: lifecycle.request_retirement(self.operator2, self.w, item.pk, "retire", "superseded",
                                                 replacement="R10"))
        self.assertIn("ok", outcome)
        self.assertEqual(Retirement.objects.filter(item=item, status="requested").count(), 1)

    def test_r11_two_decisions_on_one_withdrawal(self):
        item = self.release("R11")
        request = lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")
        outcome = self.race(lambda: lifecycle.decide_retirement(self.reviewer, self.w, request.pk, True),
                            lambda: lifecycle.decide_retirement(self.reviewer2, self.w, request.pk, False, "No"))
        self.assertEqual(outcome, ["ok", "rejected"])
        request.refresh_from_db()
        self.assertIn(request.status, ("approved", "declined"))

    def test_r12_withdrawal_decision_racing_a_new_export(self):
        item = self.release("R12")
        request = lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")
        self.race(lambda: lifecycle.decide_retirement(self.reviewer, self.w, request.pk, True),
                  lambda: svc.publish(self.publisher, self.w, item.pk, item.number))
        item.refresh_from_db()
        # Either order is consistent: an export made before the withdrawal stays as history; none after it.
        if lifecycle.is_retired(item):
            with self.assertRaises(ValidationError):
                svc.publish(self.publisher, self.w, item.pk, item.number)

    def test_r13_two_approvers_close_one_blocking_issue(self):
        item, _rev = self.draft("R13")
        issue, _new = lifecycle.record_issue(self.owner, self.w, item.pk, "inconsistent_value", "blocking", "Check",
                                             field="width_mm")
        lifecycle.move_issue(self.operator, self.w, issue.pk, "resolution_proposed", "Drawing confirms 3.2")
        outcome = self.race(lambda: lifecycle.move_issue(self.reviewer, self.w, issue.pk, "resolved", "Confirmed"),
                            lambda: lifecycle.move_issue(self.reviewer2, self.w, issue.pk, "resolved", "Confirmed"))
        self.assertEqual(outcome, ["ok", "rejected"])
        self.assertEqual(issue.events.filter(to_status="resolved").count(), 1)

    def test_r14_the_same_finding_recorded_twice_at_once(self):
        item, _rev = self.draft("R14")
        self.race(*[lambda: lifecycle.record_issue(self.owner, self.w, item.pk, "inconsistent_value", "observation",
                                                   "Same finding", field="width_mm") for _ in range(2)])
        self.assertEqual(ProductIssue.objects.filter(item=item, status__in=ProductIssue.OPEN_STATES).count(), 1)

    def test_r15_two_versions_of_one_profile_activated_at_once(self):
        columns = [{"field": "material_id", "heading": "Part"}]
        first = profiles.create(self.owner, self.w, "dist", "Dist", "customer", "rod", columns)
        second = profiles.create(self.owner, self.w, "dist", "Dist", "customer", "rod",
                                 [*columns, {"field": "nominal_mm", "heading": "Rod"}])
        self.race(lambda: profiles.activate(self.reviewer, self.w, first.pk),
                  lambda: profiles.activate(self.reviewer2, self.w, second.pk))
        self.assertEqual(ExportProfile.objects.filter(workspace=self.ws, key="dist", status="active").count(), 1)

    def test_r16_one_knowledge_proposal_approved_twice_at_once(self):
        self.release("R16")
        item = knowledge.propose(self.operator, self.w, "alias", "ucup", "rod",
                                 {"field": "classification", "values": ["Seal"]}, "Common shop word")
        self.race(lambda: knowledge.approve(self.curator, self.w, item.pk),
                  lambda: knowledge.approve(self.curator2, self.w, item.pk))
        item.refresh_from_db()
        self.assertEqual(item.status, "active")
        self.assertEqual(KnowledgeItem.objects.filter(workspace=self.ws, key="ucup", status="active").count(), 1)

    def test_r17_the_same_relation_proposed_twice_at_once(self):
        a, b = self.release("R17-A"), self.release("R17-B")
        self.race(*[lambda: lifecycle.propose_relation(self.operator, self.w, a.pk, b.material_id, "related")
                    for _ in range(2)])
        self.assertLessEqual(ProductRelation.objects.filter(item=a, other=b, kind="related").exclude(
            status="rejected").count(), 1)

    def test_r18_two_submissions_of_one_revision(self):
        item, rev = self.draft("R18")
        outcome = self.race(lambda: svc.submit(self.operator, self.w, item.pk, rev.number),
                            lambda: svc.submit(self.operator, self.w, item.pk, rev.number))
        self.assertEqual(outcome, ["ok", "rejected"])
        self.assertEqual(Audit.objects.filter(item=item, kind="submitted").count(), 1)

    def test_r19_three_reviewers_and_one_author(self):
        reviewer3 = get_user_model().objects.create_user("t08_reviewer_three")
        Membership.objects.create(user=reviewer3, workspace=self.ws, role="reviewer")
        item, rev = self.draft("R19")
        svc.submit(self.operator, self.w, item.pk, rev.number)
        outcome = self.race(*[lambda u=u: svc.review(u, self.w, item.pk, rev.number, True)
                              for u in (self.reviewer, self.reviewer2, reviewer3)])
        self.assertEqual(outcome, ["ok", "rejected", "rejected"])
        self.assertEqual(Approval.objects.filter(revision__item=item).count(), 1)

    def test_r20_variants_of_one_reference_claim_one_code(self):
        source = self.release("R20")
        number = svc.latest_release(source).number
        outcome = self.race(*[lambda: svc.create(self.operator, self.w, "R20-V", "rod", reference_id=source.pk,
                                                 reference_number=number) for _ in range(3)])
        self.assertEqual(outcome, ["ok", "rejected", "rejected"])


class WorkflowCombinationTests(Business, TestCase):
    """20 combinations of features in one product's life."""

    def test_c01_withdrawn_reference_refused_then_replacement_used(self):
        old, new = self.release("C1-OLD"), self.release("C1-NEW")
        req = lifecycle.request_retirement(self.operator, self.w, old.pk, "retire", "superseded", replacement="C1-NEW")
        lifecycle.decide_retirement(self.reviewer, self.w, req.pk, True)
        with self.assertRaises(ValidationError):
            svc.create(self.operator, self.w, "C1-V", "rod", reference_id=old.pk,
                       reference_number=svc.latest_release(old).number)
        svc.create(self.operator, self.w, "C1-V", "rod", reference_id=new.pk,
                   reference_number=svc.latest_release(new).number)

    def test_c02_export_before_withdrawal_stays_downloadable(self):
        item = self.release("C2")
        export = svc.publish(self.publisher, self.w, item.pk, item.number)
        req = lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.w, req.pk, True)
        self.assertTrue(svc.release_file(self.publisher, self.w, export.pk)[1])

    def test_c03_reinstated_product_can_be_exported_again(self):
        item = self.release("C3")
        req = lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.w, req.pk, True)
        back = lifecycle.request_retirement(self.operator, self.w, item.pk, "reinstate", "other", note="Back in range")
        lifecycle.decide_retirement(self.reviewer, self.w, back.pk, True)
        svc.publish(self.publisher, self.w, item.pk, item.number)

    def test_c04_blocking_issue_then_independent_resolution_then_approval(self):
        item, rev = self.draft("C4")
        issue, _ = lifecycle.record_issue(self.owner, self.w, item.pk, "inconsistent_value", "blocking", "Width?",
                                          field="width_mm")
        svc.submit(self.operator, self.w, item.pk, rev.number)
        with self.assertRaises(ValidationError):
            svc.review(self.reviewer, self.w, item.pk, rev.number, True)
        lifecycle.move_issue(self.operator, self.w, issue.pk, "resolution_proposed", "Checked drawing")
        lifecycle.move_issue(self.reviewer2, self.w, issue.pk, "resolved", "Agreed")
        svc.review(self.reviewer, self.w, item.pk, rev.number, True)

    def test_c05_return_with_correction_then_resubmit_and_approve(self):
        item, rev = self.draft("C5")
        svc.submit(self.operator, self.w, item.pk, rev.number)
        svc.review(self.reviewer, self.w, item.pk, rev.number, False, "Width looks wrong")
        again = svc.save(self.operator, self.w, item.pk, rev.number, {"width_mm": "3.3"}, True)
        svc.submit(self.operator, self.w, item.pk, again.number)
        svc.review(self.reviewer, self.w, item.pk, again.number, True)

    def test_c06_profile_export_then_profile_retired_keeps_the_file(self):
        item = self.release("C6")
        draft = profiles.create(self.owner, self.w, "c6", "C6", "customer", "rod",
                                [{"field": "material_id", "heading": "Part"}])
        profiles.activate(self.reviewer, self.w, draft.pk)
        export = svc.publish(self.publisher, self.w, item.pk, item.number, "customer", profile_id=draft.pk)
        profiles.retire(self.owner, self.w, draft.pk)
        self.assertTrue(svc.release_file(self.publisher, self.w, export.pk)[1])
        with self.assertRaises((ValidationError, PermissionDenied)):
            svc.publish(self.publisher, self.w, item.pk, item.number, "customer", profile_id=draft.pk)

    def test_c07_new_revision_of_an_approved_product_keeps_the_released_one(self):
        item = self.release("C7")
        released = svc.latest_release(item).number
        svc.save(self.operator, self.w, item.pk, item.number, {"width_mm": "4.4"}, True)
        item.refresh_from_db()
        self.assertEqual(svc.latest_release(item).number, released)

    def test_c08_variant_copies_reuse_fields_only(self):
        source = self.release("C8")
        variant = svc.create(self.operator, self.w, "C8-V", "rod", reference_id=source.pk,
                             reference_number=svc.latest_release(source).number)
        facts = variant.revisions.get(number=variant.number).facts
        self.assertEqual(facts.get("grade"), ROD["grade"])
        self.assertFalse(facts.get("nominal_mm"))
        self.assertFalse(facts.get("drawing"))

    def test_c09_relation_does_not_imply_equivalence(self):
        a, b = self.release("C9-A"), self.release("C9-B")
        relation = lifecycle.propose_relation(self.operator, self.w, a.pk, b.material_id, "related")
        lifecycle.decide_relation(self.reviewer, self.w, relation.pk, "confirm")
        rows = lifecycle.relations_of(a)
        self.assertTrue(rows and all("equivalent" not in str(r).lower() for r in rows))

    def test_c10_knowledge_approved_then_retired(self):
        self.release("C10")
        item = knowledge.propose(self.operator, self.w, "alias", "wipe", "rod",
                                 {"field": "classification", "values": ["Seal"]}, "Shop word")
        knowledge.approve(self.curator, self.w, item.pk)
        self.assertIn("wipe", knowledge.resolve_words(self.w, ["wipe"], "rod")[1])
        knowledge.retire(self.curator, self.w, item.pk)
        self.assertNotIn("wipe", knowledge.resolve_words(self.w, ["wipe"], "rod")[1])

    def test_c11_knowledge_proposer_cannot_approve(self):
        self.release("C11")
        item = knowledge.propose(self.owner, self.w, "alias", "buff", "rod",
                                 {"field": "classification", "values": ["Seal"]}, "Shop word")
        with self.assertRaises((PermissionDenied, ValidationError)):
            knowledge.approve(self.owner, self.w, item.pk)

    def test_c12_issue_on_a_withdrawn_product_is_kept_as_history(self):
        item = self.release("C12")
        req = lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.w, req.pk, True)
        issue, _ = lifecycle.record_issue(self.owner, self.w, item.pk, "inconsistent_value", "observation", "Old note",
                                          field="width_mm")
        self.assertTrue(issue.pk)

    def test_c13_cross_business_product_never_visible(self):
        item = self.release("C13")
        other = Workspace.objects.create(name="Other business")
        stranger = get_user_model().objects.create_user("t08_stranger")
        Membership.objects.create(user=stranger, workspace=other, role="owner")
        with self.assertRaises((PermissionDenied, ValidationError, Item.DoesNotExist)):
            svc.detail(stranger, self.w, item.pk)

    def test_c14_author_of_any_revision_in_the_cycle_cannot_approve(self):
        item, first = self.draft("C14")
        svc.submit(self.operator, self.w, item.pk, first.number)
        Membership.objects.filter(user=self.operator, workspace=self.ws).update(role="reviewer")
        with self.assertRaises(PermissionDenied):
            svc.review(self.operator, self.w, item.pk, first.number, True)

    def test_c15_publish_twice_records_both_and_both_download(self):
        item = self.release("C15")
        first = svc.publish(self.publisher, self.w, item.pk, item.number)
        second = svc.publish(self.publisher, self.w, item.pk, item.number)
        for export in {first.pk, second.pk}:
            self.assertTrue(svc.release_file(self.publisher, self.w, export)[1])

    def test_c16_import_then_verify_submit_approve(self):
        from .contract import HEADERS
        from .workbook import write_workbook
        data = write_workbook([dict(material_id="000155", family="rod", **ROD)], HEADERS)
        batch = svc.stage(self.steward, self.w, data)
        svc.confirm(self.steward, self.w, batch.pk)
        item = Item.objects.get(workspace=self.ws, material_id="000155")
        rev = svc.save(self.operator, self.w, item.pk, item.number, {}, True)
        svc.submit(self.operator, self.w, item.pk, rev.number, _existing_catalogue=True)
        svc.review(self.reviewer, self.w, item.pk, rev.number, True)

    def test_c17_duplicate_decision_recorded_for_a_pair(self):
        a, b = self.release("C17-A"), self.release("C17-B")
        decision = lifecycle.decide_duplicate(self.reviewer, self.w, a.pk, b.material_id, "distinct",
                                              "Different drawings")
        self.assertTrue(decision.pk)

    def test_c18_withdrawal_needs_an_approved_product(self):
        item, _rev = self.draft("C18")
        with self.assertRaises(ValidationError):
            lifecycle.request_retirement(self.operator, self.w, item.pk, "retire", "discontinued")

    def test_c19_observation_issue_does_not_block_and_is_listed(self):
        item, rev = self.draft("C19")
        lifecycle.record_issue(self.owner, self.w, item.pk, "inconsistent_value", "observation", "Note",
                               field="width_mm")
        svc.submit(self.operator, self.w, item.pk, rev.number, _existing_catalogue=True)
        svc.review(self.reviewer, self.w, item.pk, rev.number, True)
        self.assertEqual(len(lifecycle.open_issues(item)), 1)

    def test_c20_export_profile_column_order_is_kept(self):
        from io import BytesIO
        from openpyxl import load_workbook
        item = self.release("C20")
        draft = profiles.create(self.owner, self.w, "c20", "C20", "customer", "rod",
                                [{"field": "nominal_mm", "heading": "Rod"}, {"field": "material_id", "heading": "Part"}])
        profiles.activate(self.reviewer, self.w, draft.pk)
        export = svc.publish(self.publisher, self.w, item.pk, item.number, "customer", profile_id=draft.pk)
        headers = next(load_workbook(BytesIO(svc.release_file(self.publisher, self.w, export.pk)[1])).active.values)
        self.assertEqual(headers[:2], ("Rod", "Part"))
