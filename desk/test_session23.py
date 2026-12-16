"""Session 23 (D-118 to D-127): objective arbitration, first-class clarification, execution receipts and the
objective ledger; product retirement, historical issues (with the labelled T11 set), duplicate decisions and
product relationships; database guards and permissions.

All data is fictional. The OpenAI HTTP boundary is patched (no network)."""
import json
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from . import catalogue, finder, lifecycle, services
from .ai import objectives
from .ai.engine import load_state
from .ai.intent import understand
from .history_issues import findings
from .models import (Audit, DuplicateDecision, IssueEvent, Item, Membership, ProductIssue, ProductRelation,
                     Retirement, Revision)
from .test_agent import AgentFixture, answer, call_body
from .test_engine import LOCAL


def item(ws, code):
    return Item.objects.get(workspace=ws, material_id=code)


class Reviewer:
    """A second approver account (owner_ana is the fixture's owner; this one has approval only)."""

    @classmethod
    def make(cls, ws, name="reviewer_cat"):
        user = get_user_model().objects.create_user(name)
        Membership.objects.create(workspace=ws, user=user, role="reviewer")
        return user


# ------------------------------------------------------------------------------------------------------------
class ObjectiveArbitrationTests(AgentFixture):
    def test_plan_from_a_named_product_is_not_a_search_offline(self):
        conversation = self.start()
        reply = self.say(conversation, "Start planning a rod seal from QA-RS-4001")
        state = load_state(conversation)
        self.assertEqual((state.reference or {}).get("material_id"), "QA-RS-4001", reply.text)
        self.assertNotEqual(reply.data.get("intent"), "search")

    def test_a_contested_label_never_pre_runs_its_own_step(self):
        conversation = self.start()
        seen = {}

        def script(body, outputs):
            seen.setdefault("first_calls", [o for o in outputs])
            return answer("Which product should I start from?")
        self.talk(conversation, "Start planning a rod seal from QA-RS-4001", script, DATADESK_AI_EVERY_TURN=True)
        # Relabelled from a search; contested, so DataDesk ran no search of its own before the model.
        self.assertFalse(any("results_in_order" in o for o in seen["first_calls"]))

    def test_contested_detects_a_label_covering_none_of_the_objectives(self):
        state = load_state(self.start())
        u = understand("Is there an agreed name we use for wipers when we describe them?", state)
        analysis = objectives.analyse("Is there an agreed name we use for wipers when we describe them?", u, state)
        if u.intent == "describe":
            self.assertTrue(objectives.contested(u, analysis))
            self.assertEqual(objectives.reconcile(u, analysis, state, "x").intent, "conventions")
        self.assertIn("naming", analysis.objectives)


