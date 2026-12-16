"""Session 32: final closure of the variant workflow (D-203, D-204).

D-203: a customer description is not a product identifier. A legitimate variant that differs only in staff-only values
(a seal 1 mm wider) shares its reference's customer description; it is flagged to the employee and the reviewer, the
employee confirms it at submission and the confirmation is recorded. The same description with the same technical
values is still refused as a possible duplicate. Product codes stay unique per business.

D-204: every page, assistant reply and workbook name uses the revision number the product page shows (counted from the
first submission); stored numbers stay the internal identifiers."""
import io
import json
import re

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse
from openpyxl import load_workbook

from . import lifecycle, services
from .models import Audit, DuplicateDecision, Item
from .test_engine import EngineFixture
from .test_session31 import People, ROD


class SharedDescriptionTests(People):
    def kinds(self, item, user=None):
        return [a["kind"] for a in services.detail(user or self.employee, self.ws.pk, item.pk)["assessment"]]

    def shared(self, item, user=None):
        return services.detail(user or self.employee, self.ws.pk, item.pk)["shared_description"]

    def page(self, user, item):
        client = Client()
        client.force_login(user)
        return client, client.get(reverse("item", args=[self.ws.pk, item.pk])).content.decode()

    def test_a_legitimate_variant_is_confirmed_recorded_and_approved_by_someone_else(self):
        reference = self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5", "drawing": "DRW-22295"})
        self.assertEqual(self.kinds(item), [])                       # nothing blocks: it is a notice
        shared = self.shared(item)
        self.assertEqual([(o["material_id"], o["differs"], o["acknowledged"]) for o in shared["others"]],
                         [("00002182", ["width"], False)])
        client, page = self.page(self.employee, item)
        self.assertIn("Same customer description", page)
        self.assertIn("differs in width", page)
        self.assertRegex(page, r"<button>Submit for review</button>")
        # Without the confirmation the form is refused and nothing changes.
        response = client.post(reverse("submit", args=[self.ws.pk, item.pk]), {"number": rev.number})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Confirm that this is a separate product", response.content.decode())
        item.refresh_from_db()
        self.assertEqual(item.status, "draft")
        response = client.post(reverse("submit", args=[self.ws.pk, item.pk]),
                               {"number": rev.number, "shared_description": "confirmed"})
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, "review")
        decision = DuplicateDecision.objects.get(item=item, other=reference)
        self.assertEqual((decision.decision, decision.policy, decision.actor, decision.item_revision),
                         ("distinct", "shared-description-v1", self.employee, rev.number))
        self.assertIn("width_mm", decision.differing)
        self.assertIn("differs in width", decision.justification)
        self.assertNotRegex(decision.justification, r"\b[45]\b")    # field names only, never the staff-only values
        self.assertTrue(Audit.objects.filter(item=item, kind="duplicate_decided").exists())
        # The reviewer sees the shared description and who confirmed it.
        _client, review_page = self.page(self.reviewer, item)
        self.assertIn("Same customer description", review_page)
        self.assertIn("Recorded as “Legitimately distinct product” by s31_employee", review_page)
        self.assertIn("approved revision 1 of 00002182", review_page)            # the duplicate decisions panel
        # Independent approval is unchanged: the author cannot approve; the reviewer can.
        with self.assertRaises(PermissionDenied):
            services.review(self.employee, self.ws.pk, item.pk, rev.number, True)
        services.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        self.assertEqual(item.status, "approved")

    def test_the_same_technical_values_are_refused_even_when_confirmed(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-TWIN", {**ROD, "drawing": "DRW-99999", "drawing_rev": "C"})   # documents only
        self.assertIn("technical_duplicate", self.kinds(item))
        self.assertIsNone(self.shared(item))
        _client, page = self.page(self.employee, item)
        self.assertIn("Possible duplicate", page)
        self.assertIn("same technical values", page)
        self.assertRegex(page, r"<button disabled[^>]*>Submit for review</button>")
        with self.assertRaisesRegex(ValidationError, "same technical values"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        item.refresh_from_db()
        self.assertEqual(item.status, "draft")

    def test_a_recorded_distinct_decision_lets_a_technical_twin_proceed(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-TWIN", {**ROD, "drawing": "DRW-99999"})
        lifecycle.decide_duplicate(self.employee, self.ws.pk, item.pk, "00002182", "distinct",
                                   "Different lip profile on drawing DRW-99999")
        self.assertNotIn("technical_duplicate", self.kinds(item))
        self.assertTrue(self.shared(item)["acknowledged"])
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)    # already recorded: no second confirmation
        item.refresh_from_db()
        self.assertEqual(item.status, "review")

    def test_a_confirmed_duplicate_decision_blocks_submission(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        lifecycle.decide_duplicate(self.reviewer, self.ws.pk, item.pk, "00002182", "duplicate", "Same seal, typo in width")
        self.assertIn("technical_duplicate", self.kinds(item))
        with self.assertRaisesRegex(ValidationError, "confirmed duplicate"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)

    def test_a_changed_value_asks_for_a_new_confirmation(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        services.review(self.reviewer, self.ws.pk, item.pk, rev.number, False, reason="Check the width")
        rev = services.save(self.employee, self.ws.pk, item.pk, rev.number, {"width_mm": "6"}, True)
        self.assertFalse(self.shared(item)["acknowledged"])
        with self.assertRaisesRegex(ValidationError, "same description as 00002182"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        self.assertEqual(DuplicateDecision.objects.filter(item=item).count(), 2)       # append-only: both kept

    def test_only_a_literal_true_confirms(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        for value in ("yes", 1, "confirmed"):
            with self.assertRaises(ValidationError):
                services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=value)

    def test_product_codes_stay_unique_within_a_business(self):
        self.approved("00002182", ROD)
        with self.assertRaisesRegex(ValidationError, "already exists"):
            services.create(self.employee, self.ws.pk, "00002182", "rod")
        self.assertEqual(Item.objects.filter(workspace=self.ws, material_id="00002182").count(), 1)
        services.create(self.employee, self.other_ws.pk, "00002182", "rod")      # another business has its own codes

    def test_withdrawn_twins_and_other_businesses_are_ignored(self):
        old = self.approved("00002182", ROD)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, old.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        self.approved("00002183", ROD, ws=self.other_ws)
        item, rev = self.draft("RS-TWIN", ROD)
        self.assertEqual(self.kinds(item), [])
        self.assertIsNone(self.shared(item))
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_confidential_values_stay_staff_only(self):
        reference = self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5", "drawing": "DRW-22295"})
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        services.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        # Sales (customer-facing) sees neither the notice nor the staff-only values.
        self.assertIsNone(self.shared(item, self.sales))
        _client, page = self.page(self.sales, item)
        for private in ("Same customer description", "differs in", "DRW-22295", "Width"):
            self.assertNotIn(private, page)
        # The two customer rows are the same except for the product code: width is withheld, the code tells them apart.
        def row(product):
            export = services.publish(self.sales, self.ws.pk, product.pk, product.number, "customer")
            book = load_workbook(io.BytesIO(services.download(self.sales, self.ws.pk, export.pk)), read_only=True)
            sheet = book.worksheets[0]
            rows = list(sheet.iter_rows(values_only=True))
            header = list(rows[0])
            return header, [r for r in rows[1:] if product.material_id in r][0]
        header, first = row(reference)
        _header, second = row(item)
        code = next(i for i, name in enumerate(header) if name and "code" in str(name).lower() or name == "material_id")
        self.assertNotEqual(first[code], second[code])
        self.assertEqual([v for i, v in enumerate(first) if i != code], [v for i, v in enumerate(second) if i != code])
        self.assertNotIn("5", [str(v) for v in second])
        text = json.dumps(header).lower()
        for private in ("width", "outer", "drawing", "supplier", "cost", "notes"):
            self.assertNotIn(private, text)


class RevisionNumberTests(People):
    """D-204: a product saved three times before its first submission is "Revision 1" everywhere."""

    def saved_three_times(self, code="RS-SAVED-3"):
        item = services.create(self.employee, self.ws.pk, code, "rod")
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {**ROD, "nominal_mm": "31", "outer_mm": "38"},
                            False)
        rev = services.save(self.employee, self.ws.pk, item.pk, rev.number, {"drawing_rev": "B"}, False)
        rev = services.save(self.employee, self.ws.pk, item.pk, rev.number, {"drawing_rev": "C"}, True)
        self.assertEqual(rev.number, 4)
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        services.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        return item

    def test_workbook_name_snapshot_and_lists_use_the_product_page_number(self):
        item = self.saved_three_times()
        view = services.detail(self.sales, self.ws.pk, item.pk)
        self.assertEqual(view["revision_label"], "Revision 1")
        export = services.publish(self.sales, self.ws.pk, item.pk, item.number, "customer")
        name, _payload = services.release_file(self.sales, self.ws.pk, export.pk)
        self.assertRegex(name, r"^datadesk-(customer)-revision-1-[0-9a-f]{8}\.xlsx$")   # grouped: not a key-like run
        client = Client()
        client.force_login(self.sales)
        snapshot = client.get(reverse("released_snapshot", args=[self.ws.pk, item.pk, 4])).content.decode()
        self.assertIn("Approved revision 1", snapshot)                 # the link keeps the stored number 4
        self.assertNotIn("revision 4", snapshot.lower())
        client.force_login(self.employee)
        for url in (reverse("transfers", args=[self.ws.pk]), reverse("overview", args=[self.ws.pk])):
            text = re.sub(r"<[^>]+>", " ", client.get(url).content.decode())
            self.assertNotRegex(text, r"(?i)revision\s+4\b", url)

    def test_review_queue_and_drafts(self):
        item = services.create(self.employee, self.ws.pk, "RS-QUEUE", "rod")
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {**ROD, "nominal_mm": "33", "outer_mm": "40"},
                            False)
        rev = services.save(self.employee, self.ws.pk, item.pk, rev.number, {"drawing_rev": "B"}, True)
        client = Client()
        client.force_login(self.reviewer)
        queue = re.sub(r"<[^>]+>", " ", client.get(reverse("queue", args=[self.ws.pk])).content.decode())
        self.assertIn("draft save 2", queue)                        # never submitted: a draft, not "r3"
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        queue = client.get(reverse("queue", args=[self.ws.pk])).content.decode()
        self.assertRegex(queue, r'RS-QUEUE</a></th><td>[^<]*</td><td class="num">1</td>')

    def test_internal_identifiers_are_unchanged(self):
        item = self.saved_three_times()
        self.assertEqual(item.number, 4)
        self.assertEqual(list(item.revisions.order_by("number").values_list("number", flat=True)), [1, 2, 3, 4])
        self.assertEqual(services.revision_no(item.pk, 4), 1)
        self.assertEqual(services.revision_no(item.pk, 2), 2)         # a draft save before submission keeps its number


class AssistantRevisionNumberTests(EngineFixture):
    """D-204: the assistant names the same revision as the product page."""

    def test_the_assistant_names_revision_1_for_a_product_saved_before_submission(self):
        from .models import Membership
        from django.contrib.auth import get_user_model
        reviewer = get_user_model().objects.create_user("s32_reviewer")
        Membership.objects.create(workspace=self.ws, user=reviewer, role="reviewer")
        item = services.create(self.employee, self.ws.pk, "QA-RS-9320", "rod")
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {
            "classification": "U-cup rod seal", "grade": "PU93", "nominal_mm": "32", "outer_mm": "40", "width_mm": "6",
            "drawing": "DRW-9320", "drawing_rev": "A"}, False)
        rev = services.save(self.employee, self.ws.pk, item.pk, rev.number, {"drawing_rev": "B"}, True)
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        services.review(reviewer, self.ws.pk, item.pk, rev.number, True)
        conversation = self.start()
        reply = self.say(conversation, "Make a new one based on QA-RS-9320").text
        self.assertIn("QA-RS-9320 (approved revision 1)", reply)
        self.assertNotIn("revision 3", reply)
        status = self.say(self.start(), "Who approved QA-RS-9320?").text
        self.assertIn("QA-RS-9320 revision 1 was approved by s32_reviewer", status)


class CombinedInstructionTests(EngineFixture):
    """Session 32 re-check of D-198 with the owner's exact wording: both values from one message, offline and live."""

    def test_the_owners_three_phrasings(self):
        from .ai.extract import extract
        cases = {"Drawing reference DRW-22295, revision A": {"drawing": "DRW-22295", "drawing_rev": "A"},
                 "Drawing DRW-22295 rev A": {"drawing": "DRW-22295", "drawing_rev": "A"},
                 "Supplier reference RX-1826, pack of 50": {"supplier": "RX-1826", "pack": "50"}}
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual({k: v["value"] for k, v in extract(text)["claims"].items()}, expected)

    def test_a_gasket_gets_both_supplier_values_in_free_and_live_mode(self):
        for live in (False, True):
            with self.subTest(live=live):
                conversation = self.start()
                self.say(conversation, "Make a new gasket based on QA-GK-1900, code QA-GK-19%02d" % (11 + live), live=live)
                self.say(conversation, "Supplier reference RX-1826, pack of 50", live=live)
                values = {p.field: p.value for p in conversation.proposals.filter(status="pending", kind="field")}
                self.assertEqual((values.get("supplier"), values.get("pack")), ("RX-1826", "50"))
