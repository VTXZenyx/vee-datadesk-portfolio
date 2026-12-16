"""Session 31: the variant workflow made trustworthy (D-196 to D-202).

Every class reproduces one problem the owner found on the seals demonstration (Do we have any U-cup rod seals for a
22 mm rod? -> a new one 1 mm wider -> keep the other sizes -> next free code -> apply -> drawing -> verify -> submit
-> approve -> customer export). Each test failed on the Session 30 code (`cb24f42`) and passes now."""
import io
import json
import re
from pathlib import Path

from django.conf import settings as conf
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import families, lifecycle, services
from .ai.extract import extract
from .models import Item, Membership, Workspace
from .test_engine import LOCAL, EngineFixture

ROD = {"classification": "U-cup rod seal", "grade": "V75", "nominal_mm": "22", "outer_mm": "29", "width_mm": "4",
       "drawing": "DRW-77080", "drawing_rev": "A"}
PHRASES = json.loads((Path(__file__).parent / "evaluation" / "session31_variant_cases.json").read_text())


class People(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Seals S31")
        cls.other_ws = Workspace.objects.create(name="Another fictional business S31")
        cls.employee = User.objects.create_user("s31_employee")
        cls.reviewer = User.objects.create_user("s31_reviewer")
        cls.owner = User.objects.create_user("s31_owner")
        cls.sales = User.objects.create_user("s31_sales")
        for user, role in ((cls.employee, "operator"), (cls.reviewer, "reviewer"), (cls.owner, "steward"),
                           (cls.sales, "publisher")):
            Membership.objects.create(workspace=cls.ws, user=user, role=role)
        Membership.objects.create(workspace=cls.other_ws, user=cls.owner, role="steward")
        Membership.objects.create(workspace=cls.other_ws, user=cls.employee, role="operator")
        Membership.objects.create(workspace=cls.other_ws, user=cls.reviewer, role="reviewer")

    def approved(self, code, facts, ws=None):
        ws = ws or self.ws
        item = services.create(self.employee, ws.pk, code, "rod")
        rev = services.save(self.employee, ws.pk, item.pk, item.number, facts, True)
        services.submit(self.employee, ws.pk, item.pk, rev.number)
        services.review(self.reviewer, ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        return item

    def draft(self, code, facts, ws=None):
        ws = ws or self.ws
        item = services.create(self.employee, ws.pk, code, "rod")
        rev = services.save(self.employee, ws.pk, item.pk, item.number, facts, True)
        item.refresh_from_db()
        return item, rev

    def kinds(self, item):
        view = services.detail(self.employee, self.ws.pk, item.pk)
        # Session 32 (D-203): a shared description is a notice beside the validation items, not one of them.
        return [a["kind"] for a in view["assessment"]] + (["same_description"] if view["shared_description"] else [])


class SameCustomerDescriptionTests(People):
    """Fix 1 (D-196): RS-108567 (width 5) and 00002182 (width 4) both became "Rod seal V75 22 mm".
    Session 32 (D-203): flagged and confirmed at submission instead of blocked; see test_session32."""

    def test_a_variant_differing_only_in_internal_values_is_flagged_and_needs_confirmation(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5", "drawing": "DRW-22295"})
        shared = services.detail(self.employee, self.ws.pk, item.pk)["shared_description"]
        self.assertIn("same description as 00002182", shared["message"])
        self.assertEqual(shared["others"][0]["differs"], ["width"])
        with self.assertRaisesRegex(ValidationError, "00002182"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        item.refresh_from_db()
        self.assertEqual(item.status, "draft")
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        item.refresh_from_db()
        self.assertEqual(item.status, "review")

    def test_resolved_once_a_customer_visible_detail_differs(self):
        self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5", "grade": "PU93"})
        self.assertNotIn("same_description", self.kinds(item))
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        item.refresh_from_db()
        self.assertEqual(item.status, "review")

    def test_a_changed_draft_is_released_from_the_block(self):
        self.approved("00002182", ROD)
        item, _rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        self.assertIn("same_description", self.kinds(item))
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {"nominal_mm": "23", "outer_mm": "30"}, True)
        self.assertNotIn("same_description", self.kinds(item))
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_withdrawn_products_are_ignored(self):
        old = self.approved("00002182", ROD)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, old.pk, "retire", "discontinued")
        lifecycle.decide_retirement(self.reviewer, self.ws.pk, request.pk, True)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        self.assertNotIn("same_description", self.kinds(item))
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_other_businesses_are_ignored(self):
        self.approved("00002182", ROD, ws=self.other_ws)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        self.assertNotIn("same_description", self.kinds(item))
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_drafts_and_the_product_itself_do_not_count(self):
        self.draft("RS-DRAFT", ROD)                                   # never approved
        item = self.approved("00002182", ROD)
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {"drawing_rev": "B"}, True)
        self.assertNotIn("same_description", self.kinds(item))          # its own earlier approval
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_a_product_approved_after_the_save_is_caught_at_submission(self):
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        self.assertNotIn("same_description", self.kinds(item))
        self.approved("00002182", ROD)
        with self.assertRaisesRegex(ValidationError, "same description as 00002182"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_the_page_shows_the_reason_and_asks_for_confirmation_beside_submit(self):
        self.approved("00002182", ROD)
        item, _rev = self.draft("RS-108567", {**ROD, "width_mm": "5"})
        client = Client()
        client.force_login(self.employee)
        page = client.get(reverse("item", args=[self.ws.pk, item.pk])).content.decode()
        self.assertIn("Same customer description", page)
        self.assertIn("same description as 00002182", page)
        self.assertIn("differs in width", page)
        self.assertRegex(page, r'name="shared_description" value="confirmed" required')
        self.assertRegex(page, r"<button>Submit for review</button>")


class ConfiguredDescriptionChoiceTests(TestCase):
    """Fix 1: the owner chooses which customer-visible fields appear in a configured family's description (versioned)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Fasteners S31")
        cls.owner, cls.employee, cls.reviewer = (User.objects.create_user(n) for n in ("f31_owner", "f31_emp", "f31_rev"))
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="operator")
        Membership.objects.create(workspace=cls.ws, user=cls.reviewer, role="reviewer")
        families.install(cls.ws.pk, [{"key": "s31bolt", "label": "Bolt", "description": "{label} {thread}", "fields": [
            {"key": "thread", "label": "Thread size", "type": "choice", "choices": ["M8", "M10"], "required": True,
             "access": "public"},
            {"key": "length_mm", "label": "Length (mm)", "type": "decimal", "required": True, "access": "public"},
            {"key": "supplier_code", "label": "Supplier code", "type": "text", "required": True, "access": "internal"},
        ]}])

    def make(self, code, facts, submit=True):
        item = services.create(self.employee, self.ws.pk, code, "s31bolt")
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, facts, True)
        if submit:
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)
            services.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        return item, rev

    def test_owner_adds_a_customer_visible_field_and_the_collision_resolves(self):
        self.make("B-1", {"thread": "M10", "length_mm": "50", "supplier_code": "S-1"})
        item, rev = self.make("B-2", {"thread": "M10", "length_mm": "60", "supplier_code": "S-2"}, submit=False)
        with self.assertRaisesRegex(ValidationError, "same description as B-1"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        client = Client()
        client.force_login(self.owner)
        url = reverse("family_edit", args=[self.ws.pk, "s31bolt"])
        page = client.get(url).content.decode()
        self.assertIn("Customer-visible details in the description", page)
        self.assertIn('name="description_fields" value="length_mm"', page)
        self.assertNotIn('name="description_fields" value="supplier_code"', page)   # internal fields are never offered
        form = {"label": "Bolt", "version": "1", "description": "{label} {Thread size}",
                "description_fields": ["thread", "length_mm"], "description_shown": "thread", "comparisons": "",
                "fields-TOTAL_FORMS": "3", "fields-INITIAL_FORMS": "3", "fields-MIN_NUM_FORMS": "1",
                "fields-MAX_NUM_FORMS": "11"}
        spec = families.spec("s31bolt")
        for n, f in enumerate(spec["fields"]):
            form.update({f"fields-{n}-label": f["label"], f"fields-{n}-key": f["key"], f"fields-{n}-kind": f["type"],
                         f"fields-{n}-access": f["access"], f"fields-{n}-choices": ", ".join(f["choices"]),
                         f"fields-{n}-unit": families.field_unit(f)})
            if f["required"]:
                form[f"fields-{n}-required"] = "on"
        response = client.post(url, form)
        self.assertEqual(response.status_code, 302, response.content.decode()[:3000])
        saved = families.spec("s31bolt")
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["description"], "{label} {thread} {length_mm}")
        self.assertEqual([f["access"] for f in saved["fields"]], ["public", "public", "internal"])   # visibility unchanged
        # The approved B-1 keeps the description it was approved with (version 1): "Bolt M10". The draft is now
        # "Bolt M10 60", so the two differ and the draft can be submitted.
        rev = services.save(self.employee, self.ws.pk, item.pk, item.number, {"supplier_code": "S-2b"}, True)
        services.submit(self.employee, self.ws.pk, item.pk, rev.number)

    def test_unticking_removes_a_field_and_keeps_the_owners_wording(self):
        from .family_forms import FamilyForm
        public = [("thread", "Thread size"), ("length_mm", "Length (mm)")]
        self.assertEqual(FamilyForm.apply_description_fields("{label} {thread} x {length_mm} long", {"thread"},
                                                             "thread,length_mm", public), "{label} {thread} x long")
        self.assertEqual(FamilyForm.apply_description_fields("Bolt {thread}", {"thread", "length_mm"}, "thread", public),
                         "Bolt {thread} {length_mm}")


class SourcesAfterApplyTests(EngineFixture):
    """Fix 2 (D-197): applied values kept their true source; every one said "Employee entry"."""

    def prepared(self, change="Make a new one based on the first one, but 1 mm wider and grade PU93"):
        conversation = self.start()
        self.say(conversation, "Do we have any U-cup rod seals for a 20 mm rod?")
        self.say(conversation, change)
        self.say(conversation, "Keep the rest the same as the reference")
        self.say(conversation, "Code QA-RS-2001")
        item = self.apply(conversation)
        self.say(conversation, "Drawing reference DRW-22295, revision A")
        self.apply(conversation)
        item.refresh_from_db()
        return conversation, item

    def view(self, item, user=None):
        return services.detail(user or self.employee, self.ws.pk, item.pk)["evidence"]

    def test_each_applied_source_is_kept_through_save_submit_and_approval(self):
        _conversation, item = self.prepared()
        expected = {
            "width_mm": "Calculated from 4.5 mm (QA-RS-2000 · revision 1) + 1 mm",
            "nominal_mm": "Kept the same as QA-RS-2000 · revision 1",
            "outer_mm": "Kept the same as QA-RS-2000 · revision 1",
            "classification": "Copied from QA-RS-2000 · revision 1",
            "grade": "From employee_ben's assistant message",
            "drawing": "From employee_ben's assistant message",
            "drawing_rev": "From employee_ben's assistant message",
        }
        self.assertEqual(self.view(item), expected)
        client = Client()
        client.force_login(self.employee)
        response = client.post(reverse("save", args=[self.ws.pk, item.pk]),
                               {"number": item.number, "verify_all": "yes",
                                **{k: v for k, v in item.revisions.get(number=item.number).facts.items()}})
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        verified = {k: f"{v} · verified by employee_ben" for k, v in expected.items()}
        self.assertEqual(self.view(item), verified)
        services.submit(self.employee, self.ws.pk, item.pk, item.number)
        reviewer_page = Client()
        reviewer_page.force_login(self.owner)
        html = reviewer_page.get(reverse("item", args=[self.ws.pk, item.pk])).content.decode()
        for text in verified.values():
            self.assertIn(text.replace("'", "&#x27;"), html)
        services.review(self.owner, self.ws.pk, item.pk, item.number, True)
        self.assertEqual(self.view(item, self.owner), verified)

    def test_a_value_changed_by_hand_becomes_an_employee_entry(self):
        _conversation, item = self.prepared()
        services.save(self.employee, self.ws.pk, item.pk, item.number, {"width_mm": "5.6"}, False, verified_fields=[])
        evidence = self.view(item)
        self.assertEqual(evidence["width_mm"], "Employee entry")
        self.assertEqual(evidence["nominal_mm"], "Kept the same as QA-RS-2000 · revision 1")

    def test_a_supplier_row_keeps_file_and_row(self):
        from . import sources
        path = conf.BASE_DIR / "fixtures" / "supplier-gaskets.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        conversation = self.start()
        self.say(conversation, "find supplier part AX-2002 in the supplier list")
        self.say(conversation, "create a new gasket from the first supplier row based on QA-GK-1900, call it TEST-GK-S31")
        item = self.apply(conversation)
        services.save(self.employee, self.ws.pk, item.pk, item.number, {}, False,
                      verified_fields=["nominal_mm", "pack", "supplier", "classification", "grade"])
        evidence = self.view(item)
        self.assertEqual(evidence["nominal_mm"], "Supplier document supplier-gaskets.csv · row 3 · verified by employee_ben")
        self.assertEqual(evidence["supplier"], "Supplier document supplier-gaskets.csv · row 3 · verified by employee_ben")


class PairedValuesInOneMessageTests(EngineFixture):
    """Fix 3 (D-198): "Drawing reference DRW-22295, revision A" gave only the revision. Cause: the local reader took
    "reference DRW-22295" as the product to copy ("reference X" names a reference product)."""

    def planned(self):
        conversation = self.start()
        self.say(conversation, "Make a new rod seal based on QA-RS-2000, but 1 mm wider")
        self.say(conversation, "Keep the rest the same as the reference")
        self.say(conversation, "Code QA-RS-2001")
        return conversation

    def suggested(self, conversation):
        return {k[1]: p.value for k, p in self.pending(conversation).items() if k[1] in ("drawing", "drawing_rev")}

    def test_frozen_phrasings_offline_and_with_live_ai_give_the_same_values(self):
        for case in PHRASES:
            for live in (False, True):
                with self.subTest(case=case["id"], live=live):
                    conversation = self.planned()
                    reply = self.say(conversation, case["turns"][-1], live=live)
                    self.assertEqual(self.suggested(conversation), case["pending_value"], reply.text)
                    if case.get("asks"):
                        self.assertIn(case["asks"], reply.text)
                    else:
                        self.assertNotIn("Still needed: drawing reference", reply.text)

    def test_the_reader_names_drawing_and_supplier_references_never_a_product(self):
        cases = {"Drawing reference DRW-22295, revision A": {"drawing": "DRW-22295", "drawing_rev": "A"},
                 "drawing ref DRW-22295 / rev C": {"drawing": "DRW-22295", "drawing_rev": "C"},
                 "drawing ref. DRW-22295 rev C": {"drawing": "DRW-22295", "drawing_rev": "C"},
                 "supplier ref RX-1826, pack of 50": {"supplier": "RX-1826", "pack": "50"},
                 "supplier reference RX-1826 pack 50": {"supplier": "RX-1826", "pack": "50"},
                 "copy QA-RS-1800 with drawing ref DRW-1, rev B": {"reference": "QA-RS-1800", "drawing": "DRW-1",
                                                                   "drawing_rev": "B"},
                 "reference QA-RS-1800": {"reference": "QA-RS-1800"},
                 "Drawing reference DRW-22295, revision": {"drawing": "DRW-22295"}}   # never invents "ision"
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual({k: v["value"] for k, v in extract(text)["claims"].items()}, expected)

    def test_a_gasket_supplier_reference_and_pack_in_one_message(self):
        conversation = self.start()
        self.say(conversation, "Make a new gasket based on QA-GK-1900, code QA-GK-1901")
        self.say(conversation, "supplier ref RX-1826, pack of 50")
        values = {k[1]: p.value for k, p in self.pending(conversation).items() if k[0] == "field"}
        self.assertEqual(values.get("supplier"), "RX-1826")
        self.assertEqual(values.get("pack"), "50")


class PerValueVerificationTests(People):
    """Fix 4 (D-200): one box verified every value at once."""

    def setUp(self):
        self.item, _rev = self.draft("RS-1", {**ROD, "grade": "N70"})
        self.client = Client()
        self.client.force_login(self.employee)
        services.save(self.employee, self.ws.pk, self.item.pk, self.item.number, {"drawing_rev": "B"}, False)
        self.item.refresh_from_db()

    def post(self, ticks=(), **changes):
        facts = {**self.item.revisions.get(number=self.item.number).facts, **changes}
        data = {"number": self.item.number, **facts}
        if ticks == "all":
            data["verify_all"] = "yes"
        else:
            data["verify"] = list(ticks)
        response = self.client.post(reverse("save", args=[self.ws.pk, self.item.pk]), data)
        self.item.refresh_from_db()
        return response

    def test_each_value_has_its_own_verify_control_beside_its_source(self):
        page = self.client.get(reverse("item", args=[self.ws.pk, self.item.pk])).content.decode()
        self.assertNotIn("I verified the technical facts", page)
        for key in ROD:
            self.assertIn(f'name="verify" value="{key}"', page)
        self.assertIn("Verify all shown values", page)
        self.assertIn("Confirm and verify these 7 values", page)
        self.assertIn("<strong>Width (mm)</strong> 4", page)

    def test_submit_stays_blocked_until_every_required_value_is_verified(self):
        self.post(ticks=["classification", "grade", "nominal_mm"])
        rev = self.item.revisions.get(number=self.item.number)
        self.assertFalse(rev.verified)
        message = next(a["message"] for a in services.detail(self.employee, self.ws.pk, self.item.pk)["assessment"]
                       if a["kind"] == "unverified")
        self.assertIn("Not yet verified: outer diameter, width, drawing reference, drawing revision.", message)
        with self.assertRaises(ValidationError):
            services.submit(self.employee, self.ws.pk, self.item.pk, self.item.number)
        self.post(ticks=list(ROD))
        self.assertTrue(self.item.revisions.get(number=self.item.number).verified)
        services.submit(self.employee, self.ws.pk, self.item.pk, self.item.number)

    def test_changing_a_verified_value_makes_it_unverified_again(self):
        self.post(ticks=list(ROD))
        self.assertTrue(self.item.revisions.get(number=self.item.number).verified)
        self.post(ticks=list(ROD), width_mm="4.5")          # box still ticked, value changed
        rev = self.item.revisions.get(number=self.item.number)
        self.assertFalse(rev.verified)
        self.assertIsNone(rev.evidence["width_mm"]["verified_by"])
        self.assertEqual(rev.evidence["grade"]["verified_by"], self.employee.pk)

    def test_verify_all_lists_and_verifies_only_unchanged_values(self):
        self.post(ticks="all", width_mm="4.5")
        rev = self.item.revisions.get(number=self.item.number)
        self.assertIsNone(rev.evidence["width_mm"]["verified_by"])
        self.assertTrue(all(rev.evidence[k]["verified_by"] for k in ROD if k != "width_mm"))
        self.post(ticks="all")
        self.assertTrue(self.item.revisions.get(number=self.item.number).verified)

    def test_applying_a_suggestion_keeps_other_values_verified(self):
        self.post(ticks=list(ROD))
        rev = services.save(self.employee, self.ws.pk, self.item.pk, self.item.number, {"drawing_rev": "C"}, False,
                            verified_fields=[k for k in ROD if k != "drawing_rev"])
        self.assertIsNone(rev.evidence["drawing_rev"]["verified_by"])
        self.assertTrue(all(rev.evidence[k]["verified_by"] for k in ROD if k != "drawing_rev"))
        self.assertFalse(rev.verified)

    def test_a_field_outside_the_role_cannot_be_verified(self):
        response = self.post(ticks=["cost"])
        self.assertEqual(response.status_code, 403)


class DraftLabelTests(People):
    """Fix 5 (D-201): a brand-new product showed "Revision 4" before it was ever submitted."""

    def test_draft_saves_then_numbered_revisions_from_the_first_submission(self):
        item = services.create(self.employee, self.ws.pk, "RS-NEW", "rod")
        for facts in ({**ROD, "grade": "N70"}, {"drawing_rev": "B"}, {"drawing_rev": "C"}):
            item.refresh_from_db()
            services.save(self.employee, self.ws.pk, item.pk, item.number, facts, True)
        item.refresh_from_db()
        self.assertEqual(item.number, 4)
        client = Client()
        client.force_login(self.employee)
        page = client.get(reverse("item", args=[self.ws.pk, item.pk])).content.decode()
        self.assertIn("Draft · 3 saves", page)
        self.assertNotIn("Revision 4", page)
        self.assertIn("Draft save 1", page)                        # history still shows every stored save
        self.assertIn("Created", page)
        services.submit(self.employee, self.ws.pk, item.pk, 4)
        page = client.get(reverse("item", args=[self.ws.pk, item.pk])).content.decode()
        self.assertIn("Revision 1", page)
        self.assertNotIn("Revision 4", page)
        services.review(self.reviewer, self.ws.pk, item.pk, 4, True)
        item.refresh_from_db()
        services.save(self.employee, self.ws.pk, item.pk, 4, {"drawing_rev": "D"}, True)
        view = services.detail(self.employee, self.ws.pk, item.pk)
        self.assertEqual(view["revision_label"], "Revision 2")
        self.assertEqual(view["released_label"], "Revision 1")
        self.assertEqual(view["number"], 5)                          # storage unchanged: five stored revisions

    def test_imported_and_seeded_products_keep_their_numbers(self):
        item = self.approved("00002182", ROD)
        self.assertEqual(services.detail(self.sales, self.ws.pk, item.pk)["revision_label"], "Revision 1")


class CompareLinkTests(TestCase):
    """Fix 6: "Showing 5 of 20" next to "Compare the first 4 in full"."""

    def test_the_link_explains_the_limit(self):
        html = (Path(__file__).parent / "templates" / "desk" / "_message.html").read_text()
        self.assertNotIn("Compare the first 4 in full", html)
        self.assertIn("Compare the first 4 side by side (up to 4 at a time)", html)


class CustomerExportTests(People):
    """Step 4: the customer workbook of the approved variant."""

    def workbook(self, item):
        export = services.publish(self.sales, self.ws.pk, item.pk, item.number, "customer")
        book = load_workbook(io.BytesIO(services.download(self.sales, self.ws.pk, export.pk)), read_only=True)
        return [[c for c in row] for sheet in book.worksheets for row in sheet.iter_rows(values_only=True)]

    def test_the_customer_workbook_has_the_code_and_descriptions_and_no_internal_values(self):
        self.approved("00002182", ROD)
        variant = services.create(self.owner, self.ws.pk, "RS-108567", "rod")
        rev = services.save(self.owner, self.ws.pk, variant.pk, variant.number, {
            **ROD, "nominal_mm": "23", "outer_mm": "30", "width_mm": "5", "drawing": "DRW-22295",
            "notes": "INTERNAL NOTE S31", "cost": "9.99"}, True)
        services.submit(self.owner, self.ws.pk, variant.pk, rev.number)
        services.review(self.reviewer, self.ws.pk, variant.pk, rev.number, True)
        variant.refresh_from_db()
        rows = self.workbook(variant)
        text = json.dumps(rows, default=str)
        self.assertIn("RS-108567", text)
        detail = services.detail(self.sales, self.ws.pk, variant.pk)
        self.assertIn(detail["descriptions"]["short"], text)
        self.assertIn(detail["descriptions"]["long"], text)
        for private in ("DRW-22295", "INTERNAL NOTE S31", "9.99", "drawing", "supplier", "cost", "notes"):
            self.assertNotIn(private, text.lower() if private.islower() else text)

    def test_two_variants_differing_only_internally_reach_a_customer_row_only_after_the_flag(self):
        """Session 32 (D-203): identical customer rows are possible only after the shared description was raised and
        confirmed; the rows differ by product code and the confirmation is on record."""
        from .models import DuplicateDecision
        first = self.approved("00002182", ROD)
        item, rev = self.draft("RS-108567", {**ROD, "width_mm": "5", "drawing": "DRW-22295"})
        with self.assertRaisesRegex(ValidationError, "same description as 00002182"):
            services.submit(self.employee, self.ws.pk, item.pk, rev.number)
        services.submit(self.employee, self.ws.pk, item.pk, rev.number, shared_description_confirmed=True)
        services.review(self.reviewer, self.ws.pk, item.pk, rev.number, True)
        item.refresh_from_db()
        first_rows, second_rows = self.workbook(first), self.workbook(item)
        self.assertEqual(len([r for r in first_rows if "00002182" in r]), 1)
        self.assertEqual(len([r for r in second_rows if "RS-108567" in r]), 1)
        self.assertTrue(DuplicateDecision.objects.filter(item=item, other=first, decision="distinct").exists())