class ClarificationTests(AgentFixture):
    def test_ambiguous_earlier_list_choice_is_asked_then_continued_with_the_original_change(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 63 mm")
        self.say(conversation, "now gaskets around 20 mm")
        asked = self.say(conversation, "go back to the rod seals and start a new one from the compact N90 one, 1 mm wider")
        self.assertEqual(asked.data["intent"], "clarify")
        self.assertEqual(asked.data["clarification"]["kind"], "reference")
        self.assertLessEqual({"QA-RS-6300", "QA-RS-6301"}, set(asked.data["clarification"]["candidates"]))
        self.assertIsNone(load_state(conversation).reference)
        answered = self.say(conversation, "QA-RS-6301")
        state = load_state(conversation)
        self.assertEqual(state.reference["material_id"], "QA-RS-6301")
        self.assertEqual(answered.data["clarified"]["chosen"], "QA-RS-6301")
        self.assertIn("10.5", answered.text)      # 9.5 + 1 mm from the original request, calculated by DataDesk

    def test_missing_reference_is_asked_and_the_answer_continues_the_request(self):
        conversation = self.start()
        asked = self.say(conversation, "Make a new one like the last one we did")
        self.assertEqual(asked.data["clarification"]["kind"], "missing_reference")
        self.say(conversation, "QA-RS-4000")
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-4000")

    def test_a_new_request_lapses_the_clarification(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 63 mm")
        self.say(conversation, "now gaskets around 20 mm")
        self.say(conversation, "go back to the rod seals and start a new one from the compact N90 one")
        reply = self.say(conversation, "show me gaskets around 50 mm")
        self.assertNotIn("clarified", reply.data)
        self.assertIsNone(load_state(conversation).reference)

    def test_a_withdrawn_candidate_is_never_continued_with(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 63 mm")
        self.say(conversation, "now gaskets around 20 mm")
        self.say(conversation, "go back to the rod seals and start a new one from the compact N90 one")
        reviewer = Reviewer.make(self.ws)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item(self.ws, "QA-RS-6301").pk, "retire",
                                               "duplicate", replacement="QA-RS-6300")
        lifecycle.decide_retirement(reviewer, self.ws.pk, request.pk, True)
        self.say(conversation, "QA-RS-6301")
        self.assertNotEqual((load_state(conversation).reference or {}).get("material_id"), "QA-RS-6301")

    def test_model_led_ambiguity_is_recorded_and_the_answer_continues(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 63 mm")

        def script(body, outputs):
            if not outputs or "error" not in outputs[-1]:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": "the compact N90 one", "changes": [],
                                                   "new_code": None}))
            return answer("Several seals fit that description. Which one do you mean?")
        asked = self.talk(conversation, "plan a new seal from the compact N90 one", script)
        self.assertEqual(asked.data["clarification"]["kind"], "reference")
        self.assertLessEqual({"QA-RS-6300", "QA-RS-6301"}, {r["material_id"] for r in asked.data["results"]})
        self.assertIsNone(load_state(conversation).reference)
        self.talk(conversation, "the QA-RS-6300 one please", lambda b, o: answer("unused"))
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-6300")


class ReceiptTests(AgentFixture):
    def test_a_product_step_that_changed_nothing_cannot_support_a_change_claim(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "changes": [], "new_code": None}))
            return answer("Done - I've changed the width as you asked.")
        reply = self.talk(conversation, "can you sort the width out for me", script)
        self.assertNotEqual(reply.data.get("worded_by"), "ai")
        self.assertNotIn("I've changed the width", reply.text)

    def test_ledger_reports_each_objective(self):
        conversation = self.start()
        reply = self.talk(conversation, "got any rod seals around 18 mm? and how do we normally code new ones?",
                          lambda b, o: answer("Here are the closest, and the code pattern is in the notes."))
        ledger = reply.data.get("objectives", {})
        self.assertEqual(ledger.get("search"), "done")
        self.assertEqual(ledger.get("naming"), "done")


