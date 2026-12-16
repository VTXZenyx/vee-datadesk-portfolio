"""T02 (Session 25): a labelled deterministic validation matrix, one row per rule or workflow case.

Each row: requirement, input, expected outcome, reason. Developer-labelled on fictional data (not customer-approved).
Cell and family rows are checked through the same validators the forms, imports and assistant use; workflow rows go
through the services the pages call.
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from . import families, lifecycle, profiles, services as svc
from .contract import validate_cell
from .models import Item, Membership, Workspace
from .test_services import ROD

OK, BAD = "valid", "invalid"

# (requirement, field, value, expected, reason)
CELL_CASES = [
    ("DD01/BR01", "material_id", "000073", OK, "leading zeros kept exactly"),
    ("DD01/BR01", "material_id", "RS-100001", OK, "ordinary code"),
    ("DD01/BR01", "material_id", "ÖL-Δ-7", OK, "Unicode identifier kept exactly"),
    ("DD01/BR01", "material_id", "", BAD, "identifier is required as exact text"),
    ("DD01/BR01", "material_id", "N/A", BAD, "a state marker is not an identifier"),
    ("DD01/BR01", "material_id", " RS-1", BAD, "leading space would change identity"),
    ("DD01", "family", "rod", OK, "built-in family"),
    ("DD01", "family", "bolt", BAD, "not a built-in contract family"),
    ("DD05", "nominal_mm", "18", OK, "positive integer millimetres"),
    ("DD05", "nominal_mm", "10.125", OK, "three decimal places"),
    ("DD05", "nominal_mm", "10.1255", BAD, "more than three decimal places"),
    ("DD05", "nominal_mm", "0", BAD, "must be positive"),
    ("DD05", "nominal_mm", "-5", BAD, "negative size"),
    ("DD05", "nominal_mm", "18 mm", BAD, "unit text in a numeric cell"),
    ("DD05", "nominal_mm", "18,5", BAD, "comma decimal is ambiguous"),
    ("DD05", "outer_mm", "1e3", BAD, "scientific notation"),
    ("DD05", "width_mm", "?", OK, "unknown is an explicit state marker"),
    ("DD05", "width_mm", "N/A", OK, "not applicable is an explicit state marker"),
    ("DD06", "classification", "=SUM(A1)", BAD, "formula characters in descriptive text"),
    ("DD06", "classification", "+cmd", BAD, "formula characters in descriptive text"),
    ("DD06", "grade", "@x", BAD, "formula characters in descriptive text"),
    ("DD06", "grade", "N70", OK, "ordinary grade"),
    ("DD06", "classification", "U-cup rod seal", OK, "ordinary classification"),
    ("DD06", "drawing", "DRW​-1", BAD, "invisible format character"),
    ("DD06", "notes", "x" * 501, BAD, "longer than the notes limit"),
    ("DD06", "grade", "x" * 97, BAD, "longer than the field limit"),
    ("BR08", "pack", "10", OK, "whole pack quantity"),
    ("BR08", "pack", "0", BAD, "pack quantity starts at 1"),
    ("BR08", "pack", "2.5", BAD, "pack is a whole number"),
    ("DD15", "cost", "12.50", OK, "NZD with two decimals"),
    ("DD15", "cost", "12.505", BAD, "more than two decimals"),
    ("DD15", "cost", "-1", BAD, "negative cost"),
    ("BR01", "supplier", "=AX-1", OK, "supplier references are kept exactly as issued"),
]

# (requirement, family, field, value, expected, reason) for configured families (owner-defined schemas)
FAMILY_CASES = [
    ("DD08", "bolt", "thread", "M8", OK, "allowed choice"),
    ("DD08", "bolt", "thread", "M9", BAD, "not an allowed choice"),
    ("DD08", "bolt", "thread", "m8", BAD, "choices are exact"),
    ("DD08", "bolt", "length_mm", "25", OK, "decimal length"),
    ("DD08", "bolt", "length_mm", "25.5", OK, "decimal length"),
    ("DD08", "bolt", "length_mm", "25mm", BAD, "unit text in a numeric field"),
    ("DD08", "bolt", "length_mm", "-25", BAD, "negative length"),
    ("DD08", "bolt", "strength", "8.8", OK, "allowed strength grade"),
    ("DD08", "bolt", "strength", "9.9", BAD, "not an allowed grade"),
    ("DD08", "bolt", "supplier_code", "=KWF-1", OK, "supplier codes kept exactly"),
    ("DD08", "bolt", "alt_names", "=cmd", BAD, "formula characters in text"),
    ("DD08", "bolt", "colour", "red", BAD, "not a field of the family"),
    ("DD08", "washer", "thickness_mm", "1.6", OK, "decimal thickness"),
    ("DD08", "nut", "strength", "8", OK, "allowed property class"),
    ("DD08", "nut", "pitch_mm", "?", OK, "unknown state marker"),
]


class ValidationMatrixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional matrix business")
        for role in ("operator", "reviewer", "publisher", "steward", "owner"):
            user = User.objects.create_user(f"matrix_{role}")
            Membership.objects.create(user=user, workspace=cls.ws, role=role)
            setattr(cls, role, user)
        cls.second_reviewer = User.objects.create_user("matrix_reviewer_two")
        Membership.objects.create(user=cls.second_reviewer, workspace=cls.ws, role="reviewer")
        families.install(cls.ws.pk, families.TEMPLATES["fasteners"])

    def test_cell_rules(self):
        for requirement, field, value, expected, reason in CELL_CASES:
            with self.subTest(requirement=requirement, field=field, value=value[:20], reason=reason):
                try:
                    validate_cell(field, value)
                    outcome = OK
                except ValueError:
                    outcome = BAD
                self.assertEqual(outcome, expected)

    def test_configured_family_rules(self):
        for requirement, family, field, value, expected, reason in FAMILY_CASES:
            with self.subTest(requirement=requirement, family=family, field=field, value=value, reason=reason):
                self.assertEqual(OK if families.check(family, field, value) is None else BAD, expected)

    def test_configured_cross_field_rules(self):
        base = {"thread": "M8", "inner_mm": "8.4", "thickness_mm": "1.6", "material": "Steel", "finish": "Plain",
                "supplier_code": "X"}
        for outer, expected in (("16", OK), ("8.4", BAD), ("7", BAD)):
            with self.subTest(outer=outer):
                conflicts = [i for i in families.assess("washer", {**base, "outer_mm": outer}) if i["kind"] == "conflict"]
                self.assertEqual(OK if not conflicts else BAD, expected)
        missing = [i["field"] for i in families.assess("bolt", {"thread": "M8"}) if i["kind"] == "missing"]
        self.assertIn("length_mm", missing)                           # required fields are reported
        unknown = [i for i in families.assess("bolt", {"thread": "M8", "length_mm": "?"}) if i["kind"] == "unknown"]
        self.assertTrue(unknown)                                      # "?" is never accepted for a required field

    # ---------------------------------------------------------------- workflow rows (one test per labelled case)
    def draft(self, code, values=ROD):
        item = svc.create(self.operator, self.ws.pk, code, "rod")
        return item, svc.save(self.operator, self.ws.pk, item.pk, 1, values, True)

    def release(self, code):
        item, rev = self.draft(code)
        svc.submit(self.operator, self.ws.pk, item.pk, rev.number)
        svc.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        return item

    def test_wf01_unverified_revision_cannot_be_submitted(self):
        item = svc.create(self.operator, self.ws.pk, "M-01", "rod")
        rev = svc.save(self.operator, self.ws.pk, item.pk, 1, ROD, False)
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.ws.pk, item.pk, rev.number)

    def test_wf02_incomplete_revision_cannot_be_submitted(self):
        item, rev = self.draft("M-02", {**ROD, "width_mm": ""})
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.ws.pk, item.pk, rev.number)

    def test_wf03_author_cannot_approve_own_revision(self):
        Membership.objects.filter(user=self.operator, workspace=self.ws).update(role="steward")
        item, rev = self.draft("M-03")
        svc.submit(self.operator, self.ws.pk, item.pk, rev.number)
        Membership.objects.filter(user=self.operator, workspace=self.ws).update(role="reviewer")
        with self.assertRaises(PermissionDenied):
            svc.review(self.operator, self.ws.pk, item.pk, rev.number, True)

    def test_wf04_unapproved_revision_cannot_be_exported(self):
        item, rev = self.draft("M-04")
        with self.assertRaises((ValidationError, PermissionDenied)):
            svc.publish(self.publisher, self.ws.pk, item.pk, rev.number)

    def test_wf05_duplicate_identifier_is_refused(self):
        svc.create(self.operator, self.ws.pk, "M-05", "rod")
        with self.assertRaises(ValidationError):
            svc.create(self.operator, self.ws.pk, "M-05", "rod")

    def test_wf06_identifiers_are_exact_including_case(self):
        # BR01: identifiers are kept exactly as issued, so a case variant is a different identifier for the services;
        # the assistant warns about it before creating (engine._identity_problem).
        first = svc.create(self.operator, self.ws.pk, "m-06", "rod")
        second = svc.create(self.operator, self.ws.pk, "M-06", "rod")
        self.assertNotEqual(first.material_id, second.material_id)

    def test_wf07_editing_an_approved_product_starts_a_new_unapproved_revision(self):
        item = self.release("M-07")
        rev = svc.save(self.operator, self.ws.pk, item.pk, item.number, {"width_mm": "3.3"}, True)
        item.refresh_from_db()
        self.assertEqual(item.status, "draft")
        self.assertGreater(rev.number, svc.latest_release(item).number)
        self.assertIsNotNone(svc.latest_release(item))               # the approved revision stays released

    def test_wf08_stale_expected_revision_is_refused(self):
        item, rev = self.draft("M-08")
        svc.save(self.operator, self.ws.pk, item.pk, rev.number, {"width_mm": "3.3"}, True)
        with self.assertRaises(ValidationError):
            svc.save(self.operator, self.ws.pk, item.pk, rev.number, {"width_mm": "4.4"}, True)

    def test_wf09_withdrawn_product_cannot_be_a_reference(self):
        item = self.release("M-09")
        request = lifecycle.request_retirement(self.operator, self.ws.pk, item.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        with self.assertRaises(ValidationError):
            svc.create(self.operator, self.ws.pk, "M-09B", "rod", reference_id=item.pk,
                       reference_number=svc.latest_release(item).number)

    def test_wf10_withdrawn_product_cannot_be_exported_again(self):
        item = self.release("M-10")
        request = lifecycle.request_retirement(self.operator, self.ws.pk, item.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        with self.assertRaises(ValidationError):
            svc.publish(self.publisher, self.ws.pk, item.pk, item.number)

    def test_wf11_requester_cannot_decide_their_own_withdrawal(self):
        item = self.release("M-11")
        request = lifecycle.request_retirement(self.owner, self.ws.pk, item.pk, "retire", "discontinued")
        with self.assertRaises(PermissionDenied):
            lifecycle.decide_retirement(self.owner, self.ws.pk, request.pk, True)

    def test_wf12_product_with_an_open_revision_cannot_be_withdrawn(self):
        item = self.release("M-12")
        svc.save(self.operator, self.ws.pk, item.pk, item.number, {"width_mm": "3.3"}, True)
        with self.assertRaises(ValidationError):
            lifecycle.request_retirement(self.operator, self.ws.pk, item.pk, "retire", "discontinued")

    def test_wf13_blocking_issue_blocks_approval(self):
        item, rev = self.draft("M-13")
        issue, _new = lifecycle.record_issue(self.owner, self.ws.pk, item.pk, "inconsistent_value", "blocking",
                                             "Width check", field="width_mm")
        svc.submit(self.operator, self.ws.pk, item.pk, rev.number)
        with self.assertRaises(ValidationError):
            svc.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        lifecycle.move_issue(self.operator, self.ws.pk, issue.pk, "resolution_proposed", "Drawing confirms 3.2")
        lifecycle.move_issue(self.second_reviewer, self.ws.pk, issue.pk, "resolved", "Confirmed against the drawing")
        svc.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)       # approved once resolved

    def test_wf14_observation_does_not_block_approval(self):
        item, rev = self.draft("M-14")
        lifecycle.record_issue(self.owner, self.ws.pk, item.pk, "inconsistent_value", "observation", "Check later",
                               field="width_mm")
        svc.submit(self.operator, self.ws.pk, item.pk, rev.number)
        svc.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)

    def test_wf15_blocking_issue_resolution_needs_an_approver(self):
        item, _rev = self.draft("M-15")
        issue, _new = lifecycle.record_issue(self.owner, self.ws.pk, item.pk, "inconsistent_value", "blocking", "Check",
                                             field="width_mm")
        with self.assertRaises(PermissionDenied):
            lifecycle.move_issue(self.operator, self.ws.pk, issue.pk, "resolved", "fixed")

    def test_wf16_resolution_proposer_cannot_close_a_blocking_issue(self):
        item, _rev = self.draft("M-16")
        issue, _new = lifecycle.record_issue(self.owner, self.ws.pk, item.pk, "inconsistent_value", "blocking", "Check",
                                             field="width_mm")
        lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "resolution_proposed", "Drawing confirms 3.2")
        with self.assertRaises(PermissionDenied):
            lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "resolved", "Done")
        lifecycle.move_issue(self.second_reviewer, self.ws.pk, issue.pk, "resolved", "Confirmed independently")

    def test_wf17_customer_profile_cannot_select_restricted_or_internal_fields(self):
        for column in ("cost", "notes", "drawing", "supplier"):
            with self.subTest(column=column), self.assertRaises(ValidationError):
                profiles.create(self.owner, self.ws.pk, f"p-{column}", "P", "customer", "rod",
                                [{"field": "material_id", "heading": "Part"}, {"field": column, "heading": "X"}])

    def test_wf18_profile_author_cannot_activate_it(self):
        draft = profiles.create(self.owner, self.ws.pk, "p-ok", "P", "customer", "rod",
                                [{"field": "material_id", "heading": "Part"}])
        with self.assertRaises(PermissionDenied):
            profiles.activate(self.owner, self.ws.pk, draft.pk)

    def test_wf19_export_needs_the_export_permission(self):
        item = self.release("M-19")
        with self.assertRaises(PermissionDenied):
            svc.publish(self.reviewer, self.ws.pk, item.pk, item.number)

    def test_wf20_customer_export_contains_customer_fields_only(self):
        from io import BytesIO
        from openpyxl import load_workbook
        item = self.release("M-20")
        export = svc.publish(self.publisher, self.ws.pk, item.pk, item.number)
        _name, payload = svc.release_file(self.publisher, self.ws.pk, export.pk)
        headers = next(load_workbook(BytesIO(payload)).active.values)
        self.assertFalse({"cost", "notes", "drawing", "drawing_rev", "supplier"} & set(headers))

    def test_wf21_another_business_cannot_see_or_change_a_product(self):
        other = Workspace.objects.create(name="Other fictional business")
        stranger = get_user_model().objects.create_user("matrix_stranger")
        Membership.objects.create(user=stranger, workspace=other, role="owner")
        item = self.release("M-21")
        with self.assertRaises((PermissionDenied, Item.DoesNotExist, ValidationError)):
            svc.detail(stranger, self.ws.pk, item.pk)
        with self.assertRaises((PermissionDenied, ValidationError)):
            lifecycle.request_retirement(stranger, other.pk, item.pk, "retire", "discontinued")

    def test_wf22_configured_value_outside_the_schema_is_refused_on_save(self):
        item = svc.create(self.operator, self.ws.pk, "M-22", "bolt")
        with self.assertRaises(ValidationError):
            svc.save(self.operator, self.ws.pk, item.pk, 1, {"thread": "M9"}, True)

    def test_wf23_short_description_over_the_limit_is_reported_not_cut(self):
        item, rev = self.draft("M-23", {**ROD, "grade": "FICTIONAL-EXTRA-LONG-GRADE-NAME-2026"})
        self.assertTrue(any("Short description" in str(i) for i in rev.issues))
        with self.assertRaises(ValidationError):
            svc.submit(self.operator, self.ws.pk, item.pk, rev.number)
