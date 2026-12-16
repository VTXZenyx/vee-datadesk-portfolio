"""Session 22 (D-106 to D-109): model-proposed operations validated against the employee's words, locally
resolved descriptions, supplier browsing by stated values and comparatives, and bounded nearest-size search.

The OpenAI HTTP boundary is patched (no network); serialized request bodies are inspected."""
import json

from django.test import SimpleTestCase

from .ai import interpretation
from .ai.projection import Mask, masked_words
from .test_agent import AgentFixture, answer, call_body


class NumberTokenTests(SimpleTestCase):
    def test_placeholders_align_with_masking_including_number_phrases(self):
        class Plain:
            share, configured, hidden, revealed, handles, withheld = (), False, frozenset(), frozenset(), {}, {}
            handle = Mask.handle
            text = Mask.text
        for text in ("Use the V75 one as the base, but half a millimetre wider",
                     "make it one and a half mm narrower, OD 34.5mm and pack (10)",
                     "a mm wider please and twenty mm long", "take a quarter of a mm off the width",
                     "it's 40 mm nominal, pack of 10.", "Sorry, I meant 34.5 for the outside"):
            with self.subTest(text):
                mask = Plain()
                mask.handles = {}
                _words, numbers = masked_words(text, mask)
                mapped = interpretation.placeholders(text, numbers)
                self.assertIsNotNone(mapped)
                for key, token in mapped.items():
                    self.assertEqual(numbers[key], token["value"])
                    start, end = token["span"]
                    self.assertEqual(text[start:end], token["raw"])

    def test_word_fractions_resolve_to_exact_amounts(self):
        self.assertEqual(interpretation._amount("half a"), interpretation.Decimal("0.5"))
        self.assertEqual(interpretation._amount("one and a half"), interpretation.Decimal("1.5"))
        self.assertEqual(interpretation._amount("a quarter of a"), interpretation.Decimal("0.25"))


class DescribedSelectionTests(SimpleTestCase):
    NUTS = [{"material_id": "N-A2", "facts": {"finish": "Plain", "material": "Stainless A2", "strength": "A2-70"}},
            {"material_id": "N-10-BO", "facts": {"finish": "Black oxide", "material": "Steel", "strength": "10"}},
            {"material_id": "N-10-PL", "facts": {"finish": "Plain", "material": "Steel", "strength": "10"}},
            {"material_id": "N-8-BO", "facts": {"finish": "Black oxide", "material": "Steel", "strength": "8"}}]
    BEARINGS = [{"material_id": f"B-{n}-{t[0]}", "facts": {"bore_mm": str(n), "seal_type": t}}
                for n in (15, 17, 20) for t in ("Open", "Rubber sealed", "Metal shielded")]

    def ids(self, text, rows):
        return [r["material_id"] for r in interpretation.described(text, rows)]

    def test_values_select_and_other_values_of_the_same_field_rule_rows_out(self):
        self.assertEqual(self.ids("the stainless one", self.NUTS), ["N-A2"])
        self.assertEqual(self.ids("plain steel class 10", self.NUTS), ["N-10-PL"])
        self.assertEqual(self.ids("the open 17 mm one", self.BEARINGS), ["B-17-O"])
        self.assertEqual(self.ids("sealed 20 mm", self.BEARINGS), ["B-20-R"])

    def test_ambiguous_descriptions_return_every_candidate(self):
        self.assertEqual(len(self.ids("black oxide", self.NUTS)), 2)
        self.assertEqual(len(self.ids("the shielded one", self.BEARINGS)), 3)

    def test_comparative_selects_by_recorded_value(self):
        rows = [{"material_id": "A", "dimensions": {"outer_mm": "33", "width_mm": "4.5"}, "grade": "V75"},
                {"material_id": "B", "dimensions": {"outer_mm": "32", "width_mm": "4"}, "grade": "N70"}]
        self.assertEqual(self.ids("the one with the smaller outside diameter", rows), ["B"])
        self.assertEqual(self.ids("the wider one", rows), ["A"])