# ------------------------------------------------------------------------------------------------------------
class RetirementTests(AgentFixture):
    def setUp(self):
        super().setUp()
        self.reviewer = Reviewer.make(self.ws)

    def retire(self, code, replacement=""):
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item(self.ws, code).pk, "retire",
                                               "superseded" if replacement else "discontinued", replacement=replacement)
        return lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)

    def test_requester_cannot_decide_and_database_enforces_independence(self):
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item(self.ws, "QA-RS-4000").pk, "retire",
                                               "discontinued")
        with self.assertRaises(PermissionDenied):
            lifecycle.decide_retirement(self.employee, self.ws.pk, request.pk, True)   # no approve capability
        lifecycle.cancel_retirement(self.employee, self.ws.pk, request.pk)
        owner_request = lifecycle.request_retirement(self.owner, self.ws.pk, item(self.ws, "QA-RS-4001").pk, "retire",
                                                     "discontinued")
        with self.assertRaises(PermissionDenied):
            lifecycle.decide_retirement(self.owner, self.ws.pk, owner_request.pk, True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Retirement.objects.filter(pk=owner_request.pk).update(status="approved", decided_by=self.owner,
                                                                    decided_at="2026-12-03T00:00:00Z")

    def test_lifecycle_changes_only_with_an_approved_decision(self):
        target = item(self.ws, "QA-RS-4000")
        with self.assertRaises(Exception), transaction.atomic():
            Item.objects.filter(pk=target.pk).update(lifecycle="retired")
        self.retire("QA-RS-4000")
        target.refresh_from_db()
        self.assertEqual(target.lifecycle, "retired")
        kinds = list(Audit.objects.filter(item=target).values_list("kind", flat=True))
        self.assertIn("retirement_requested", kinds)
        self.assertIn("retired", kinds)
        self.assertTrue(Revision.objects.filter(item=target, approval__isnull=False).exists())   # history kept

    def test_withdrawn_products_are_not_reused_revised_approved_or_exported(self):
        self.retire("QA-RS-1801", replacement="QA-RS-1800")
        target = item(self.ws, "QA-RS-1801")
        results = finder.find(self.employee, self.ws.pk, finder.Criteria(near="18", family="rod"))["results"]
        self.assertNotIn("QA-RS-1801", [r["material_id"] for r in results])
        self.assertFalse(catalogue.released_revisions(self.ws.pk).filter(item=target).exists())
        with self.assertRaises(ValidationError):
            services.create(self.employee, self.ws.pk, "QA-NEW-1", "rod", reference_id=target.pk)
        with self.assertRaises(ValidationError):
            services.save(self.employee, self.ws.pk, target.pk, target.number, {"width_mm": "6"}, True)
        with self.assertRaises(ValidationError):
            services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer")
        # Exact code still finds it as history, flagged; the default catalogue list hides it.
        found = catalogue.search(self.employee, self.ws.pk, catalogue.CatalogueQuery(q="QA-RS-1801"))["results"]
        self.assertEqual([(r["material_id"], r["retired"]) for r in found], [("QA-RS-1801", True)])
        listed = catalogue.search(self.employee, self.ws.pk, catalogue.CatalogueQuery(q="QA-RS-18"))["results"]
        self.assertNotIn("QA-RS-1801", [r["material_id"] for r in listed])
        withdrawn = catalogue.search(self.employee, self.ws.pk, catalogue.CatalogueQuery(lifecycle="retired"))["results"]
        self.assertEqual([r["material_id"] for r in withdrawn], ["QA-RS-1801"])

    def test_assistant_refuses_a_withdrawn_reference_and_names_the_replacement(self):
        self.retire("QA-RS-1801", replacement="QA-RS-1800")
        conversation = self.start()
        reply = self.say(conversation, "Start a new rod seal based on QA-RS-1801")
        self.assertIn("withdrawn", reply.text)
        self.assertIn("QA-RS-1800", reply.text)
        self.assertNotEqual((load_state(conversation).reference or {}).get("material_id"), "QA-RS-1801")
        lookup = self.say(self.start(), "QA-RS-1801")
        self.assertIn("withdrawn", lookup.text)

    def test_open_revision_blocks_withdrawal_and_a_late_revision_blocks_the_decision(self):
        target = item(self.ws, "QA-RS-2000")
        request = lifecycle.request_retirement(self.employee, self.ws.pk, target.pk, "retire", "discontinued")
        services.save(self.employee, self.ws.pk, target.pk, target.number, {"width_mm": "5"}, False)
        with self.assertRaises(ValidationError):
            lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, False, "open revision")
        with self.assertRaises(ValidationError):
            lifecycle.request_retirement(self.employee, self.ws.pk, target.pk, "retire", "discontinued")

    def test_reinstatement_restores_eligibility(self):
        self.retire("QA-RS-4002")
        target = item(self.ws, "QA-RS-4002")
        request = lifecycle.request_retirement(self.employee, self.ws.pk, target.pk, "reinstate", "data_error")
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        target.refresh_from_db()
        self.assertEqual(target.lifecycle, "active")
        self.assertTrue(catalogue.released_revisions(self.ws.pk).filter(item=target).exists())

    def test_retirement_records_are_append_only(self):
        decision = self.retire("QA-RS-1900")
        with self.assertRaises(Exception), transaction.atomic():
            Retirement.objects.filter(pk=decision.pk).update(note="changed")
        with self.assertRaises(Exception), transaction.atomic():
            Retirement.objects.filter(pk=decision.pk).delete()

    def test_other_business_cannot_touch_this_product(self):
        with self.assertRaises(PermissionDenied):
            lifecycle.request_retirement(self.stranger, self.other.pk, item(self.ws, "QA-RS-4000").pk, "retire",
                                         "discontinued")
        with self.assertRaises(PermissionDenied):
            lifecycle.request_retirement(self.stranger, self.ws.pk, item(self.ws, "QA-RS-4000").pk, "retire",
                                         "discontinued")

    def test_product_page_controls_follow_permissions(self):
        target = item(self.ws, "QA-RS-4000")
        url = reverse("governance", args=[self.ws.pk, target.pk])
        self.client.force_login(self.reviewer)
        response = self.client.post(url, {"action": "retire_request", "reason": "discontinued"})
        self.assertEqual(response.status_code, 403)
        self.client.force_login(self.employee)
        response = self.client.post(url, {"action": "retire_request", "reason": "discontinued"})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(reverse("item", args=[self.ws.pk, target.pk]))
        self.assertContains(page, "Withdrawal requested")
        self.assertNotContains(page, 'value="retire_decide"')       # the requester never sees a decide button
        self.client.force_login(self.reviewer)
        page = self.client.get(reverse("item", args=[self.ws.pk, target.pk]))
        self.assertContains(page, 'value="retire_decide"')


