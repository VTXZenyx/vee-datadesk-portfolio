"""Session 25 (D-137 onward): evidence re-checks for reference-resolved choices, exact-size search, comparative
selection, supplier-row families, company-knowledge retrieval and reply integrity.

The OpenAI HTTP boundary is patched (no network); serialized request bodies are inspected where disclosure matters."""
from django.core.exceptions import ValidationError
from django.test import override_settings

from .ai import proposals
from .test_agent import AGENT, answer, call_body
import json
import re
from .test_session24 import BearingsFixture


class ReferenceChoiceApplyTests(BearingsFixture):
    """D-137: "the metal shielded one but rubber sealed" prepared a correct suggestion that could not be applied."""

    def plan(self):
        conversation = self.start()
        self.talk(conversation, "new bearing off the 17 mm metal shielded one but rubber sealed, code BRG-17-RS-X",
                  lambda b, o: answer("Prepared."))
        return conversation

    def test_a_choice_resolved_against_the_reference_applies(self):
        conversation = self.plan()
        pending = list(conversation.proposals.filter(status="pending"))
        field = next(p for p in pending if p.kind == "field")
        self.assertEqual((field.field, field.value), ("seal_type", "Rubber sealed"))
        self.assertIn("reference_choice", field.source["boundary"])
        with override_settings(**AGENT):
            proposals.decide(self.employee, self.ws.pk, conversation, [p.pk for p in pending])
        conversation.refresh_from_db()
        head = conversation.item.revisions.get(number=conversation.item.number)
        self.assertEqual(head.facts["seal_type"], "Rubber sealed")
        self.assertEqual(head.facts["bore_mm"], "17")
        self.assertFalse(head.verified)

    def test_a_manipulated_reference_choice_is_still_refused(self):
        from .models import Item
        conversation = self.plan()
        pending = list(conversation.proposals.filter(status="pending"))
        field = next(p for p in pending if p.kind == "field")
        other = Item.objects.get(workspace=self.ws, material_id="BRG-17-R")
        for forged in ({"product": str(other.pk), "revision": 2}, {"product": field.source["boundary"]
                                                                   ["reference_choice"]["product"], "revision": 1}):
            with self.subTest(forged=forged):
                source = dict(field.source)
                source["boundary"] = {**source["boundary"], "reference_choice": forged}
                type(field).objects.filter(pk=field.pk).update(source=source)
                with override_settings(**AGENT), self.assertRaisesMessage(ValidationError, "evidence is no longer"):
                    proposals.decide(self.employee, self.ws.pk, conversation, [p.pk for p in pending])


from collections import Counter
from decimal import Decimal

from . import finder
from .ai.engine import load_state
from .catalogue import released_revisions
from .test_agent import AgentFixture


class ExactSizeSearchTests(AgentFixture):
    """D-138: a size stated without "around/about" is exact; nearby sizes are alternatives, said so plainly."""

    def sizes(self):
        return Counter(Decimal(v) for v in released_revisions(self.ws.pk).filter(item__family="rod")
                       .values_list("facts__nominal_mm", flat=True) if v)

    def test_exact_size_returns_only_that_size(self):
        size = max((n for n, c in self.sizes().items() if any(abs(o - n) <= 2 and o != n for o in self.sizes())),
                   key=lambda n: self.sizes()[n])
        found = finder.find(self.employee, self.ws.pk, finder.Criteria(family="rod", near=str(size)))
        self.assertTrue(found["results"])
        self.assertEqual({Decimal(r["dimensions"]["nominal_mm"]) for r in found["results"]}, {size})
        self.assertFalse(found["exact_missing"])
        near = finder.find(self.employee, self.ws.pk, finder.Criteria(family="rod", near=str(size), approximate=True))
        self.assertGreater(len({r["dimensions"]["nominal_mm"] for r in near["results"]}), 1)

    def test_no_exact_size_is_stated_and_alternatives_are_labelled(self):
        sizes = self.sizes()
        missing = next(n + Decimal("0.5") for n in sorted(sizes) if n + Decimal("0.5") not in sizes)
        conversation = self.start()
        reply = self.say(conversation, f"rod seals {missing} mm")
        self.assertTrue(reply.data.get("exact_missing"))
        self.assertIn(f"has exactly {missing} mm nominal", reply.text)
        self.assertIn("alternatives rather than matches", reply.text)
        self.assertTrue(all(Decimal(r["dimensions"]["nominal_mm"]) != missing for r in reply.data["results"]))

    def test_approximate_words_keep_the_neighbourhood(self):
        for text, approximate in (("rod seals around 20", True), ("rod seals about 20 mm", True),
                                  ("20mm-ish rod seals", True), ("rod seals 20 mm", False), ("20 rod seals", False)):
            with self.subTest(text=text):
                self.assertEqual(finder.approximate_in(text), approximate)


class SuperlativeReferenceTests(AgentFixture):
    """D-139: "use the narrowest one" is decided from the recorded values of the shown products."""

    def test_unique_narrowest_shown_product_becomes_the_reference(self):
        sizes = Counter(released_revisions(self.ws.pk).filter(item__family="rod")
                        .values_list("facts__nominal_mm", flat=True))
        for size, count in sizes.most_common():
            conversation = self.start()
            shown = self.say(conversation, f"rod seals {size} mm").data.get("results") or []
            widths = [Decimal(r["dimensions"]["width_mm"]) for r in shown if r["dimensions"].get("width_mm")]
            if len(shown) >= 2 and len(widths) == len(shown) and widths.count(min(widths)) == 1:
                break
        else:
            self.skipTest("no shown list with a unique narrowest product")
        narrowest = shown[widths.index(min(widths))]["material_id"]
        self.talk(conversation, "use the narrowest one as a base for a new seal, but 1 mm wider",
                  lambda b, o: answer("Planned."))
        state = load_state(conversation)
        reference = (state.planned or {}).get("reference") or state.reference or {}
        self.assertEqual(reference.get("material_id"), narrowest)


class SupplierRowFamilyTests(AgentFixture):
    """D-140: a supplier row the employee describes by its values is the basis; its family comes from evidence."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from django.conf import settings as conf
        from . import sources
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(cls.owner, cls.ws.pk, path.name, path.read_bytes())
        sources.confirm(cls.owner, cls.ws.pk, document.pk)

    def test_described_supplier_row_sets_the_family_and_values(self):
        conversation = self.start()
        reply = self.say(conversation, "take the supplier's 18 mm seal as the starting point for a new one, "
                                       "code RS-118026")
        pending = self.pending(conversation)
        self.assertIn(("create", "create"), pending, f"{reply.text} {reply.data}")
        self.assertEqual(pending[("create", "create")].family, "rod")
        values = {k[1]: p.value for k, p in pending.items() if k[0] == "field"}
        self.assertEqual((values.get("nominal_mm"), values.get("outer_mm"), values.get("width_mm")), ("18", "26", "4.5"))
        self.apply(conversation)
        conversation.refresh_from_db()
        head = conversation.item.revisions.get(number=conversation.item.number)
        self.assertEqual((conversation.item.family, head.facts["outer_mm"]), ("rod", "26"))
        self.assertFalse(head.verified)

    def test_a_forged_row_family_route_is_refused(self):
        conversation = self.start()
        self.say(conversation, "take the supplier's 18 mm seal as the starting point for a new one, code RS-118026")
        create = conversation.proposals.get(kind="create", status="pending")
        source = dict(create.source)
        source["boundary"] = {**source["boundary"], "route": {**source["boundary"]["route"], "row": 3, "family": "rod"}}
        type(create).objects.filter(pk=create.pk).update(source=source, family="gasket")
        with self.assertRaises(ValidationError):
            self.apply(conversation)

    def test_a_size_no_row_has_selects_nothing(self):
        conversation = self.start()
        reply = self.say(conversation, "take the supplier's 19.5 mm seal as the starting point for a new one")
        self.assertFalse(conversation.proposals.exists())


class DescribedReferenceChangeTests(BearingsFixture):
    """D-141: a creation request that describes its reference plans from it; what follows is the change."""

    def withdraw(self, code, replacement):
        from . import lifecycle
        from .models import Item
        item = Item.objects.get(workspace=self.ws, material_id=code)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item.pk, "retire", "duplicate",
                                               replacement=replacement)
        lifecycle.decide_retirement(self.owner, self.ws.pk, request.pk, True, "test")

    def test_described_reference_with_a_trailing_change_is_planned_not_searched(self):
        self.withdraw("BRG-20-R-OLD", "BRG-20-R")
        conversation = self.start()

        def script(body, outputs):
            # The model would have searched with the change as a condition; DataDesk already planned the step.
            self.assertTrue(outputs and outputs[0]["done"] == "create", outputs)
            return answer("Planned from the rubber sealed 20 mm bearing with C3.")
        self.talk(conversation, "new bearing based on the 20 bore rubber sealed one, C3", script)
        state = load_state(conversation)
        self.assertEqual(((state.planned or {}).get("reference") or {}).get("material_id"), "BRG-20-R")

    def test_withdrawn_twin_is_never_the_reference_and_ambiguity_is_asked(self):
        conversation = self.start()      # BRG-20-R and BRG-20-R-OLD both fit: the step is left to the model to ask

        def script(body, outputs):
            return answer("Two bearings fit that description: which one do you mean?")
        self.talk(conversation, "new bearing based on the 20 bore rubber sealed one, C3", script)
        state = load_state(conversation)
        self.assertIsNone(((state.planned or {}).get("reference") or {}).get("material_id"))
        self.assertFalse(conversation.proposals.exists())


class ApprovalGuidanceTests(AgentFixture):
    """F24-11, F25 themes: approval questions are answered from DataDesk's workflow, never general practice."""

    def test_customer_and_self_sign_off_questions_are_approval_objectives(self):
        from .ai.engine import State
        from .ai.intent import understand
        from .ai.objectives import analyse
        for text in ("once I've filled everything in, what happens before a customer can get it?",
                     "I've checked every value on my draft - can I sign it off myself?",
                     "what needs to happen before we can send it to the customer?"):
            with self.subTest(text=text):
                self.assertIn("approval", analyse(text, understand(text, State()), State()).objectives)

    def test_the_workflow_answer_separates_the_steps(self):
        from .ai.agent import WORKFLOW
        text = WORKFLOW["approval"]
        for phrase in ("verifies", "submits", "Someone else", "nobody can approve their own", "released", "exported"):
            self.assertIn(phrase, text)

    def test_the_model_receives_the_workflow_evidence(self):
        conversation = self.start()
        seen = {}

        def script(body, outputs):
            seen["outputs"] = outputs
            return answer("Someone else has to approve it after you verify and submit it.")
        reply = self.talk(conversation, "I've checked every value on my draft - can I sign it off myself?", script)
        # Either DataDesk answers with its own workflow, or the model words it from that evidence.
        joined = " ".join(str(o) for o in seen.get("outputs", [])) + reply.text
        self.assertTrue("nobody can approve their own" in joined or "Someone else has to approve" in reply.text
                        and "nobody can approve their own" in joined, reply.text)