class OperationValidationTests(AgentFixture):
    def test_values_must_come_from_the_employee_words(self):
        fields = interpretation.fields_for(self.ws.pk, "rod")
        text = "base it on the first but half a mm wider and grade PU93"
        tokens = {"<N1>": interpretation.number_tokens(text)[0]}
        ops, problems = interpretation.validate(text, fields, [
            {"field": "width", "change": "increase", "value": "<N1>"},
            {"field": "grade", "change": "set", "value": "PU93"},
            {"field": "outer diameter", "change": "set", "value": "<N2>"},     # never issued
            {"field": "classification", "change": "set", "value": "Wiper seal"},  # not in the message
            {"field": "cost", "change": "set", "value": "<N1>"}], tokens)      # restricted
        self.assertEqual([(o["field"], o.get("delta") or o.get("value")) for o in ops],
                         [("width_mm", "0.5"), ("grade", "PU93")])
        self.assertEqual(len(problems), 3)
        # Regrounding rejects a stored operation whose recorded text no longer matches.
        self.assertEqual(interpretation.grounded(text, fields, ops), ops)
        tampered = [{**ops[0], "delta": "5"}, {**ops[1], "value": "N70"}]
        self.assertEqual(interpretation.grounded(text, fields, tampered), [])


class StructuredProductStepTests(AgentFixture):
    def search_then(self, conversation, search_text):
        self.talk(conversation, search_text, lambda b, o: answer("Here they are."))

    def test_relative_change_in_words_is_calculated_by_datadesk_from_the_chosen_reference(self):
        conversation = self.start()
        self.search_then(conversation, "u-cup rod seals around 40 mm")
        seen = {}

        def script(body, outputs):
            context = self.context(body)
            seen.setdefault("message", context["message"])
            if not outputs:      # (DataDesk may already have read the whole message itself and pre-run the step)
                rows = context["memory"]["results_in_order"]
                v75 = next(r["ref"] for r in rows if r.get("grade") == "V75")
                return call_body(("product_step", {"action": "start_or_update_product", "reference": v75,
                                                   "reference_described": None, "new_code": None,
                                                   "changes": [{"field": "width", "change": "increase",
                                                                "value": "<N1>"}]}))
            return answer("Planned.")
        reply = self.talk(conversation, "Use the V75 one as the base for a new seal, but half a millimetre wider", script,
                          DATADESK_AI_EVERY_TURN=True)
        self.assertIn("<N1>", seen["message"])
        self.assertIn("6.5", reply.text)          # 6 + 0.5, DataDesk's own calculation
        self.assertIn("QA-RS-4000", reply.text)
        for body in self.bodies:
            self.assertNotIn(b"half a millimetre", body)
        # Giving the code prepares the suggestion; applying it re-checks the interpreted evidence.
        self.talk(conversation, "call it RS-940001", lambda b, o: (
            call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                        "reference_described": None, "changes": [], "new_code": None}))
            if not o else answer("Prepared.")))
        pending = self.pending(conversation)
        self.assertEqual(pending[("field", "width_mm")].value, "6.5")
        self.assertEqual(pending[("field", "width_mm")].source.get("relative"), "6 + 0.5 mm")
        item = self.apply(conversation)
        self.assertEqual(item.material_id, "RS-940001")

    def test_a_value_the_employee_did_not_type_is_reported_and_never_used(self):
        conversation = self.start()
        self.talk(conversation, "Start a new rod seal from QA-RS-1800", lambda b, o: (
            call_body(("product_step", {"action": "start_or_update_product", "reference": "P1",
                                        "reference_described": None, "changes": [], "new_code": None}))
            if not o else answer("Planned.")))

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "new_code": None,
                                                   "changes": [{"field": "width", "change": "set", "value": "9"},
                                                               {"field": "grade", "change": "set", "value": "V75"}]}))
            self.assertTrue(outputs[0].get("not_used"))
            return answer("I couldn't use those.")
        self.talk(conversation, "make it a bit different please", script)
        from .ai.engine import load_state
        self.assertFalse(conversation.proposals.exists())
        self.assertFalse((load_state(conversation).planned or {}).get("values"))

    def test_question_cannot_start_a_plan_even_with_structured_values(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "new_code": None,
                                                   "changes": [{"field": "nominal", "change": "set", "value": "<N1>"}]}))
            return answer("Someone else approves it.")
        reply = self.talk(conversation, "Who signs off a new 30 mm rod seal before it goes to customers?", script)
        from .ai.engine import load_state
        self.assertIsNone(load_state(conversation).planned)
        self.assertNotIn("product_step", reply.data.get("tools", []))