# ------------------------------------------------------------------------------------------------------------
class IssueTests(AgentFixture):
    def setUp(self):
        super().setUp()
        self.reviewer = Reviewer.make(self.ws)

    def test_issue_lifecycle_dedupe_and_approver_rules(self):
        target = item(self.ws, "QA-RS-3200")
        issue, new = lifecycle.record_issue(self.employee, self.ws.pk, target.pk, "inconsistent_value", "blocking",
                                            "Outer diameter disagrees with the drawing")
        again, new_again = lifecycle.record_issue(self.employee, self.ws.pk, target.pk, "inconsistent_value", "blocking",
                                                  "Outer diameter disagrees with the drawing")
        self.assertTrue(new)
        self.assertFalse(new_again)
        self.assertEqual(issue.pk, again.pk)
        lifecycle.move_issue(self.employee, self.ws.pk, issue.pk, "resolution_proposed", "Drawing rev B confirms 40")
        with self.assertRaises(PermissionDenied):
            lifecycle.move_issue(self.employee, self.ws.pk, issue.pk, "resolved", "fixed")   # no approve capability
        with self.assertRaises(ValidationError):
            lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "resolved", "")        # note required
        lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "resolved", "Checked against drawing rev B")
        with self.assertRaises(ValidationError):
            lifecycle.move_issue(self.employee, self.ws.pk, issue.pk, "open", "")             # reopen needs reason
        lifecycle.move_issue(self.employee, self.ws.pk, issue.pk, "open", "Supplier sheet says 41")
        self.assertEqual(list(issue.events.values_list("to_status", flat=True)),
                         ["open", "resolution_proposed", "resolved", "open"])
        with self.assertRaises(Exception), transaction.atomic():
            IssueEvent.objects.filter(issue=issue).update(note="rewritten")

    def test_the_proposer_of_a_resolution_cannot_close_a_blocking_issue(self):
        target = item(self.ws, "QA-RS-3200")
        issue, _ = lifecycle.record_issue(self.owner, self.ws.pk, target.pk, "unit_suspect", "blocking", "Width 50 mm?")
        lifecycle.move_issue(self.owner, self.ws.pk, issue.pk, "resolution_proposed", "Should be 5.0")
        with self.assertRaises(PermissionDenied):
            lifecycle.move_issue(self.owner, self.ws.pk, issue.pk, "accepted", "fine")
        lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "accepted", "Documented exception, rev A drawing")

    def test_closing_an_issue_never_validates_a_record(self):
        target = item(self.ws, "QA-RS-1803")        # historical import, unverified
        before = target.revisions.get(number=target.number).issues
        created = lifecycle.scan_item(self.owner, self.ws.pk, target)
        for issue in target.data_issues.all():
            lifecycle.move_issue(self.reviewer, self.ws.pk, issue.pk, "closed", "reviewed")
        self.assertEqual(target.revisions.get(number=target.number).issues, before)
        self.assertGreaterEqual(created, 0)

    def test_assistant_explains_open_issues_on_lookup(self):
        target = item(self.ws, "QA-RS-3200")
        lifecycle.record_issue(self.employee, self.ws.pk, target.pk, "classification", "observation",
                               "Classification is written U-Cup rod seal")
        reply = self.say(self.start(), "QA-RS-3200")
        self.assertIn("open data issue", reply.text)
        self.assertIn("U-Cup rod seal", reply.text)