class AmbiguousComparisonTests(AgentFixture):
    """F24-02: one side of a described comparison fits two shown products: DataDesk asks, then compares."""

    def test_ambiguous_side_is_asked_and_the_answer_completes_the_comparison(self):
        from collections import defaultdict
        rows = released_revisions(self.ws.pk).filter(item__family="rod").select_related("item")
        by_size = defaultdict(list)
        for rev in rows:
            by_size[rev.facts.get("nominal_mm")].append(rev)
        for size, revs in by_size.items():
            conversation = self.start()
            shown = self.say(conversation, f"rod seals around {size} mm").data.get("results") or []
            grades = Counter(r["grade"] for r in shown)
            twice = [g for g, c in grades.items() if c == 2]
            once = [g for g, c in grades.items() if c == 1]
            if twice and once:
                break
        else:
            self.skipTest("no list with a repeated and a unique grade")
        twin, single = twice[0], once[0]

        def script(body, outputs):
            if not outputs:
                refs = [r["ref"] for r in json.loads(body["input"][0]["content"])["memory"]["results_in_order"]][:2]
                return call_body(("compare_products", {"refs": refs, "described": []}))
            self.assertIn("error", outputs[-1])
            return answer("Two shown products fit that: which one do you mean?")
        self.talk(conversation, f"compare the {twin} one with the {single} one", script)
        self.assertFalse(load_state(conversation).comparison)
        chosen = next(r["material_id"] for r in shown if r["grade"] == twin)
        reply = self.say(conversation, chosen)
        self.assertEqual(reply.data.get("intent"), "compare", reply.text)
        expected = {chosen, next(r["material_id"] for r in shown if r["grade"] == single)}
        self.assertEqual({r["material_id"] for r in reply.data.get("compared") or []}, expected)
        self.assertFalse(conversation.proposals.exists())


class ConfiguredRangeTests(BearingsFixture):
    """D24-05 and a silent constraint loss: inclusive ranges, and words before a comparison are still conditions."""

    def find(self, text):
        return finder.find_configured(self.employee, self.ws.pk, text)

    def test_inclusive_ranges_on_one_field(self):
        for text, low, high in (("bearings with a bore from 15 to 17", "15", "17"), ("open bearings 15-17 bore", "15", "17"),
                                ("bearings between 17 and 20 bore", "17", "20")):
            with self.subTest(text=text):
                found = self.find(text)
                self.assertEqual(found["ranges"].get("bore_mm__min"), (">=", low))
                self.assertEqual(found["ranges"].get("bore_mm__max"), ("<=", high))
                self.assertTrue(found["results"])
                self.assertTrue(all(Decimal(low) <= Decimal(r["facts"]["bore_mm"]) <= Decimal(high)
                                    for r in found["results"]))

    def test_words_before_a_range_or_comparison_stay_conditions(self):
        found = self.find("open bearings 15-17 bore")
        self.assertEqual(found["filters"].get("seal_type"), "Open")
        self.assertTrue(all(r["facts"]["seal_type"] == "Open" for r in found["results"]))
        found = self.find("metal shielded bearings with a bore over 17")
        self.assertEqual(found["filters"].get("seal_type"), "Metal shielded")
        self.assertTrue(found["results"])
        self.assertTrue(all(Decimal(r["facts"]["bore_mm"]) > 17 for r in found["results"]))


class ConventionAnswerTests(AgentFixture):
    """Company conventions come from DataDesk: a next free code from the approved pattern, or labelled examples."""

    def test_next_code_question_gets_a_free_code_in_the_approved_pattern(self):
        from unittest.mock import patch
        suggestion = {"code": "QA-RS-1801", "pattern": "QA-RS-9999", "example": "QA-RS-1800", "highest": "QA-RS-1800",
                      "status": "suggested"}
        conversation = self.start()
        with patch("desk.learning.next_code", return_value=suggestion) as called:
            reply = self.say(conversation, "what code should my next rod seal get?")
        called.assert_called_with(self.ws.pk, "rod")
        self.assertIn("is QA-RS-1801. It's a suggestion: nothing is reserved", reply.text)
        self.assertFalse(conversation.proposals.exists())

    def test_without_a_convention_examples_are_labelled_as_examples(self):
        conversation = self.start()
        reply = self.say(conversation, "how do we normally code gaskets?")
        self.assertNotIn("Approved conventions", reply.text)
        self.assertTrue("examples only, not a rule" in reply.text or "Not approved as a rule yet" in reply.text,
                        reply.text)


class DescriptionBoundaryTests(BearingsFixture):
    """Cycle 1 (D24-13): a trailing question and a 'one with ...' change are not part of the reference description."""

    def test_plan_from_described_reference_with_a_change_and_a_question(self):
        conversation = self.start()
        self.talk(conversation, "housings please", lambda b, o: answer("Two housings."))
        self.talk(conversation, "plan a new one from the foot mount one with 4 fixings, what's still missing?",
                  lambda b, o: answer("Planned."))
        state = load_state(conversation)
        self.assertEqual(((state.planned or {}).get("reference") or {}).get("material_id"), "HSG-47-F2")
        self.assertEqual(state.planned.get("family"), "housing")

    def test_description_part_strips_questions_and_keeps_descriptions(self):
        from .ai.interpretation import description_part
        self.assertEqual(description_part("plan one from the open one, what else do you need?").strip(),
                         "plan one from the open one")
        self.assertEqual(description_part("use the one with the 46 OD"), "use the one with the 46 OD")


class DescribedDuplicateTests(BearingsFixture):
    """F24-20 themes: a duplicate question about a product described in words checks the catalogue."""

    def test_described_product_is_checked_against_approved_records(self):
        from types import SimpleNamespace
        from .ai import engine
        from .ai.intent import understand
        from .ai.tools import ToolContext
        from . import services
        ctx = ToolContext(self.employee, self.ws.pk, services.role_for(self.employee, self.ws.pk))
        text = "we're adding a 17 bore metal shielded deep groove bearing - is that already on file?"
        result = engine.duplicates(ctx, None, SimpleNamespace(text=text, pk=0), engine.State(),
                                   understand(text, engine.State()))
        self.assertIn("BRG-17-M", result.text)


class StructuredSearchWordsTests(AgentFixture):
    """Cycle 2 (D25-02): a classification word the model's filters left out is still a condition."""

    def test_type_word_is_kept_when_the_model_sends_only_a_size_range(self):
        rows = list(released_revisions(self.ws.pk).filter(item__family="rod").values_list("facts__classification",
                                                                                           "facts__nominal_mm"))
        kinds = Counter(c for c, _n in rows if c)
        chosen = None
        for kind, count in kinds.most_common():
            word = kind.split()[0].lower()
            if count < 2 or word in ("rod", "seal"):
                continue
            sizes = sorted(Decimal(n) for c, n in rows if c == kind)
            low, high = sizes[0], sizes[-1]
            if any(c != kind and low <= Decimal(n) <= high for c, n in rows):
                chosen = kind
                break
        if chosen is None:
            self.skipTest("no classification with other kinds in its size range")
        conversation = self.start()
        calls = []

        def script(body, outputs):
            if not calls:
                calls.append(1)
                return call_body(("search_products", {
                    "family": "rod", "near_mm": None, "min_mm": None, "max_mm": None, "outer_mm": None,
                    "width_mm": None, "words": [], "keep_previous": False, "configured_family": None,
                    "filters": [{"field": "nominal diameter", "op": "between", "value": "<N1>", "value2": "<N2>"}]}))
            return answer("Here they are.")
        reply = self.talk(conversation, f"{word} seals from {low} to {high} mm", script, DATADESK_AI_EVERY_TURN=True)
        self.assertTrue(calls)
        self.assertTrue(reply.data.get("results"), reply.text)
        self.assertTrue(all(word in (r.get("classification") or "").lower() for r in reply.data["results"]),
                        [r.get("classification") for r in reply.data["results"]])