class ConfiguredOperationTests(AgentFixture):
    @classmethod
    def setUpTestData(cls):
        # A bearings business on its own (as in the demonstrations): no seal families.
        from django.contrib.auth import get_user_model
        from . import policy, transmission
        from .models import Membership, Workspace
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Bearings Ltd (S22 tests)")
        cls.owner = User.objects.create_user("s22_owner")
        cls.employee = User.objects.create_user("s22_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import"])
        transmission.seed(cls.ws.pk, cls.employee, cls.owner, 20)
        policy.set_ai_share(cls.ws.pk, ["dimensions", "grade", "classification", "configured"])
        from django.conf import settings
        from . import sources
        path = settings.BASE_DIR / "fixtures" / "transmission-supplier.csv"
        document = sources.stage(cls.owner, cls.ws.pk, path.name, path.read_bytes())
        sources.confirm(cls.owner, cls.ws.pk, document.pk)

    def test_choice_and_word_fraction_on_a_configured_family(self):
        conversation = self.start()
        self.talk(conversation, "Show bearings with a 25 mm bore", lambda b, o: answer("Here they are."))

        def script(body, outputs):
            if not outputs:
                rows = self.context(body)["memory"]["results_in_order"]
                shielded = next(r["ref"] for r in rows if r.get("closure") == "Metal shielded")
                return call_body(("product_step", {
                    "action": "start_or_update_product", "reference": shielded, "reference_described": None,
                    "new_code": None, "changes": [{"field": "overall width", "change": "increase", "value": "<N1>"},
                                                  {"field": "clearance class", "change": "set", "value": "C3"}]}))
            return answer("Planned.")
        reply = self.talk(conversation, "start a new one from the metal shielded one but half a mm wider and C3 "
                                        "clearance", script)
        from .ai.engine import _plan_preview, load_state
        from .ai.tools import ToolContext
        state = load_state(conversation)
        self.assertEqual(state.reference["material_id"], "BRG-25-M")
        employee = conversation.messages.filter(author="employee").order_by("-pk").first()
        from . import services
        role = services._require(self.employee, self.ws.pk, services.EDITORS)
        facts, _w, _p = _plan_preview(ToolContext(self.employee, self.ws.pk, role), conversation, employee,
                                      state, "bearing")
        self.assertEqual((facts["width_mm"], facts["clearance"]), ("15.5", "C3"))
        self.assertIn("15.5", reply.text)

    def test_described_comparison_resolves_locally_without_a_prior_search(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("compare_products", {"refs": [], "described": ["the open 17 mm bearing",
                                                                                "the rubber sealed 17 mm bearing"]}))
            return answer("They differ only in closure.")
        reply = self.talk(conversation, "Compare the open and rubber sealed 17 mm bearings", script)
        self.assertEqual({r["material_id"] for r in reply.data["compared"]}, {"BRG-17-O", "BRG-17-R"})

    def test_ambiguous_description_is_returned_to_the_model_to_ask(self):
        conversation = self.start()
        self.talk(conversation, "Find bearings with a 20 mm bore", lambda b, o: answer("Here they are."))

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": "the rubber sealed one", "new_code": None,
                                                   "changes": []}))
            self.assertIn("Ask the employee which one", outputs[0]["error"])
            return answer("Two fit: which one?")
        self.talk(conversation, "plan a new one from the rubber sealed one", script)
        from .ai.engine import load_state
        self.assertFalse(load_state(conversation).reference)

    def test_far_sizes_are_not_offered_as_closest(self):
        conversation = self.start()
        reply = self.talk(conversation, "Show bearings with a 90 mm bore", lambda b, o: answer("None."))
        self.assertEqual(reply.data.get("results"), [])

    def test_supplier_browse_by_comparative_while_planning(self):
        conversation = self.start()
        self.talk(conversation, "Plan a new housing from HSG-52-F4", lambda b, o: (
            call_body(("product_step", {"action": "start_or_update_product", "reference": "P1",
                                        "reference_described": None, "changes": [], "new_code": None}))
            if not o else answer("Planned.")))

        def script(body, outputs):
            if not outputs:
                return call_body(("find_supplier_rows", {"near_mm": None, "family": "housing"}))
            return answer("One row.")
        reply = self.talk(conversation, "Does the supplier list have anything with a bigger seat?", script)
        self.assertEqual([r["values"]["seat_mm"] for r in reply.data["sources"]], ["62"])
        for body in self.bodies:
            self.assertNotIn(b"FIC-H62", body)