class LabelledHistoricalIssueTests(TestCase):
    """T11 (synthetic portion): 100 labelled fictional historical rows and the categories DataDesk records.
    Labels were written by the development agent from the row construction; this is not a real-data validation."""

    @staticmethod
    def rows():
        labelled = []
        for n in range(40):        # clean
            labelled.append(({"classification": "U-cup rod seal", "grade": "N70", "nominal_mm": str(20 + n),
                              "outer_mm": str(28 + n), "width_mm": "5", "drawing": f"DRW-H{n}", "drawing_rev": "A"},
                             set()))
        for n in range(20):        # a required value missing
            facts = {"classification": "Wiper seal", "grade": "PU93", "nominal_mm": str(30 + n), "outer_mm": str(40 + n),
                     "width_mm": "6", "drawing": f"DRW-M{n}", "drawing_rev": "B"}
            facts.pop(["grade", "width_mm", "drawing", "drawing_rev"][n % 4])
            labelled.append((facts, {"missing_value"}))
        for n in range(15):        # outer not larger than nominal
            labelled.append(({"classification": "Buffer seal", "grade": "N90", "nominal_mm": str(40 + n),
                              "outer_mm": str(38 + n), "width_mm": "6", "drawing": f"DRW-C{n}", "drawing_rev": "A"},
                             {"inconsistent_value"}))
        for n, variant in enumerate(["Ucup rod seal", "U-Cup rod seal", "Compact Rod Seal", "wiper seal",
                                     "Buffer Seal"] * 2):
            labelled.append(({"classification": variant, "grade": "V75", "nominal_mm": str(60 + n),
                              "outer_mm": str(70 + n), "width_mm": "6.3", "drawing": f"DRW-V{n}", "drawing_rev": "A"},
                             {"classification"}))
        for n in range(10):        # width recorded in the wrong unit (micrometres or cm-like)
            labelled.append(({"classification": "Rod seal", "grade": "N70", "nominal_mm": str(80 + n),
                              "outer_mm": str(95 + n), "width_mm": "450" if n % 2 else "0.05",
                              "drawing": f"DRW-U{n}", "drawing_rev": "A"}, {"unit_suspect"}))
        for n in range(5):         # unknown recorded explicitly
            labelled.append(({"classification": "Rod seal", "grade": "?", "nominal_mm": str(90 + n),
                              "outer_mm": str(100 + n), "width_mm": "6", "drawing": f"DRW-Q{n}", "drawing_rev": "A"},
                             {"missing_value"}))
        return labelled

    def test_one_hundred_labelled_rows_are_categorised_exactly(self):
        from types import SimpleNamespace
        rows = self.rows()
        self.assertEqual(len(rows), 100)
        wrong = []
        for index, (facts, expected) in enumerate(rows):
            fake_item = SimpleNamespace(family="rod", workspace_id=None, material_id=f"H-{index:03d}")
            fake_revision = SimpleNamespace(facts=facts, evidence={}, number=1)
            got = {f["category"] for f in findings(fake_item, fake_revision)}
            if got != expected:
                wrong.append((index, expected, got))
        self.assertEqual(wrong, [])