class EverydayRoutingTests(AgentFixture):
    """Ordinary wording for company questions reaches DataDesk's own evidence (offline phrasing sweep)."""

    def test_issue_approval_provenance_and_learning_phrasings(self):
        from .ai.engine import ISSUE_QUESTION, State
        from .ai.intent import understand
        from .ai.objectives import about_topic, analyse
        for text in ("is anything flagged against BRG-15-O?", "any concerns logged for BRG-17-M?",
                     "does HSG-47-F2 have any outstanding issues"):
            with self.subTest(text=text):
                self.assertTrue(ISSUE_QUESTION.search(text))
        for text in ("what happens after I submit it?", "can I approve my own draft?", "who has to approve a new bearing?"):
            with self.subTest(text=text):
                self.assertEqual(understand(text, State()).intent, "approval_workflow")
        self.assertEqual(understand("please approve RS-100001", State()).intent, "action")
        self.assertEqual(understand("can you approve RS-100001 for me?", State()).intent, "action")
        u = understand("is that value verified?", State())
        self.assertIn("provenance", analyse("is that value verified?", u, State()).objectives)
        u = understand("can you remember how we name things?", State())
        self.assertEqual(about_topic("can you remember how we name things?", u), "business_learning")


class ProfileExportDownloadTests(AgentFixture):
    """D-142: an export made with a versioned profile (Session 23) can be downloaded; manipulation is refused."""

    def setUp(self):
        super().setUp()
        from .test_session23 import Reviewer
        self.reviewer = Reviewer.make(self.ws)

    def test_profile_export_downloads_with_its_columns_only(self):
        from io import BytesIO
        from django.core.exceptions import PermissionDenied
        from openpyxl import load_workbook
        from . import profiles, services
        from .models import Export
        from .test_session23 import item
        draft = profiles.create(self.owner, self.ws.pk, "dist-z", "Distributor", "customer", "rod",
                                [{"field": "material_id", "heading": "Part number"},
                                 {"field": "nominal_mm", "heading": "Rod (mm)"}])
        profiles.activate(self.reviewer, self.ws.pk, draft.pk)
        target = item(self.ws, "QA-RS-4000")
        export = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer", profile_id=draft.pk)
        name, payload = services.release_file(self.owner, self.ws.pk, export.pk)
        rows = list(load_workbook(BytesIO(payload)).active.iter_rows(values_only=True))
        self.assertEqual(rows[0], ("Part number", "Rod (mm)"))
        self.assertEqual(rows[1][0], "QA-RS-4000")
        # The stored export cannot be widened afterwards (append-only trigger), so a released file always matches
        # the profile it was made with.
        from django.db import ProgrammingError, transaction
        with self.assertRaises(ProgrammingError), transaction.atomic():
            Export.objects.filter(pk=export.pk).update(mapping=["material_id", "cost"])
        with self.assertRaises(PermissionDenied):
            services.release_file(self.employee_without_export(), self.ws.pk, export.pk)

    def test_profile_exports_are_listed_on_the_product_page_with_their_layout(self):
        """Continuation (workflow qualification): the product page offered only standard-layout files, so a profile
        export could not be downloaded from the application although the download itself worked."""
        from . import profiles, services
        from .test_session23 import item
        draft = profiles.create(self.owner, self.ws.pk, "dist-l", "Distributor list", "customer", "rod",
                                [{"field": "material_id", "heading": "Part number"}])
        profiles.activate(self.reviewer, self.ws.pk, draft.pk)
        target = item(self.ws, "QA-RS-4000")
        standard = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer")
        laid = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer", profile_id=draft.pk)
        listed = {e["id"]: e for e in services.detail(self.owner, self.ws.pk, target.pk)["exports"]}
        self.assertEqual(set(listed), {standard.pk, laid.pk})
        self.assertEqual((listed[laid.pk]["layout"], listed[laid.pk]["layout_version"]), ("Distributor list", 1))
        self.assertEqual(listed[standard.pk]["layout"], "")
        self.client.force_login(self.owner)
        page = self.client.get(f"/w/{self.ws.pk}/product/{target.pk}/").content.decode()
        self.assertIn("Layout Distributor list (version 1)", page)
        from django.urls import reverse
        self.assertIn(reverse("download", args=[self.ws.pk, laid.pk]), page)
        from . import overview
        self.assertIn(laid.pk, {e["id"] for e in overview.pending_exports(self.owner, self.ws.pk)})

    def test_customer_profile_export_carrying_the_internal_description_is_refused(self):
        """Continuation review: the download re-check exempts nothing; a customer export whose stored columns include
        the internal description (only possible through a defect or direct database writes) is never released."""
        from . import profiles, services
        from .models import Export
        from .test_session23 import item
        draft = profiles.create(self.owner, self.ws.pk, "dist-y", "Distributor", "customer", "rod",
                                [{"field": "material_id", "heading": "Part number"}])
        profiles.activate(self.reviewer, self.ws.pk, draft.pk)
        target = item(self.ws, "QA-RS-4001")
        good = services.publish(self.owner, self.ws.pk, target.pk, target.number, "customer", profile_id=draft.pk)
        services.release_file(self.owner, self.ws.pk, good.pk)
        version = good.approval.family_version
        self.assertTrue(services._export_visibility(good, "rod", version))
        for widened in (["material_id", "internal_description"], ["material_id", "cost"], ["material_id", "drawing"]):
            tampered = Export(approval=good.approval, audience="customer", profile=good.profile,
                              profile_version=good.profile_version, mapping=widened)
            self.assertFalse(services._export_visibility(tampered, "rod", version), widened)

    def employee_without_export(self):
        from django.contrib.auth import get_user_model
        from .models import Membership
        user = get_user_model().objects.create_user("s25_no_export")
        Membership.objects.create(workspace=self.ws, user=user, role="employee", capabilities=["view", "create"])
        return user


class FamilyTemplateLengthTests(AgentFixture):
    def test_template_length_is_estimated_from_allowed_values(self):
        from . import families
        spec = {"label": "Hydraulic fitting", "description": "{label} {size} {shape} {material}",
                "fields": [{"key": "size", "type": "choice", "access": "public", "choices": ["1/4", "3/4"]},
                           {"key": "shape", "type": "choice", "access": "public", "choices": ["Straight", "Elbow 90"]},
                           {"key": "material", "type": "choice", "access": "public", "choices": ["Stainless 316"]},
                           {"key": "cost", "type": "decimal", "access": "restricted"}]}
        self.assertEqual(families.longest_short_description(spec), len("Hydraulic fitting 1/4 Straight Stainless 316"))


class ModelReferenceGuardTests(AgentFixture):
    """Cycle 3 (F24-06): a model reference the employee's description does not fit is never used."""

    def test_reference_outside_the_fitting_products_is_refused(self):
        rows = list(released_revisions(self.ws.pk).filter(item__family="rod").select_related("item"))
        by_size = {}
        for rev in rows:
            by_size.setdefault(rev.facts.get("nominal_mm"), []).append(rev)
        for size, revs in by_size.items():
            conversation = self.start()
            shown = self.say(conversation, f"rod seals {size} mm").data.get("results") or []
            outers = Counter(r["dimensions"].get("outer_mm") for r in shown)
            shared = [o for o, c in outers.items() if o and c >= 2]
            others = [r for r in shown if r["dimensions"].get("outer_mm") not in shared]
            if shared and others:
                break
        else:
            self.skipTest("no list with a shared outer diameter and another product")
        wrong = others[0]["material_id"]

        def script(body, outputs):
            if not any("error" in o for o in outputs) and len(outputs) < 2:
                memory = json.loads(body["input"][0]["content"])["memory"]
                ref = next(r["ref"] for r in memory["results_in_order"] if r["position"] == 1 + [
                    x["material_id"] for x in shown].index(wrong))
                return call_body(("product_step", {"action": "start_or_update_product", "reference": ref,
                                                   "reference_described": None, "changes": [], "new_code": None,
                                                   "family": None}))
            return answer("Which one do you mean?")
        self.talk(conversation, f"base a new one on the {shared[0]} OD one", script)
        state = load_state(conversation)
        self.assertNotEqual(((state.planned or {}).get("reference") or {}).get("material_id"), wrong)
        self.assertFalse(conversation.proposals.exists())


class ConfiguredDuplicateRankingTests(AgentFixture):
    """Cycle 3 (F24-20): duplicate candidates in a larger configured catalogue are ranked by shared values."""

    def test_exact_duplicate_late_in_code_order_is_found(self):
        from django.contrib.auth import get_user_model
        from . import datasets, families
        from .catalogue import similar
        from .models import Membership, Workspace
        ws = Workspace.objects.create(name="Fictional Fasteners (S25 ranking)")
        owner = get_user_model().objects.create_user("s25_f_owner")
        employee = get_user_model().objects.create_user("s25_f_employee")
        Membership.objects.create(workspace=ws, user=owner, role="owner")
        Membership.objects.create(workspace=ws, user=employee, role="employee",
                                  capabilities=["view", "create", "edit", "verify", "submit"])
        families.install(ws.pk, families.TEMPLATES["fasteners"])
        datasets.build_fasteners(ws, employee, owner, count=400)
        bolts = list(released_revisions(ws.pk).filter(item__family="bolt").order_by("item__material_id")
                     .select_related("item"))
        self.assertGreater(len(bolts), 200)
        target = bolts[-1]
        facts = {k: v for k, v in target.facts.items() if k in ("thread", "length_mm", "material", "strength", "finish")}
        ranked = similar(employee, ws.pk, "bolt", facts, limit=5)
        self.assertIn(target.item.material_id, [r["material_id"] for r in ranked])
        self.assertFalse(ranked[0]["differences"])


class PlanValueReplyTests(AgentFixture):
    """Cycle 3 (D24-02): a reply that states a different value than the plan holds is not shown."""

    def test_reply_with_the_reference_width_instead_of_the_planned_width_is_replaced(self):
        rev = next(r for r in released_revisions(self.ws.pk).filter(item__family="rod").select_related("item")
                   if r.facts.get("width_mm") and r.facts["width_mm"] not in ("5", "5.0"))
        code, old = rev.item.material_id, rev.facts["width_mm"]
        conversation = self.start()
        reply = self.talk(conversation, f"make a new rod seal based on {code} but 5 wide",
                          lambda b, o: answer(f"Okay, I've planned it with the width as {old} mm."))
        self.assertNotIn(f"width as {old} mm", reply.text)
        self.assertIn("5", reply.text)