class ComparisonMissFixTests(AgentFixture):
    """Fixes for the candidate's misses on the frozen comparison cases (C22-03, C22-06, C22-10, C22-13)."""

    def test_reference_named_by_a_recorded_value_is_used_when_the_model_passes_none(self):
        conversation = self.start()
        self.talk(conversation, "rod seals around 40 mm", lambda b, o: answer("Here they are."))

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "changes": [], "new_code": None}))
            return answer("Planned.")
        self.talk(conversation, "go with the V75 one for a new seal", script)
        from .ai.engine import load_state
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-4000")

    def test_described_comparison_is_not_pre_empted_by_a_search(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("compare_products", {"refs": [], "described": ["V75 40 mm", "N70 40 mm"]}))
            return answer("They differ in grade.")
        reply = self.talk(conversation, "compare the V75 and N70 40 mm U-cups", script)
        self.assertEqual(reply.data["tools"], ["compare_products"])
        self.assertEqual({r["material_id"] for r in reply.data["compared"]}, {"QA-RS-4000", "QA-RS-4001"})

    def test_what_a_new_record_needs_is_fetched_before_anything_is_planned(self):
        conversation = self.start()
        seen = {}

        def script(body, outputs):
            seen["tools"] = [i.get("name") for i in body["input"] if i.get("type") == "function_call"]
            return answer("A rod seal needs its sizes, grade and drawing.")
        self.talk(conversation, "We're adding a 30 mm U-cup. What do you still need from me?", script)
        self.assertIn("company_knowledge", seen["tools"])


class DescribedPairTests(SimpleTestCase):
    BEARINGS = DescribedSelectionTests.BEARINGS

    def test_each_side_or_a_shared_field_names_the_pair(self):
        ids = lambda text, rows: [r["material_id"] for r in interpretation.described_pair(text, rows)]  # noqa: E731
        self.assertEqual(ids("Compare the stainless one with the plain steel class 10 one", DescribedSelectionTests.NUTS),
                         ["N-A2", "N-10-PL"])
        self.assertEqual(ids("Compare the open and rubber sealed 17 mm bearings", self.BEARINGS), ["B-17-O", "B-17-R"])
        self.assertEqual(ids("difference between the shielded and the sealed 20 mm ones", self.BEARINGS),
                         ["B-20-M", "B-20-R"])
        self.assertEqual(ids("compare the first two", self.BEARINGS), [])


class OfflinePhraseTests(SimpleTestCase):
    def test_word_amounts_are_relative_changes_without_ai(self):
        from .ai import schema
        rod = schema.for_family("rod")
        for text, delta in (("but half a mm wider", "0.5"), ("make it a millimetre narrower", "-1"),
                            ("one and a half mm wider please", "1.5")):
            with self.subTest(text):
                changes = schema.understand(text, rod).relative
                self.assertEqual([(c["field"], c["delta"]) for c in changes], [("width_mm", delta)])