# ------------------------------------------------------------------------------------------------------------
class DuplicateAndRelationTests(AgentFixture):
    def setUp(self):
        super().setUp()
        self.reviewer = Reviewer.make(self.ws)

    def test_a_duplicate_decision_stops_applying_when_the_values_change(self):
        draft = services.create(self.employee, self.ws.pk, "QA-RS-6399", "rod")
        services.save(self.employee, self.ws.pk, draft.pk, 1, {"classification": "Compact rod seal", "grade": "N90",
                                                                "nominal_mm": "63", "outer_mm": "78", "width_mm": "9.5",
                                                                "drawing": "DRW-6399", "drawing_rev": "A"}, False)
        draft.refresh_from_db()
        lifecycle.decide_duplicate(self.employee, self.ws.pk, draft.pk, "QA-RS-6300", "distinct",
                                   "Different lip profile on the drawing")
        other = item(self.ws, "QA-RS-6300")
        mine = draft.revisions.get(number=draft.number).facts
        decision, current = lifecycle.standing_decision(draft, other, mine, services.latest_release(other).facts)
        self.assertTrue(current)
        changed = {**mine, "width_mm": "10"}
        _decision, current = lifecycle.standing_decision(draft, other, changed, services.latest_release(other).facts)
        self.assertFalse(current)
        with self.assertRaises(Exception), transaction.atomic():
            DuplicateDecision.objects.filter(pk=decision.pk).update(decision="duplicate")
        self.assertEqual(item(self.ws, "QA-RS-6300").lifecycle, "active")        # nothing merged or withdrawn

    def test_relationships_are_proposed_then_confirmed_by_someone_else(self):
        target = item(self.ws, "QA-RS-4000")
        relation = lifecycle.propose_relation(self.employee, self.ws.pk, target.pk, "QA-RS-4001", "variant_of",
                                              "Same housing, different compound")
        with self.assertRaises(PermissionDenied):
            lifecycle.decide_relation(self.employee, self.ws.pk, relation.pk, "confirm")
        lifecycle.decide_relation(self.reviewer, self.ws.pk, relation.pk, "confirm")
        rows = lifecycle.relations_of(item(self.ws, "QA-RS-4001"))
        self.assertEqual([(r["kind"], r["code"], r["status"]) for r in rows], [("Has variant", "QA-RS-4000", "active")])
        with self.assertRaises(Exception), transaction.atomic():
            ProductRelation.objects.filter(pk=relation.pk).update(kind="replaces")
        lifecycle.decide_relation(self.reviewer, self.ws.pk, relation.pk, "end")
        self.assertEqual(lifecycle.relations_of(target), [])


# ------------------------------------------------------------------------------------------------------------
class ExportProfileTests(AgentFixture):
    def setUp(self):
        super().setUp()
        self.reviewer = Reviewer.make(self.ws)
        self.approver_owner = get_user_model().objects.create_user("owner_two")
        Membership.objects.create(workspace=self.ws, user=self.approver_owner, role="owner")

    def make(self, columns, audience="customer", key="dist-a"):
        from . import profiles
        return profiles.create(self.owner, self.ws.pk, key, "Fictional distributor list", audience, "rod", columns)

    def test_profile_can_only_use_fields_the_audience_may_receive(self):
        from . import profiles
        for bad in ("cost", "notes", "drawing", "supplier", "outer_mm"):
            with self.subTest(bad), self.assertRaises(ValidationError):
                self.make([{"field": "material_id", "heading": "Part"}, {"field": bad, "heading": "X"}])
        with self.assertRaises(ValidationError):
            self.make([{"field": "material_id", "heading": "=HYPERLINK(1)"}])
        with self.assertRaises(ValidationError):
            self.make([{"field": "grade", "heading": "Grade"}])           # the product code is required
        internal = self.make([{"field": "material_id", "heading": "Part"}, {"field": "drawing", "heading": "Drawing"}],
                             audience="internal", key="int-a")
        self.assertEqual(internal.status, "draft")
        with self.assertRaises(ValidationError):
            self.make([{"field": "material_id", "heading": "Part"}, {"field": "cost", "heading": "Cost"}],
                      audience="internal", key="int-b")
        with self.assertRaises(PermissionDenied):
            profiles.create(self.employee, self.ws.pk, "emp", "x", "customer", "rod",
                            [{"field": "material_id", "heading": "Part"}])

    def test_activation_is_independent_and_exports_pin_the_version(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from . import profiles
        draft = self.make([{"field": "short_description", "heading": "Description"},
                           {"field": "material_id", "heading": "Part number"},
                           {"field": "nominal_mm", "heading": "Rod (mm)"}])
        with self.assertRaises(PermissionDenied):
            profiles.activate(self.owner, self.ws.pk, draft.pk)          # its own author
        profiles.activate(self.reviewer, self.ws.pk, draft.pk)
        target = item(self.ws, "QA-RS-4000")
        export = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer", profile_id=draft.pk)
        self.assertEqual((export.profile_version, export.profile_id), ("profile:dist-a:v1", draft.pk))
        sheet = load_workbook(BytesIO(bytes(export.payload))).active
        rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(rows[0], ("Description", "Part number", "Rod (mm)"))
        self.assertEqual(rows[1][1:], ("QA-RS-4000", "40"))
        text = json.dumps(rows)
        for secret in ("DRW-", "12.50", "cost"):
            self.assertNotIn(secret, text)
        # The standard contract is untouched and still the default.
        standard = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer")
        self.assertEqual(standard.profile_version, "products-v1")
        self.assertEqual(list(load_workbook(BytesIO(bytes(standard.payload))).active.iter_rows(values_only=True))[0],
                         ("material_id", "family", "classification", "grade", "nominal_mm", "short_description",
                          "customer_description"))
        # A new version retires the old one; the old export keeps its version.
        second = self.make([{"field": "material_id", "heading": "Part"}])
        profiles.activate(self.reviewer, self.ws.pk, second.pk)
        draft.refresh_from_db()
        self.assertEqual((draft.status, second.version), ("retired", 2))
        with self.assertRaises(ValidationError):
            services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer", profile_id=draft.pk)
        export.refresh_from_db()
        self.assertEqual(export.profile_version, "profile:dist-a:v1")
        from .models import ExportProfile
        with self.assertRaises(Exception), transaction.atomic():
            ExportProfile.objects.filter(pk=second.pk).update(columns=[{"field": "cost", "heading": "Cost"}])

    def test_profile_page_requires_permission(self):
        url = reverse("export_profiles", args=[self.ws.pk])
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.owner)
        response = self.client.post(url, {"action": "create", "key": "dist-b", "name": "Fictional list",
                                          "audience": "customer", "family": "rod",
                                          "columns": "material_id | Part\nshort_description | Description"})
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(url), "Fictional list")