class ReferenceDescriptionValueTests(AgentFixture):
    """Cycle 4 (E25-03): 'from the 40 OD one with 1 mm more OD' changes the OD by +1; 40 described the reference."""

    def test_described_value_is_not_a_new_value_and_the_relative_change_applies(self):
        rows = list(released_revisions(self.ws.pk).filter(item__family="rod").select_related("item"))
        by_size = {}
        for rev in rows:
            by_size.setdefault(rev.facts.get("nominal_mm"), []).append(rev)
        for size, revs in by_size.items():
            outers = Counter(r.facts.get("outer_mm") for r in revs)
            unique = [r for r in revs if r.facts.get("outer_mm") and outers[r.facts["outer_mm"]] == 1]
            if len(revs) >= 2 and unique:
                break
        else:
            self.skipTest("no size with a uniquely described outer diameter")
        target = unique[0]
        conversation = self.start()
        self.say(conversation, f"rod seals {size} mm")
        self.say(conversation, f"new seal from the {target.facts['outer_mm']} OD one with 1 mm more OD, code QA-S25-41")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, target.item.material_id)
        self.assertEqual(Decimal(pending[("field", "outer_mm")].value), Decimal(target.facts["outer_mm"]) + 1)


class PlanProvenanceTests(AgentFixture):
    """Cycle 4 (E25-06): 'where does the grade come from?' on a plan without a code names the reference revision."""

    def test_plan_sources_are_stated(self):
        rev = next(r for r in released_revisions(self.ws.pk).filter(item__family="gasket").select_related("item")
                   if r.facts.get("grade"))
        conversation = self.start()
        self.say(conversation, f"plan a gasket from {rev.item.material_id} with a pack of 50")
        reply = self.say(conversation, "where does the grade come from?")
        self.assertIn(rev.item.material_id, reply.text)
        self.assertIn(f"approved revision {rev.number}", reply.text)
        self.assertIn("pack quantity 50", reply.text)


class SeveralFitsGuardTests(AgentFixture):
    """Cycle 4 (F24-06 regression): a description without 'one' that fits several shown products is still asked."""

    def test_model_choice_among_several_fits_is_refused(self):
        rows = list(released_revisions(self.ws.pk).filter(item__family="rod").select_related("item"))
        by_size = {}
        for rev in rows:
            by_size.setdefault(rev.facts.get("nominal_mm"), []).append(rev)
        for size, revs in by_size.items():
            conversation = self.start()
            shown = self.say(conversation, f"rod seals {size} mm").data.get("results") or []
            outers = Counter(r["dimensions"].get("outer_mm") for r in shown)
            shared = [o for o, c in outers.items() if o and c >= 2]
            if shared:
                break
        else:
            self.skipTest("no shared outer diameter")
        fits = [r["material_id"] for r in shown if r["dimensions"].get("outer_mm") == shared[0]]

        def script(body, outputs):
            if not outputs:
                memory = json.loads(body["input"][0]["content"])["memory"]
                ref = next(r["ref"] for r in memory["results_in_order"]
                           if r["position"] == 1 + [x["material_id"] for x in shown].index(fits[0]))
                return call_body(("product_step", {"action": "start_or_update_product", "reference": ref,
                                                   "reference_described": None, "changes": [], "new_code": None,
                                                   "family": None}))
            return answer("Which one do you mean?")
        self.talk(conversation, f"base a new seal on the {shared[0]} OD seal", script)
        self.assertIsNone(((load_state(conversation).planned or {}).get("reference") or {}).get("material_id"))


class ClosestAnswerTests(AgentFixture):
    """A unique closest product with a runner-up is answered (it raised an error before Session 25)."""

    def test_closest_after_an_approximate_search(self):
        conversation = self.start()
        sizes = sorted({Decimal(v) for v in released_revisions(self.ws.pk).filter(item__family="rod")
                        .values_list("facts__nominal_mm", flat=True) if v})
        self.say(conversation, f"rod seals around {sizes[len(sizes) // 2]} mm")
        reply = self.say(conversation, "which one is closest?")
        self.assertEqual(reply.data.get("intent"), "closest", reply.text)
        self.assertTrue(reply.text.startswith(("Closest by the recorded values", "Closest to what size")) or
                        "tie on the recorded" in reply.text, reply.text)


class OfflinePathResolutionTests(BearingsFixture):
    """Offline (and provider-failure) path: DataDesk's own resolver handles described references and comparisons."""

    def test_described_reference_with_a_changed_choice_offline(self):
        conversation = self.start()
        self.say(conversation, "new bearing off the 17 mm metal shielded one but rubber sealed, code BRG-17-RS-X")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, "BRG-17-M")
        self.assertEqual(pending[("field", "seal_type")].value, "Rubber sealed")

    def test_described_comparison_offline(self):
        conversation = self.start()
        reply = self.say(conversation, "compare the open and metal shielded 17 mm bearings")
        self.assertEqual({r["material_id"] for r in reply.data.get("compared") or []}, {"BRG-17-O", "BRG-17-M"})

    def test_described_comparison_never_falls_back_to_the_first_two(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 25 bore")
        reply = self.say(conversation, "compare the open one with the rubber sealed one")
        self.assertEqual({r["material_id"] for r in reply.data.get("compared") or []}, {"BRG-25-O", "BRG-25-R"})

    def test_plan_with_a_missing_information_question_offline(self):
        conversation = self.start()
        self.say(conversation, "new pulley plan from PLY-24-5-15, nothing else yet - what's missing?")
        state = load_state(conversation)
        self.assertEqual(((state.planned or {}).get("reference") or {}).get("material_id"), "PLY-24-5-15")

    def test_provider_failure_uses_the_full_offline_path(self):
        conversation = self.start()

        def script(body, outputs):
            raise RuntimeError("provider refused")
        reply = self.talk(conversation, "new bearing off the 17 mm metal shielded one but rubber sealed, code BRG-17-RS-Y",
                          script, DATADESK_AI_EVERY_TURN=True)
        self.assertEqual(reply.data.get("worded_by"), "local")
        self.assertTrue(reply.data.get("failure"))
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, "BRG-17-M")