class InterpretedEvidenceTests(AgentFixture):
    def test_interpreted_change_survives_apply_and_tampering_is_rejected(self):
        """Wording DataDesk's patterns can't read; the model's operation is validated, stored and re-checked."""
        conversation = self.start()
        self.talk(conversation, "Start a new rod seal from QA-RS-4000", lambda b, o: (
            call_body(("product_step", {"action": "start_or_update_product", "reference": "P1",
                                        "reference_described": None, "changes": [], "new_code": None}))
            if not o else answer("Planned.")))

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "new_code": "P2",
                                                   "changes": [{"field": "width", "change": "increase",
                                                                "value": "<N1>"},
                                                               {"field": "outer diameter", "change": "set",
                                                                "value": "<N2>"}]}))
            return answer("Prepared.")
        self.talk(conversation, "ok go a touch beefier, 0.5 more across, housing side 51, code RS-940002", script)
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].value, "RS-940002")
        self.assertEqual(pending[("field", "width_mm")].value, "6.5")
        self.assertEqual(pending[("field", "outer_mm")].value, "51")
        self.assertTrue(pending[("field", "outer_mm")].source.get("interpreted"))
        # Tampering with the stored interpretation makes the evidence fail on apply; nothing is created.
        from .models import Message
        employee = conversation.messages.filter(author="employee").order_by("-pk").first()
        data = dict(employee.data)
        data["interpreted"] = {**data["interpreted"], "ops": [
            {**op, "value": "60"} if op["field"] == "outer_mm" else op for op in data["interpreted"]["ops"]]}
        Message.objects.filter(pk=employee.pk).update(data=data)
        with self.assertRaises(Exception):
            self.apply(conversation)
        conversation.refresh_from_db()
        self.assertIsNone(conversation.item_id)
        # Restored, it applies; the values are saved unverified.
        Message.objects.filter(pk=employee.pk).update(data=employee.data)
        item = self.apply(conversation)
        from .models import Revision
        facts = Revision.objects.get(item=item, number=item.number).facts
        self.assertEqual((facts["width_mm"], facts["outer_mm"]), ("6.5", "51"))


class DisclosureBoundaryTests(AgentFixture):
    def test_new_memory_sections_respect_the_share_policy(self):
        """Dimensions only: field guides, earlier lists and descriptions never carry grades or classifications."""
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions"])
        conversation = self.start()
        self.talk(conversation, "rod seals around 40 mm", lambda b, o: answer("Here they are."))
        self.talk(conversation, "and gaskets around 19 mm", lambda b, o: answer("Here they are."))
        self.talk(conversation, "Start a new rod seal from QA-RS-4000", lambda b, o: (
            call_body(("product_step", {"action": "start_or_update_product", "reference": "P1",
                                        "reference_described": None, "changes": [], "new_code": None}))
            if not o else answer("Planned.")))
        self.talk(conversation, "what's still needed?", lambda b, o: answer("The code and sizes."), DATADESK_AI_EVERY_TURN=True)
        body = self.bodies[-1].decode()
        context = json.loads(json.loads(body)["input"][0]["content"])
        guide = context["memory"]["product_in_progress"].get("fields", [])
        self.assertTrue(guide)
        self.assertFalse({"grade", "classification", "material grade"} & {g["field"] for g in guide})
        for secret in ("V75", "N70", "U-cup rod seal", "Wiper seal", "CNAF-1", "EPDM70", "DRW-", "fixture-secret-canary"):
            self.assertNotIn(secret, body)