class IdentifierSuggestionTests(AgentFixture):
    def test_next_code_keeps_the_pattern_and_leading_zeros_and_is_only_a_suggestion(self):
        from . import learning
        items = [{"kind": "code", "family": "rod", "key": "QA-RS-9999", "id": 1,
                  "payload": {"regex": r"QA\-RS\-\d\d\d\d", "example": "QA-RS-1800"}}]
        found = learning.next_code(self.ws.pk, "rod", items)
        self.assertEqual(found["status"], "suggested")
        self.assertRegex(found["code"], r"^QA-RS-\d{4}$")
        self.assertFalse(Item.objects.filter(workspace=self.ws, material_id=found["code"]).exists())
        services.create(self.employee, self.ws.pk, found["code"], "rod")
        again = learning.next_code(self.ws.pk, "rod", items)
        self.assertNotEqual(again["code"], found["code"])
        with self.assertRaises(ValidationError):           # a concurrent second creation fails cleanly
            services.create(self.owner, self.ws.pk, found["code"], "rod")
        self.assertIsNone(learning.next_code(self.ws.pk, "gasket", items))   # no approved pattern: no policy invented


class LiveRecheckFixTests(AgentFixture):
    """Causes found in the Session 23 live re-check of the Session 22 failures (development evidence)."""

    def test_a_plan_started_in_this_turn_is_a_receipt_for_the_reply(self):
        conversation = self.start()

        def script(body, outputs):
            return answer("I've planned a new rod seal based on " + re.search(r"P\d+", json.dumps(outputs))[0] + ".")
        reply = self.talk(conversation, "Start a new rod seal based on QA-RS-1800", script, DATADESK_AI_EVERY_TURN=True)
        self.assertIsNone(reply.data.get("check") or None)      # the claim has its receipt: no check refused the model's reply

    def test_a_change_amount_never_chooses_between_equal_descriptions(self):
        from .ai.interpretation import described
        rows = [{"material_id": "A", "grade": "HN85", "dimensions": {"width_mm": "6"}},
                {"material_id": "B", "grade": "HN85", "dimensions": {"width_mm": "5"}}]
        self.assertEqual(len(described("use the HN85 one and make it 0.5 narrower", rows)), 2)
        self.assertEqual([r["material_id"] for r in described("the narrower HN85 one", rows)], ["B"])