class NoFitInShownListTests(BearingsFixture):
    """A description that fits none of the shown products is reported, never matched elsewhere in the catalogue."""

    def test_described_reference_absent_from_the_shown_list_is_asked(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 25 bore")
        reply = self.say(conversation, "copy the C3 one but 16 wide, code BRG-25-X16")
        self.assertIn("None of the products shown fits “the C3 one”", reply.text)
        self.assertFalse(conversation.proposals.exists())


class LongConversationContextTests(BearingsFixture):
    """Long offline conversation findings: refinements, follow-up questions, earlier lists, honest answers."""

    def test_refinement_follow_up_and_return_to_an_earlier_list(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 17 bore")
        narrowed = self.say(conversation, "only the open ones")
        self.assertEqual([r["material_id"] for r in narrowed.data["results"]], ["BRG-17-O"])
        self.say(conversation, "list the pulleys")
        back = self.say(conversation, "go back to the bearings from before")
        self.assertEqual(back.data.get("intent"), "previous_results")
        self.assertEqual([r["material_id"] for r in back.data["results"]], ["BRG-17-O"])

    def test_issue_question_without_issues_says_so(self):
        reply = self.say(self.start(), "any open issues on BRG-25-O?")
        self.assertIn("No open data issues are recorded", reply.text)

    def test_confidentiality_question_is_answered_from_datadesk(self):
        reply = self.say(self.start(), "can sales staff see the supplier reference?")
        self.assertIn("Sales (export-only) accounts", reply.text)

    def test_closing_remark_keeps_the_work(self):
        conversation = self.start()
        self.say(conversation, "plan a new pulley from PLY-30-5-20")
        reply = self.say(conversation, "ok that's all for now")
        self.assertEqual(reply.data.get("intent"), "casual")
        self.assertEqual(((load_state(conversation).planned or {}).get("reference") or {}).get("material_id"),
                         "PLY-30-5-20")

    def test_duplicate_check_waits_for_identifying_sizes(self):
        from types import SimpleNamespace
        from . import services
        from .ai import engine
        from .ai.intent import understand
        from .ai.tools import ToolContext
        conversation = self.start()
        rows = list(released_revisions(self.ws.pk).filter(item__family="bearing")[:1])
        self.assertTrue(rows)          # bearings are configured: their duplicate check is unchanged here
        ctx = ToolContext(self.employee, self.ws.pk, services.role_for(self.employee, self.ws.pk))
        state = engine.State()
        state.planned = {"family": "rod", "reference": None, "start": 0}
        result = engine.duplicates(ctx, conversation, SimpleNamespace(text="is it a duplicate?", pk=0), state,
                                   understand("is it a duplicate?", state))
        self.assertNotIn("Possibly already in the catalogue", result.text)


class LongConversationFollowUpTests(BearingsFixture):
    """Offline follow-ups from the long fastener and bearing conversations."""

    def withdraw(self, code, replacement):
        from . import lifecycle
        from .models import Item
        item = Item.objects.get(workspace=self.ws, material_id=code)
        request = lifecycle.request_retirement(self.employee, self.ws.pk, item.pk, "retire", "superseded",
                                               replacement=replacement)
        lifecycle.decide_retirement(self.owner, self.ws.pk, request.pk, True, "test")

    def test_withdrawn_reference_named_while_planning_is_explained_and_the_plan_kept(self):
        self.withdraw("BRG-15-O", "BRG-15-M")
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-25-O")
        reply = self.say(conversation, "can I base it on BRG-15-O instead?")
        self.assertIn("BRG-15-M", reply.text)
        self.assertEqual(((load_state(conversation).planned or {}).get("reference") or {}).get("material_id"), "BRG-25-O")

    def test_lifecycle_and_focus_questions(self):
        self.withdraw("BRG-15-O", "BRG-15-M")
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-25-O")
        reply = self.say(conversation, "what replaced BRG-15-O?")
        self.assertIn("BRG-15-M", reply.text)
        conversation = self.start()
        self.say(conversation, "bearings with a 17 bore")
        self.say(conversation, "which one is rubber sealed?")
        reply = self.say(conversation, "what's its outer diameter?")
        self.assertIn("40", reply.text)

    def test_supplier_question_while_planning_never_sets_a_value(self):
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-25-O")
        self.say(conversation, "does the supplier have anything with a 20 bore?")
        self.assertFalse(conversation.proposals.filter(field="supplier_code").exists())
        state = load_state(conversation)
        self.assertEqual(((state.planned or {}).get("reference") or {}).get("material_id"), "BRG-25-O")


class DescribedWordsMustFitTests(BearingsFixture):
    """Long offline conversation: a described product is selected by the words that describe it, never by a generic
    word elsewhere in the sentence, and "which one is open?" points into the list being discussed."""

    ROW = {"material_id": "BRG-X-O", "classification": "Bearing",
           "facts": {"bore_mm": "20", "outer_mm": "47", "width_mm": "14", "seal_type": "Open", "clearance": "CN"}}

    def test_a_single_shown_product_that_contradicts_the_description_is_not_selected(self):
        from .ai.interpretation import described
        self.assertEqual(described("start a new bearing from the rubber sealed one", [self.ROW]), [])
        self.assertEqual([r["material_id"] for r in described("start a new bearing from the open one", [self.ROW])],
                         ["BRG-X-O"])
        self.assertEqual([r["material_id"] for r in described("use the 20 bore one", [self.ROW])], ["BRG-X-O"])

    def test_which_one_question_is_a_lookup_and_an_earlier_list_resolves_the_reference(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 17 bore")
        which = self.say(conversation, "which one is open?")
        self.assertEqual(which.data.get("intent"), "lookup")
        self.assertEqual([r["material_id"] for r in which.data["results"]], ["BRG-17-O"])
        self.assertIn("closure Open", which.text)
        self.say(conversation, "list the pulleys")
        back = self.say(conversation, "back to the 17 bore bearings")
        self.assertIn("BRG-17-R", [r["material_id"] for r in back.data["results"]])
        self.say(conversation, "start a new bearing from the rubber sealed one")
        state = load_state(conversation)
        self.assertEqual(((state.planned or {}).get("reference") or {}).get("material_id"), "BRG-17-R")

    def test_comparison_side_not_shown_is_asked_not_guessed(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 25 bore")
        reply = self.say(conversation, "compare the open one with the C3 one")
        self.assertEqual(reply.data.get("intent"), "clarify")
        self.assertIn("none of the products shown fits “the C3 one”", reply.text)
        self.assertFalse(reply.data.get("compared"))


class FastenerFixture(AgentFixture):
    """A fictional fasteners workspace (configured families) for offline conversation tests."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from django.contrib.auth import get_user_model
        from . import datasets, families
        from .models import Membership, Workspace
        cls.fws = Workspace.objects.create(name="Fictional Fasteners (S25 follow-ups)")
        cls.fowner = get_user_model().objects.create_user("s25_ff_owner")
        cls.femployee = get_user_model().objects.create_user("s25_ff_employee")
        Membership.objects.create(workspace=cls.fws, user=cls.fowner, role="owner")
        Membership.objects.create(workspace=cls.fws, user=cls.femployee, role="employee",
                                  capabilities=["view", "create", "edit", "verify", "submit"])
        families.install(cls.fws.pk, families.TEMPLATES["fasteners"])
        datasets.build_fasteners(cls.fws, cls.femployee, cls.fowner, count=120)

    def chat(self, *turns, conversation=None):
        from .ai import orchestrator
        from .test_engine import LOCAL
        with override_settings(**LOCAL):
            conversation = conversation or orchestrator.start(self.femployee, self.fws.pk)[0]
            replies = []
            for text in turns:
                orchestrator.respond(self.femployee, self.fws.pk, conversation, text)
                replies.append(conversation.messages.filter(author="assistant").order_by("-pk").first())
        return conversation, replies


class FastenerFollowUpTests(FastenerFixture):
    """Long offline fastener conversation: value comparisons, description previews and close duplicates."""

    def test_comparing_shown_products_by_class_is_not_a_trade_term_answer(self):
        conversation, (found,) = self.chat("show me M10 bolts")
        classes = list(dict.fromkeys((r.get("facts") or {}).get("strength") for r in found.data["results"][:6]))
        classes = [c for c in classes if c]
        if len(classes) < 2:
            self.skipTest("the generated list shows one strength class")
        _conversation, (reply,) = self.chat(f"compare the {classes[0]} and {classes[1]} ones", conversation=conversation)
        self.assertNotEqual(reply.data.get("intent"), "general")
        self.assertNotIn("General background", reply.text)

    def test_description_preview_names_the_unknown_value(self):
        _conversation, replies = self.chat("I need a new bolt, 55 long, 8.8, black oxide", "what would its description be?")
        self.assertIn("thread size is not known yet", replies[-1].text)
        self.assertNotIn("Bolt x", replies[-1].text)

    def test_close_duplicates_use_field_names_and_public_values_only(self):
        from .ai.engine import _differences_text
        self.assertEqual(_differences_text("bolt", {"differences": ["length_mm", "finish"],
                                                    "different_values": {"length_mm": "40", "finish": "Zinc plated"}}),
                         "length 40 mm, surface finish Zinc plated")
        text = _differences_text("bolt", {"differences": ["supplier_code"], "different_values": {"supplier_code": "KWF-1"}})
        self.assertNotIn("KWF-1", text)
        self.assertEqual(_differences_text("rod", {"differences": ["outer_mm"], "different_values": {"outer_mm": "30"}}),
                         "outer diameter 30 mm")


class LongConversationPlanTests(BearingsFixture):
    """Long offline conversations, second pass: earlier lists, plan sources, reference changes, direct answers."""

    def test_base_a_new_product_on_is_a_create_request(self):
        from .ai.engine import State
        from .ai.intent import understand
        self.assertEqual(understand("base a new bolt on the shortest one", State()).intent, "create")

    def test_an_earlier_product_that_contradicts_the_shown_list_is_not_used(self):
        from types import SimpleNamespace
        from . import services
        from .ai.agent import Turn
        from .ai.engine import State
        from .ai.tools import ToolContext
        ctx = ToolContext(self.employee, self.ws.pk, services.role_for(self.employee, self.ws.pk))
        state = State()
        state.results = [{"material_id": "BRG-17-O", "family": "bearing", "facts": {"seal_type": "Open"}}]
        state.configured_search = {"family": "bearing", "filters": {"seal_type": "Open"},
                                   "ranges": {"bore_mm__min": [">=", "15"]}}
        from .ai.intent import understand
        turn = Turn(ctx, self.start(), SimpleNamespace(text="x", pk=0, data={}), state, understand("x", state))
        self.assertTrue(turn._contradicts_shown_list({"material_id": "BRG-17-R", "family": "bearing",
                                                      "facts": {"seal_type": "Rubber sealed"}}))
        self.assertTrue(turn._contradicts_shown_list({"material_id": "BRG-10-O", "family": "bearing",
                                                      "facts": {"seal_type": "Open", "bore_mm": "10"}}))
        self.assertFalse(turn._contradicts_shown_list({"material_id": "BRG-25-O", "family": "bearing",
                                                       "facts": {"seal_type": "Open", "bore_mm": "25"}}))
        self.assertFalse(turn._contradicts_shown_list({"material_id": "PLY-24-5-15", "family": "pulley",
                                                       "facts": {"teeth": "24"}}))

    def test_comparison_across_an_earlier_list(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 17 bore")
        self.say(conversation, "list the pulleys")
        reply = self.say(conversation, "compare the rubber sealed one with the 24 tooth one")
        self.assertEqual({r["material_id"] for r in reply.data.get("compared") or []}, {"BRG-17-R", "PLY-24-5-15"})

    def test_a_changed_plan_value_is_attributed_to_the_employee(self):
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-25-O")
        self.say(conversation, "C3 clearance")
        reply = self.say(conversation, "where did the clearance come from?")
        self.assertTrue(reply.text.startswith("Clearance class C3: from your message"), reply.text)
        self.assertNotIn("clearance class CN", reply.text)
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-17-O")
        self.say(conversation, "make it 1 mm wider")
        reply = self.say(conversation, "where did the width come from?")
        self.assertIn("calculated from BRG-17-O's 12 mm + 1 mm", reply.text)

    def test_still_in_use_question_is_answered_directly(self):
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-17-O")
        reply = self.say(conversation, "is BRG-25-O still in use?")
        self.assertEqual(reply.data.get("intent"), "lookup")
        self.assertIn("It is still in use", reply.text)

    def test_reference_change_after_the_plan_was_prepared(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 17 bore")
        self.say(conversation, "start a new bearing from the rubber sealed one")
        self.say(conversation, "C3 clearance")
        self.say(conversation, "code BRG-T-17C3")
        self.assertEqual(self.pending(conversation)[("create", "create")].reference.item.material_id, "BRG-17-R")
        self.say(conversation, "can I base it on BRG-25-O instead?")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, "BRG-25-O")
        self.assertEqual(pending[("create", "create")].value, "BRG-T-17C3")
        self.assertEqual(pending[("field", "clearance")].value, "C3")
        self.assertNotIn(("field", "seal_type"), pending)     # "the rubber sealed one" described the old reference

    def test_verification_question_is_answered_directly(self):
        conversation = self.start()
        self.say(conversation, "plan a new bearing from BRG-17-O")
        self.say(conversation, "make it 1 mm wider")
        self.say(conversation, "code BRG-T-17W")
        reply = self.say(conversation, "is the width verified?")
        self.assertTrue(reply.text.startswith("Not yet"), reply.text)


class FastenerPlanQuestionTests(FastenerFixture):
    """Plan questions and corrections in the fastener conversation."""

    def test_plan_field_question_answers_from_the_plan(self):
        _conversation, replies = self.chat("I need a new bolt, 55 long, 8.8, black oxide", "what's the pitch going to be?")
        self.assertIn("The plan has no pitch yet", replies[-1].text)
        self.assertNotIn("General background", replies[-1].text)

    def test_the_replaced_value_in_a_correction_is_not_unexplained(self):
        _conversation, replies = self.chat("I need a new bolt, 55 long, 8.8, black oxide", "code BLT-T-5501",
                                           "actually the length should be 50, not 55")
        self.assertIn("length 50 mm", replies[-1].text)
        self.assertNotIn("couldn't tell which detail", replies[-1].text)


class PlanKeptWhileAskingTests(BearingsFixture):
    """When no shown product fits the described reference, DataDesk asks for it and keeps planning the new product;
    the words that described the reference never become the new product's values."""

    def test_changes_after_the_question_belong_to_the_plan(self):
        conversation = self.start()
        self.say(conversation, "bearings with a 25 bore")
        asked = self.say(conversation, "base a new bearing on the C3 one")
        self.assertIn("None of the products shown fits “the C3 one”", asked.text)
        self.assertEqual((load_state(conversation).planned or {}).get("family"), "bearing")
        reply = self.say(conversation, "make it 16 wide")
        self.assertEqual(reply.data.get("intent"), "create")
        self.assertIn("16", reply.text)
        self.assertNotIn("C3", reply.text)          # "the C3 one" described the reference, not the new bearing


class FieldNameInDescriptionTests(BearingsFixture):
    """Cycle 5 (E25-08 offline): a field name inside a description ("the class 8 one") is not a descriptive word."""

    def test_field_name_and_number_select_the_product(self):
        from .ai.interpretation import described
        rows = [{"material_id": "NUT-A", "facts": {"thread": "M16", "property_class": "8", "finish": "Hot-dip galvanised"}},
                {"material_id": "NUT-B", "facts": {"thread": "M16", "property_class": "10", "finish": "Hot-dip galvanised"}}]
        self.assertEqual([r["material_id"] for r in described("new nut from the class 8 one but zinc plated", rows)],
                         ["NUT-A"])


class SimilarToolOutputTests(AgentFixture):
    """Disclosure unchanged: the model-facing similar-products tool never carries DataDesk's duplicate wording values."""

    def test_find_similar_products_output_has_no_different_values(self):
        from .ai.tools import ToolContext, call
        ctx = ToolContext(self.employee, self.ws.pk, "operator")      # the legacy tool loop's role names
        out = call(ctx, "find_similar_products", {"family": "rod", "facts": {"nominal_mm": "20", "width_mm": "99"},
                                                  "limit": 3})
        self.assertNotIn("error", out)
        self.assertTrue(out["candidates"])
        self.assertTrue(all("different_values" not in row for row in out["candidates"]))


class DuplicateWordingDisclosureTests(BearingsFixture):
    """Review C: the close-duplicate wording's values ("differs in closure (2RS)") never widen provider disclosure."""

    def _close_result(self):
        from .ai import engine
        from .ai.intent import understand
        from .ai.tools import ToolContext
        from . import services
        from types import SimpleNamespace
        ctx = ToolContext(self.employee, self.ws.pk, services.role_for(self.employee, self.ws.pk))
        for rev in released_revisions(self.ws.pk).filter(item__family="bearing").select_related("item")[:40]:
            text = f"is there already something like {rev.item.material_id}?"
            u = understand(text, engine.State())
            if not u.targets:
                continue
            result = engine.duplicates(ctx, None, SimpleNamespace(text=text, pk=0), engine.State(), u)
            if result.text.startswith("No exact duplicate. Close"):
                return result
        self.skipTest("no bearing with a close duplicate in the generated catalogue")

    def test_configured_close_duplicates_stay_in_datadesk_words(self):
        from types import SimpleNamespace
        from .ai.agent import Turn
        from .ai.projection import Mask
        result = self._close_result()
        self.assertTrue(result.data.get("local_only"))
        self.assertTrue(result.data.get("private"))
        stub = SimpleNamespace(mask=Mask(self.ws.pk), local_reply=False, shared_fields=lambda family: None)
        projected = json.dumps(Turn.project_result(stub, result))
        for value in result.data["private"]:
            self.assertNotIn(value, projected)
        self.assertTrue(stub.local_reply)

    def test_unshared_grade_of_a_close_seal_is_redacted(self):
        from types import SimpleNamespace
        from .ai.agent import Turn
        from .ai.engine import _difference_disclosure, Result
        from .ai.projection import Mask
        from . import policy
        from .ai.tools import ToolContext
        policy.set_ai_share(self.ws.pk, [c for c in policy.ai_share(self.ws.pk) if c != "grade"])
        ctx = ToolContext(self.employee, self.ws.pk, "operator")
        rows = [{"material_id": "RS-1", "differences": ["grade"], "different_values": {"grade": "PU93"}},
                {"material_id": "RS-2", "differences": ["outer_mm"], "different_values": {"outer_mm": "31"}}]
        data = _difference_disclosure(ctx, "rod", rows)
        self.assertEqual(data, {"private": ["PU93"]})
        result = Result("duplicates", "No exact duplicate. Close, each differing in one value: RS-1 (grade PU93), "
                        "RS-2 (outer diameter 31 mm).", {"duplicates": [], **data})
        stub = SimpleNamespace(mask=Mask(self.ws.pk), local_reply=False, shared_fields=lambda family: None)
        summary = Turn.project_result(stub, result)["summary"]
        self.assertNotIn("PU93", summary)
        self.assertIn("31 mm", summary)            # dimensions are always part of the provider projection
        policy.set_ai_share(self.ws.pk, [*policy.ai_share(self.ws.pk), "grade"])
        self.assertEqual(_difference_disclosure(ctx, "rod", rows), {})



class LookupSummaryDisclosureTests(AgentFixture):
    """Review C (pre-existing, found in Session 25): an unshared classification or grade never reaches the model through
    a tool summary ("P1 is a rod seal. U-cup rod seal, grade N70.") - only through the policy-masked rows, if at all."""

    def test_unshared_classification_and_grade_are_withheld_from_lookup_summaries(self):
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions"])
        rev = released_revisions(self.ws.pk).filter(item__family="rod").select_related("item").first()
        conversation = self.start()
        self.talk(conversation, f"tell me about {rev.item.material_id}", lambda b, o: answer("It is a rod seal."))
        self.assertTrue(any(b'"done\\": \\"lookup' in raw or b'\\"done\\":\\"lookup' in raw for raw in self.bodies))
        for raw in self.bodies:
            for secret in (rev.facts["classification"], rev.facts["grade"], rev.item.material_id):
                self.assertNotIn(secret.encode(), raw)


class ProvenanceDisclosureTests(AgentFixture):
    """Continuation review (pre-existing): plan provenance names supplier documents, rows and supplier references;
    the answer is shown in DataDesk's words and none of it reaches the model."""

    def test_supplier_document_sources_stay_local(self):
        from django.conf import settings as django_settings
        from . import sources
        path = django_settings.BASE_DIR / "fixtures" / "supplier-gaskets.csv"
        staged = sources.stage(self.employee, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.employee, self.ws.pk, staged.pk)
        conversation = self.start()
        self.say(conversation, "new gasket code S16-AG-SUP, nominal 20 mm")
        self.say(conversation, "fill the rest from the supplier files")
        self.bodies = []
        reply = self.talk(conversation, "where did those values come from?",
                          lambda b, o: answer("They came from the sources listed.") if o
                          else call_body(("explain_sources", {"ref": None})), DATADESK_AI_EVERY_TURN=True)
        self.assertEqual(reply.data["worded_by"], "local")
        self.assertIn("supplier-gaskets.csv, row 3", reply.text)
        self.assertTrue(self.bodies)
        for raw in self.bodies:
            for secret in (b"supplier-gaskets", b"AX-2002"):
                self.assertNotIn(secret, raw)


class StaleComparisonProvenanceTests(AgentFixture):
    """Continuation (canary sweep): a comparison made earlier no longer answers "where did those values come from?"
    once a new product is being prepared; straight after a comparison it still does."""

    def test_those_values_are_the_product_in_progress(self):
        conversation = self.start()
        self.say(conversation, "compare QA-RS-4000 and QA-RS-4001")
        self.say(conversation, "new rod seal based on QA-RS-4001, 1 mm wider, code S25-PROV-1")
        self.say(conversation, "what's left?")
        reply = self.say(conversation, "where did those values come from?")
        self.assertIn("Where the values come from", reply.text)
        self.assertIn("calculated as", reply.text)
        self.assertNotIn("The comparison used only these approved records", reply.text)

    def test_straight_after_a_comparison_the_compared_records_are_traced(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4001, 1 mm wider, code S25-PROV-2")
        self.say(conversation, "compare QA-RS-4000 and QA-RS-4001")
        reply = self.say(conversation, "where did those figures come from?")
        self.assertIn("The comparison used only these approved records", reply.text)


class ChosenSupplierRowTests(AgentFixture):
    """Continuation (disclosure sweep): after DataDesk lists supplier rows, choosing one fills the new product from it.
    Following DataDesk's own suggestion ("use the first supplier row") used to list the same row again."""

    def setUp(self):
        super().setUp()
        from . import sources
        sheet = ("Supplier part,Description,Nominal (mm),Outer (mm),Width (mm)\n"
                 "QK-ROW-71,U-cup rod seal (fictional),47.5,57.5,6\n").encode()
        sources.confirm(self.employee, self.ws.pk, sources.stage(self.employee, self.ws.pk, "row-sheet.csv", sheet).pk)

    def prepared(self):
        conversation = self.start()
        reference = released_revisions(self.ws.pk).filter(item__family="rod").select_related("item").first()
        self.say(conversation, f"new rod seal based on {reference.item.material_id}, code S25-ROW-1")
        listed = self.say(conversation, "anything in the supplier files for a 47.5 rod seal?")
        self.assertIn("QK-ROW-71", listed.text)
        return conversation

    def suggested(self, conversation):
        return {p.field: (p.value, p.origin) for p in conversation.proposals.filter(status="pending", kind="field")}

    def test_choosing_the_listed_row_suggests_its_values(self):
        for text in ("use the first supplier row", "take the sizes from that supplier row", "use that row"):
            with self.subTest(text=text):
                conversation = self.prepared()
                reply = self.say(conversation, text)
                values = self.suggested(conversation)
                self.assertEqual(values.get("nominal_mm"), ("47.5", "imported"), reply.text)
                self.assertEqual(values.get("outer_mm"), ("57.5", "imported"))
                self.assertIn("From supplier document row-sheet.csv row 2", reply.text)

    def test_only_the_named_fields_are_taken_and_known_values_are_kept(self):
        conversation = self.prepared()
        self.say(conversation, "make the width 7")
        reply = self.say(conversation, "take the nominal and outer diameter from that supplier row")
        values = self.suggested(conversation)
        self.assertEqual(values.get("nominal_mm"), ("47.5", "imported"))
        self.assertEqual(values.get("outer_mm"), ("57.5", "imported"))
        self.assertEqual(values.get("width_mm", ("",))[0], "7")
        self.assertIn("width 7 mm (the row says 6 mm)", reply.text)


class ApplyGuidanceTests(AgentFixture):
    """Continuation (offline review): "apply them" after DataDesk prepared suggestions says where applying happens
    instead of "That one's outside what I can see"."""

    def test_apply_requests_point_to_the_panel(self):
        for text in ("apply them", "ok apply all", "go ahead", "accept all", "looks good, save it"):
            with self.subTest(text=text):
                conversation = self.start()
                self.say(conversation, "new gasket code S25-GK-APPLY, nominal 20 mm")
                reply = self.say(conversation, text)
                self.assertIn("Apply selected", reply.text)
                self.assertIn("creates the draft S25-GK-APPLY", reply.text)
                self.assertNotIn("outside what I can see", reply.text)
                self.assertTrue(conversation.proposals.filter(status="pending").exists())   # nothing applied

    def test_a_plan_without_a_code_asks_for_the_code(self):
        conversation = self.start()
        reference = released_revisions(self.ws.pk).filter(item__family="rod").select_related("item").first()
        self.say(conversation, f"new rod seal based on {reference.item.material_id}, 1 mm wider")
        reply = self.say(conversation, "apply it")
        self.assertIn("needs its product code first", reply.text)


class LongConversationSealsTests(AgentFixture):
    """Continuation (offline long seals conversation, 34 turns): list questions, earlier lists by their words, the
    suggested code, lifecycle, plan questions, values kept from the reference and reference changes."""

    def test_extreme_value_among_the_shown_products_keeps_the_list(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        shown = load_state(conversation).results
        reply = self.say(conversation, "which of these has the biggest outer diameter?")
        best = max(Decimal(r["dimensions"]["outer_mm"]) for r in shown)
        winners = [r["material_id"] for r in shown if Decimal(r["dimensions"]["outer_mm"]) == best]
        self.assertEqual(reply.data["intent"], "list_extreme")
        self.assertTrue(all(code in reply.text for code in winners), reply.text)
        self.assertIn(f"{best.normalize():f} mm", reply.text)
        self.assertEqual([r["material_id"] for r in load_state(conversation).results],
                         [r["material_id"] for r in shown])

    def test_an_earlier_list_is_reopened_by_the_words_that_described_it(self):
        conversation = self.start()
        self.say(conversation, "wiper seals around 40")
        wipers = [r["material_id"] for r in load_state(conversation).results]
        self.say(conversation, "spiral wound gaskets about 50 mm")
        reply = self.say(conversation, "ok go back to the wipers from before")
        self.assertEqual(reply.data["intent"], "previous_results")
        self.assertEqual([r["material_id"] for r in load_state(conversation).results], wipers)

    def test_what_replaced_it_answers_about_the_withdrawn_product_in_focus(self):
        from . import lifecycle
        from .models import Item
        from .test_session23 import Reviewer
        reviewer = Reviewer.make(self.ws, "s25_withdraw_reviewer")
        old = Item.objects.get(workspace=self.ws, material_id="QA-RS-4001")
        request = lifecycle.request_retirement(self.employee, self.ws.pk, old.pk, "retire", "superseded",
                                               replacement="QA-RS-4000")
        lifecycle.decide_retirement(reviewer, self.ws.pk, request.pk, True)
        conversation = self.start()
        first = self.say(conversation, "tell me about QA-RS-4001")
        self.assertNotIn("currently approved", first.text)
        self.assertIn("now withdrawn", first.text)
        reply = self.say(conversation, "what replaced it?")
        self.assertTrue(reply.text.startswith("QA-RS-4001 was replaced by QA-RS-4000."), reply.text)

    def test_planned_value_questions_and_verification_while_planning(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider")
        width = self.say(conversation, "what's the planned width now?")
        self.assertIn("calculated from QA-RS-4000's", width.text)
        verified = self.say(conversation, "is the width verified yet?")
        self.assertTrue(verified.text.startswith("Not yet"), verified.text)
        changed = self.say(conversation, "what changed in the plan?")
        self.assertEqual(changed.data["intent"], "provenance")

    def test_keeping_a_value_from_the_reference_replaces_the_one_given_earlier(self):
        from .models import Item
        reference = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        outer = reference.revisions.get(number=reference.number).facts["outer_mm"]
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider and outer diameter 99")
        planned = self.say(conversation, "hmm no, keep the outer diameter from the reference")
        self.assertIn(f"Outer diameter is back to {outer} mm, the same as QA-RS-4000", planned.text)
        prepared = self.say(conversation, "call it S25-KEEP-1")
        self.assertNotIn("outer diameter 99", prepared.text)
        self.assertEqual(self.pending(conversation)[("field", "outer_mm")].value, outer)
        sources = self.say(conversation, "where did the outer diameter come from?")
        self.assertIn("kept from the reference at your request", sources.text)
        for text in ("same outer diameter as the reference", "use the reference's outer diameter"):
            with self.subTest(text=text):
                other = self.start()
                self.say(other, "new rod seal based on QA-RS-4000, outer diameter 99")
                reply = self.say(other, text)
                self.assertIn(f"Outer diameter is back to {outer} mm, the same as QA-RS-4000", reply.text)

    def test_a_new_reference_recalculates_relative_changes_for_seals(self):
        from .models import Item
        widths = {code: Decimal(Item.objects.get(workspace=self.ws, material_id=code).revisions.order_by(
            "-number").first().facts["width_mm"]) for code in ("QA-RS-4000", "QA-RS-1600")}
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider")
        self.say(conversation, "call it S25-REBASE-1")
        reply = self.say(conversation, "actually make the reference QA-RS-1600 instead")
        expected = f"{(widths['QA-RS-1600'] + 1).normalize():f}"
        self.assertEqual(self.pending(conversation)[("field", "width_mm")].value, expected, reply.text)
        self.assertIn("calculated from QA-RS-1600's", reply.text)


class SuggestedCodeTests(AgentFixture):
    """Continuation: "use that code" after DataDesk suggested the next free code; the acceptance is evidence that is
    re-checked when the draft is created."""

    def suggest(self, conversation):
        from unittest.mock import patch
        suggestion = {"code": "QA-RS-8801", "pattern": "QA-RS-9999", "example": "QA-RS-1800", "highest": "QA-RS-1800",
                      "status": "suggested"}
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider")
        with patch("desk.learning.next_code", return_value=suggestion):
            return self.say(conversation, "what's the next free rod seal code?")

    def test_the_suggested_code_is_used_and_the_draft_can_be_created(self):
        conversation = self.start()
        self.suggest(conversation)
        reply = self.say(conversation, "use that code")
        self.assertIn("I've prepared a new manufactured rod seal, QA-RS-8801", reply.text)
        create = self.pending(conversation)[("create", "create")]
        self.assertEqual(create.source["boundary"]["identity"]["kind"], "accepted_suggestion")
        self.assertEqual(self.apply(conversation).material_id, "QA-RS-8801")

    def test_a_changed_suggestion_message_invalidates_the_evidence(self):
        from django.core.exceptions import ValidationError
        conversation = self.start()
        self.suggest(conversation)
        self.say(conversation, "use that code")
        suggested = conversation.messages.filter(author="assistant", data__suggested_code__isnull=False).last()
        suggested.data = {**suggested.data, "suggested_code": {"family": "rod", "code": "QA-RS-0000"}}
        suggested.save(update_fields=["data"])
        with self.assertRaises(ValidationError):
            self.apply(conversation)
        conversation.refresh_from_db()
        self.assertIsNone(conversation.item)

    def test_without_a_suggestion_use_that_code_does_not_invent_one(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider")
        reply = self.say(conversation, "use that code")
        self.assertFalse(conversation.proposals.filter(kind="create").exists(), reply.text)


class PlanSupplierRowFieldTests(AgentFixture):
    """Continuation: while planning, a supplier row chosen "for the outer diameter" supplies only that field (the later
    instruction wins), and "1 mm wider" said about the reference stays relative to the reference."""

    def setUp(self):
        super().setUp()
        from . import sources
        sheet = ("Supplier part,Nominal (mm),Outer (mm),Width (mm)\nQK-PLAN-1,40,51,7\n").encode()
        sources.confirm(self.employee, self.ws.pk, sources.stage(self.employee, self.ws.pk, "plan-row.csv", sheet).pk)

    def test_named_field_from_the_row_and_reference_based_width(self):
        from .models import Item
        reference = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        width = Decimal(reference.revisions.get(number=reference.number).facts["width_mm"])
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider and outer diameter 99")
        self.say(conversation, "check the supplier files for a 40 rod seal")
        reply = self.say(conversation, "use the first supplier row for the outer diameter")
        self.assertIn("gives outer diameter 51 mm; I'll suggest that", reply.text)
        self.assertIn("Outer diameter is now 51 mm", reply.text)
        self.say(conversation, "call it S25-ROWPLAN-1")
        pending = self.pending(conversation)
        self.assertEqual(Decimal(pending[("field", "width_mm")].value), width + 1)       # still relative to the reference
        self.assertEqual(pending[("field", "outer_mm")].value, "51")
        self.assertEqual(pending[("field", "outer_mm")].origin, "imported")
        self.assertNotIn(("field", "nominal_mm"), pending)       # not asked for: the row's nominal is not used
        self.assertEqual(pending[("field", "width_mm")].value, f"{(width + 1).normalize():f}")


class LongConversationFastenerTests(FastenerFixture):
    """Continuation (offline long fastener conversation, 31 turns): configured-family plans and list questions."""

    def reference(self, finish="Zinc plated"):
        from .catalogue import released_revisions
        return next(r for r in released_revisions(self.fws.pk).filter(item__family="bolt").select_related("item")
                    if r.facts.get("finish") == finish and r.facts.get("length_mm") not in (None, "", "N/A"))

    def test_relative_change_and_keeping_the_reference_value_in_a_configured_plan(self):
        ref = self.reference()
        length = Decimal(ref.facts["length_mm"])
        code = ref.item.material_id
        conversation, replies = self.chat(f"I need a new bolt based on {code}", "make it 40 mm longer")
        self.assertIn(f"Length is now {(length + 40).normalize():f} mm (calculated: {length.normalize():f} + 40 from {code})", replies[-1].text)
        self.assertNotIn(f"Noted from you: length {(length + 40).normalize():f}", replies[-1].text)
        conversation, replies = self.chat("hmm, keep the length from the reference and change the finish to black oxide",
                                          "what's the planned length now?", conversation=conversation)
        self.assertIn(f"Length is back to {length.normalize():f} mm", replies[0].text)
        self.assertIn("kept from the reference at your request", replies[1].text)
        conversation, replies = self.chat("code S25-BOLT-KEEP", conversation=conversation)
        pending = {p.field: p.value for p in conversation.proposals.filter(status="pending", kind="field")}
        self.assertEqual(Decimal(pending.get("length_mm", ref.facts["length_mm"])), length)   # the reference's own length
        self.assertEqual(pending.get("finish"), "Black oxide")

    def test_plan_questions_are_not_taken_as_plan_changes(self):
        ref = self.reference()
        conversation, replies = self.chat(f"tell me about {ref.item.material_id}", f"new bolt based on {ref.item.material_id}",
                                          "how are our bolt codes formatted?", "what's the next free bolt code?",
                                          "use that code", "where did the length come from?")
        self.assertEqual(replies[2].data["intent"], "conventions")
        self.assertEqual(replies[3].data["intent"], "conventions")
        self.assertIn("type the code your team assigns", replies[4].text)
        self.assertNotIn("come from its approved record in this workspace", replies[5].text)   # the plan, not the focus

    def test_provenance_never_lists_a_replaced_reference_value_as_copied(self):
        ref = self.reference()
        length = Decimal(ref.facts["length_mm"])
        new = (length + 5).normalize()
        conversation, replies = self.chat(f"new bolt based on {ref.item.material_id}, length {new:f}", "code S25-BOLT-PROV",
                                          "where did the values come from?")
        self.assertIn(f"Length {new:f}: suggested from your message", replies[-1].text)
        self.assertNotIn(f"Length {length.normalize():f}: copied", replies[-1].text)

    def test_property_class_by_its_last_word_and_list_questions(self):
        conversation, replies = self.chat("a new nut - M10, zinc plated, class 8")
        self.assertIn("property class 8", replies[0].text)
        self.assertNotIn("couldn't tell which detail 8", replies[0].text)
        conversation, replies = self.chat("M10 bolts", "which of these is the longest?", "and the shortest?")
        self.assertEqual(replies[1].data["intent"], "list_extreme")
        self.assertEqual(replies[2].data["intent"], "list_extreme")
        self.assertIn("shortest length", replies[2].text)


class LongConversationBearingsTests(BearingsFixture):
    """Continuation (offline long bearings conversation, 25 turns)."""

    def test_a_change_survives_the_question_which_reference(self):
        conversation = self.start()
        self.say(conversation, "what bearings do we have with a 20 mm bore?")
        asked = self.say(conversation, "I want to make a new bearing from the rubber sealed one but with C3 clearance")
        if asked.data.get("intent") != "clarify":
            self.skipTest("only one rubber sealed 20 mm bearing in this catalogue")
        reply = self.say(conversation, "actually use the open one as the base instead")
        self.assertIn("based on BRG-20-O", reply.text)
        self.assertIn("clearance class C3", reply.text)
        self.assertNotIn("closure Rubber sealed", reply.text)    # the words described the first reference

    def test_earlier_list_lists_and_questions(self):
        conversation = self.start()
        self.say(conversation, "what bearings do we have with a 20 mm bore?")
        everything = [r["material_id"] for r in load_state(conversation).results]
        self.say(conversation, "which of them is sealed?")
        self.say(conversation, "list our timing pulleys please")
        back = self.say(conversation, "back to the 20 bore bearings")
        self.assertEqual([r["material_id"] for r in load_state(conversation).results], everything, back.text)
        issue = self.say(conversation, "anything known to be wrong with BRG-20-O?")
        self.assertEqual(issue.data["intent"], "lookup")
        flow = self.say(conversation, "and what happens after I submit it?")
        self.assertEqual(flow.data["intent"], "approval_workflow")

    def test_a_superlative_question_while_planning_does_not_change_the_plan(self):
        conversation = self.start()
        self.say(conversation, "what bearings do we have with a 20 mm bore?")
        self.say(conversation, "new bearing based on BRG-20-O")
        before = load_state(conversation).planned
        reply = self.say(conversation, "which bearing is the widest of the 20 bore ones?")
        self.assertEqual(reply.data["intent"], "list_extreme")
        self.assertEqual(load_state(conversation).planned, before)

    def test_a_listed_supplier_row_chosen_for_one_field_while_planning(self):
        conversation = self.start()
        self.say(conversation, "new bearing based on BRG-20-O")
        listed = self.say(conversation, "does the supplier have a 20 bore rubber sealed C3 bearing?")
        self.assertIn("EXT-R47", listed.text)
        planned = self.say(conversation, "use that row for the clearance")
        self.assertIn("gives clearance class C3", planned.text)
        self.assertNotIn("copy its bore 20 mm, outside diameter 47 mm, overall width 14 mm, bearing construction Deep "
                         "groove, closure Open and clearance class CN", planned.text)
        self.say(conversation, "code S25-BRG-ROW")
        pending = self.pending(conversation)
        self.assertEqual((pending[("field", "clearance")].value, pending[("field", "clearance")].origin),
                         ("C3", "imported"))
        self.assertNotIn(("field", "seal_type"), pending)      # only the clearance was asked for


class ListedRowsAndRolloverTests(AgentFixture):
    """Continuation: listed supplier rows that disagree are compared with the reference; "what changed in the plan?"
    after a rollover answers about the product in progress."""

    def setUp(self):
        super().setUp()
        from . import sources
        sheet = ("Supplier part,Nominal (mm),Outer (mm),Width (mm)\nQK-DIS-1,40,51,7\nQK-DIS-2,40,52,7\n").encode()
        sources.confirm(self.employee, self.ws.pk, sources.stage(self.employee, self.ws.pk, "dis-rows.csv", sheet).pk)

    def test_disagreeing_rows_are_compared_with_the_reference(self):
        from .models import Item
        reference = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-4000")
        self.say(conversation, "check the supplier files for a 40 rod seal")
        reply = self.say(conversation, "the two rows disagree on the outer - which one matches our reference?")
        self.assertIn("QK-DIS-1", reply.text)
        self.assertIn("QK-DIS-2", reply.text)
        outer = reference.revisions.get(number=reference.number).facts["outer_mm"]
        self.assertIn(f"QA-RS-4000 (the reference) records {outer} mm", reply.text)
        self.assertNotIn("I don't see conflicting values", reply.text)

    def test_what_changed_after_a_rollover_is_about_the_plan(self):
        from unittest.mock import patch
        from .ai import orchestrator
        conversation = self.start()
        self.say(conversation, "rod seals around 40")
        self.say(conversation, "new rod seal based on QA-RS-4000, 1 mm wider")
        with patch("desk.ai.orchestrator.MAX_MESSAGES", conversation.messages.count()):
            new = orchestrator.continue_from(self.employee, self.ws.pk, conversation)[0]
        reply = self.say(new, "what changed in the plan?")
        self.assertNotIn("These results come from approved catalogue revisions", reply.text)
        self.assertIn("Calculated from your changes", reply.text)