class PostEvaluationFixTests(AgentFixture):
    """Causes found in the untouched final-only run (fixed afterwards; the first-pass score is unchanged)."""

    def test_two_equally_described_products_are_never_chosen_silently(self):
        conversation = self.start()
        self.talk(conversation, "u-cup rod seals around 18 mm", lambda b, o: answer("Here they are."))
        rows = [r for r in conversation.messages.filter(author="assistant").last().data["results"]]
        n70 = [r["material_id"] for r in rows if r.get("grade") == "N70"]
        self.assertGreaterEqual(len(n70), 2)

        def script(body, outputs):
            if not outputs:
                ref = next(r["ref"] for r in self.context(body)["memory"]["results_in_order"] if r.get("grade") == "N70")
                return call_body(("product_step", {"action": "start_or_update_product", "reference": ref,
                                                   "reference_described": None, "changes": [], "new_code": None}))
            self.assertIn("Ask which one", outputs[0]["error"])
            return answer("Two of them are N70 - which one?")
        self.talk(conversation, "use the N70 one for a new seal", script)
        from .ai.engine import load_state
        self.assertFalse((load_state(conversation).reference or {}).get("material_id"))

    def test_typed_reference_is_used_when_the_model_omits_it(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "new_code": None,
                                                   "changes": [{"field": "family", "change": "set", "value": "rod"}]}))
            return answer("Planned.")
        self.talk(conversation, "Begin a plan for a rod seal off QA-RS-2000", script)
        from .ai.engine import load_state
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-2000")

    def test_claimed_value_changes_without_a_product_step_are_not_shown(self):
        conversation = self.start()
        reply = self.talk(conversation, "rod seals around 20 mm, keep the width the same", lambda b, o: answer(
            "I’ve kept the width the same and changed the outside diameter."))
        self.assertNotEqual(reply.data.get("worded_by"), "ai")

    def test_product_work_mentioning_trade_terms_goes_to_the_model(self):
        conversation = self.start()
        calls = []

        def script(body, outputs):
            calls.append(1)
            return answer("Here they are.")
        self.talk(conversation, "find rod seals around 40 mm and compare the V75 and N70 ones, which is wider?", script)
        self.assertTrue(calls)


class WordIntegerTests(SimpleTestCase):
    def test_whole_numbers_in_words_before_an_integer_field(self):
        from .ai import schema
        spec = schema.build({"key": "housing", "label": "Bearing housing", "version": 1, "fields": [
            {"key": "fixings", "label": "Fixing holes", "type": "integer", "required": True, "access": "public",
             "synonyms": ["fixing holes", "mounting holes"]}]})
        self.assertEqual(schema.understand("flange mount instead, four fixing holes", spec).claims["fixings"]["value"], "4")
        self.assertNotIn("fixings", schema.understand("the one with fixing holes", spec).claims)


class ValueFirstRangeTests(SimpleTestCase):
    def test_value_before_the_comparison_word(self):
        from .ai import schema
        from .finder import _comparisons
        bolt = schema.build({"key": "bolt", "label": "Bolt", "version": 1, "fields": [
            {"key": "length_mm", "label": "Length (mm)", "type": "decimal", "unit": "mm", "required": True,
             "access": "public", "synonyms": ["length", "long"]}]})
        self.assertEqual(_comparisons("just the 8.8 ones, 40 mm or longer", [bolt])[0], {"length_mm": (">=", "40")})
        self.assertEqual(_comparisons("length 30 or less", [bolt])[0], {"length_mm": ("<=", "30")})
        self.assertEqual(_comparisons("M10 x 40 bolts", [bolt])[0], {})


class PluralRefinementTests(SimpleTestCase):
    def test_plural_description_narrows_instead_of_picking(self):
        from .ai.engine import State
        from .ai.intent import understand
        rows = [{"material_id": "A", "classification": "U-cup rod seal", "grade": "V75", "family": "rod"},
                {"material_id": "B", "classification": "Compact rod seal", "grade": "PU93", "family": "rod"}]
        state = State(results=rows, criteria={"family": "rod", "near": "22"})
        self.assertEqual(understand("Just the U-cup ones please", state).reason, "narrow the previous results")
        self.assertNotEqual(understand("use the U-cup one", state).reason, "narrow the previous results")