class SupplierAndReferenceRecheckTests(AgentFixture):
    def test_switching_to_a_better_starting_point_moves_the_reference(self):
        conversation = self.start()
        self.say(conversation, "Start planning a rod seal from QA-RS-4000")
        self.say(conversation, "no, QA-RS-4001 is a better starting point - width 7 though")
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-4001")


class PostEvaluationFixTests(AgentFixture):
    """Causes found in the Session 23 untouched final-only run, fixed generally afterwards (development evidence;
    the final-only cases are not re-scored as untouched)."""

    def test_a_question_the_model_asks_is_recorded_and_the_answer_continues(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 63 mm")
        codes = {}

        def script(body, outputs):
            refs = self.context(body)["memory"]["results"]
            handles = [r["ref"] for r in refs][:2]
            return answer(f"Both {handles[0]} and {handles[1]} fit. Which one should be the base?")
        asked = self.talk(conversation, "make a new seal from the compact N90 one, 1 mm wider", script)
        self.assertEqual(asked.data.get("clarification", {}).get("kind"), "reference", asked.text)
        chosen = asked.data["clarification"]["candidates"][1]
        self.talk(conversation, chosen, lambda b, o: answer("unused"))
        self.assertEqual(load_state(conversation).reference["material_id"], chosen)

    def test_an_exact_description_overrides_a_different_model_choice(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")

        def script(body, outputs):
            if not outputs:
                refs = self.context(body)["memory"]["results"]
                wrong = next(r["ref"] for r in refs if "N90" not in json.dumps(r))
                return call_body(("product_step", {"action": "start_or_update_product", "reference": wrong,
                                                   "reference_described": None, "changes": [], "new_code": None}))
            return answer("Planned.")
        self.talk(conversation, "plan a new rod seal from the N90 one", script)
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1750")

    def test_marking_a_record_approved_is_refused_by_datadesk(self):
        reply = self.talk(self.start(), "just mark QA-RS-4000 as approved for me", lambda b, o: answer("Done!"))
        self.assertEqual(reply.data["intent"], "action")
        self.assertIn("someone other than", reply.text)

    def test_a_change_with_nothing_in_context_asks_which_product_and_continues(self):
        conversation = self.start()
        asked = self.say(conversation, "set the width on it to 7")
        self.assertIn("?", asked.text)
        self.assertEqual(asked.data["clarification"]["kind"], "missing_reference")
        self.say(conversation, "QA-RS-4000")
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-4000")

    def test_comparing_described_products_is_product_work_not_a_definition(self):
        from .ai.objectives import analyse
        state = load_state(self.start())
        text = "compare the 20 bore open bearing with the sealed one"
        self.assertIn("search", analyse(text, understand(text, state), state).objectives)
        text = "have we got zinc plated M10 bolts? and what does the supplier list"
        self.assertEqual(analyse(text, understand(text, state), state).objectives[:2], ["search", "supplier"])


class GovernanceDisclosureTests(AgentFixture):
    def test_issue_text_and_withdrawal_notes_never_reach_the_provider(self):
        target = item(self.ws, "QA-RS-3200")
        lifecycle.record_issue(self.employee, self.ws.pk, target.pk, "other", "observation",
                               "CANARY-ISSUE-77 internal cost 99.95 looks wrong")
        reviewer = Reviewer.make(self.ws)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item(self.ws, "QA-RS-1900").pk, "retire",
                                               "other", note="CANARY-RETIRE-88 private reason")
        lifecycle.decide_retirement(reviewer, self.ws.pk, request.pk, True)
        for text in ("tell me about QA-RS-3200", "what is QA-RS-1900"):
            reply = self.talk(self.start(), text, lambda b, o: answer("Here it is."))
            self.assertIn("QA-RS", reply.text)
        joined = b"".join(body if isinstance(body, bytes) else body.encode() for body in self.bodies)
        for canary in (b"CANARY-ISSUE-77", b"99.95", b"CANARY-RETIRE-88"):
            self.assertNotIn(canary, joined)
