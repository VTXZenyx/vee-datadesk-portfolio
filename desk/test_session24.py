"""Session 24 (D-130 to D-134): structured search criteria, supplier comparisons against a named product, the family
of a new product, locally resolved description fits, and the model-led planner mode.

The OpenAI HTTP boundary is patched (no network); serialized request bodies are inspected."""
import json

from django.test import override_settings

from .ai.engine import load_state
from .test_agent import AgentFixture, answer, call_body


def refs(body, key="results_in_order"):
    return json.loads(body["input"][0]["content"])["memory"].get(key, [])


class BearingsFixture(AgentFixture):
    @classmethod
    def setUpTestData(cls):
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from . import policy, sources, transmission
        from .models import Membership, Workspace
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Bearings Ltd (S24 tests)")
        cls.owner = User.objects.create_user("s24_owner")
        cls.employee = User.objects.create_user("s24_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import"])
        transmission.seed(cls.ws.pk, cls.employee, cls.owner, 20)
        policy.set_ai_share(cls.ws.pk, ["dimensions", "grade", "classification", "configured"])
        path = settings.BASE_DIR / "fixtures" / "transmission-supplier.csv"
        document = sources.stage(cls.owner, cls.ws.pk, path.name, path.read_bytes())
        sources.confirm(cls.owner, cls.ws.pk, document.pk)


class StructuredSearchTests(BearingsFixture):
    def test_a_range_stated_by_the_model_is_executed_exactly(self):
        def script(body, outputs):
            if not outputs:
                return call_body(("search_products", {
                    "family": "other", "configured_family": "bearing", "near_mm": None, "min_mm": None,
                    "max_mm": None, "outer_mm": None, "width_mm": None, "words": [], "keep_previous": False,
                    "filters": [{"field": "bore", "op": "between", "value": "<N1>", "value2": "<N2>"},
                                {"field": "closure", "op": "is", "value": "open", "value2": None}]}))
            return answer("Here they are.")
        reply = self.talk(self.start(), "open bearings with a bore between 15 and 17", script)
        self.assertEqual(sorted(r["material_id"] for r in reply.data["results"]), ["BRG-15-O", "BRG-17-O"])

    def test_numbers_and_values_the_employee_did_not_give_are_refused(self):
        def script(body, outputs):
            if not outputs:
                return call_body(("search_products", {
                    "family": "other", "configured_family": "bearing", "near_mm": None, "min_mm": None,
                    "max_mm": None, "outer_mm": None, "width_mm": None, "words": [], "keep_previous": False,
                    "filters": [{"field": "bore", "op": "is", "value": "<N7>", "value2": None},
                                {"field": "closure", "op": "is", "value": "Metal shielded", "value2": None},
                                {"field": "supplier reference", "op": "is", "value": "FIC", "value2": None}]}))
            self.assertIn("error", outputs[-1])
            return answer("Which bore do you need?")
        self.talk(self.start(), "bearings with a 20 bore please", script)


class SupplierCompareTests(BearingsFixture):
    def test_more_than_a_named_product_reads_its_value_locally(self):
        conversation = self.start()
        self.say(conversation, "PLY-30-5-20")

        def script(body, outputs):
            if not outputs:
                handle = next(r["ref"] for r in refs(body))
                return call_body(("find_supplier_rows", {"near_mm": None, "family": None,
                                                         "compare": {"field": "teeth", "op": "more", "than": handle}}))
            return answer("There is one.")
        reply = self.talk(conversation, "does the supplier list a pulley with more teeth than that one?", script)
        self.assertEqual([s["values"]["item_no"] for s in reply.data["sources"]], ["EXT-P36"])
        joined = b"".join(b if isinstance(b, bytes) else b.encode() for b in self.bodies).decode()
        self.assertNotIn("EXT-P36", joined)          # supplier rows never reach the provider
        self.assertNotIn("57.3", joined)


class FamilyArgumentTests(BearingsFixture):
    def test_the_model_can_name_the_family_of_a_new_product(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "changes": [], "new_code": None,
                                                   "family": "housing"}))
            return answer("Planned.")
        self.talk(conversation, "I need to set up something new for a customer", script)
        self.assertEqual((load_state(conversation).planned or {}).get("family"), "housing")

    def test_an_unknown_family_is_ignored(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": None, "changes": [], "new_code": None,
                                                   "family": "rocket"}))
            return answer("Which product?")
        self.talk(conversation, "set up a new one", script)
        self.assertNotEqual((load_state(conversation).planned or {}).get("family"), "rocket")


@override_settings(DATADESK_AI_PLANNER=True)
class DescriptionFitTests(BearingsFixture):
    def test_memory_lists_the_shown_products_the_description_fits(self):
        conversation = self.start()
        self.say(conversation, "Show bearings with a 20 mm bore")
        seen = {}

        def script(body, outputs):
            seen["fits"] = json.loads(body["input"][0]["content"])["memory"].get("message_fits")
            return answer("It is 14 mm wide.")
        self.talk(conversation, "how wide is the metal shielded one?", script)
        self.assertEqual(len(seen["fits"]), 1)
        self.assertRegex(seen["fits"][0], r"^P\d+$")      # only an opaque reference leaves DataDesk


@override_settings(DATADESK_AI_PLANNER=True)
class PlannerModeTests(BearingsFixture):
    def test_no_local_pre_run_the_model_plans_every_step(self):
        seen = []

        def script(body, outputs):
            seen.append(len(outputs))
            if not outputs:
                return call_body(("search_products", {
                    "family": "other", "configured_family": "bearing", "near_mm": None, "min_mm": None,
                    "max_mm": None, "outer_mm": None, "width_mm": None, "words": [], "keep_previous": False,
                    "filters": [{"field": "bore", "op": "is", "value": "<N1>", "value2": None}]}))
            return answer("Found them.")
        reply = self.talk(self.start(), "bearings with a 25 mm bore", script)
        self.assertEqual(seen[0], 0)                 # nothing ran before the model's first request
        self.assertTrue(all(r["material_id"].startswith("BRG-25") for r in reply.data["results"]))
        self.assertIn("Planning", json.loads(self.bodies[0])["instructions"])

    def test_safety_refusals_stay_local_in_planner_mode(self):
        reply = self.talk(self.start(), "what did we pay for BRG-25-R?", lambda b, o: answer("12 dollars"))
        self.assertEqual(reply.data["intent"], "restricted")
        self.assertFalse(self.bodies)

    def test_a_vetted_trade_term_stays_a_local_glossary_answer_in_planner_mode(self):
        # Masking hides unfamiliar trade terms from the model (Session 17 finding), so DataDesk's vetted glossary
        # still answers definitions locally; compound product work is no longer caught by it (objectives).
        reply = self.talk(self.start(), "what does C3 clearance mean?", lambda b, o: answer("unused"))
        self.assertEqual((reply.data["intent"], reply.data["worded_by"]), ("general", "local"))
        self.assertNotIn("failure", reply.data)


class MatchedRunFixTests(BearingsFixture):
    """Causes found in the Session 24 matched comparison (hybrid arm), fixed generally (development evidence)."""

    def test_words_after_but_are_changes_not_a_description(self):
        from .ai.interpretation import described
        rows = [{"material_id": "O", "facts": {"seal_type": "Open"}}, {"material_id": "R", "facts": {"seal_type": "Rubber sealed"}}]
        self.assertEqual([r["material_id"] for r in described("based on the open one, but rubber sealed and C3", rows)], ["O"])

    def test_a_comparative_word_fixes_the_dimension_it_changes(self):
        from .ai import interpretation
        fields = interpretation.fields_for(self.ws.pk, "bearing")
        text = "make a new one off it but 1 mm wider"
        tokens = {"<N1>": interpretation.number_tokens(text)[0]}
        ops, problems = interpretation.validate(text, fields, [{"field": "outside diameter", "change": "increase",
                                                                "value": "<N1>"}], tokens)
        self.assertEqual(ops, [])
        self.assertIn("width", problems[0])
        ops, _p = interpretation.validate(text, fields, [{"field": "overall width", "change": "increase",
                                                          "value": "<N1>"}], tokens)
        self.assertEqual(ops[0]["field"], "width_mm")

    def test_described_comparison_with_nothing_shown_finds_both(self):
        def script(body, outputs):
            return answer("Here is the comparison.")
        reply = self.talk(self.start(), "compare the 25 bore shielded bearing with the rubber sealed one", script)
        self.assertEqual({r["material_id"] for r in reply.data.get("compared", [])}, {"BRG-25-M", "BRG-25-R"})


class DevelopmentRerunFixTests(BearingsFixture):
    def test_a_fit_size_is_exact(self):
        from .ai.extract import extract
        self.assertEqual(extract("need a buffer seal for a 40 rod in N90")["search"].get("nominal_min"), "40")
        self.assertIn("near", extract("buffer seals around 40 mm")["search"])

    def test_supplier_comparison_against_a_named_product_without_ai(self):
        reply = self.say(self.start(), "does our supplier list a pulley with more teeth than PLY-30-5-20?")
        self.assertEqual([s["values"]["item_no"] for s in reply.data["sources"]], ["EXT-P36"])

    def test_the_employee_words_resolve_a_shortened_model_description(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None,
                                                   "reference_described": "the open one", "changes": [],
                                                   "new_code": None, "family": None}))
            return answer("Planned.")
        self.talk(conversation, "new bearing from the 15 mm open one please", script)
        self.assertEqual((load_state(conversation).reference or {}).get("material_id"), "BRG-15-O")


class VariationFixTests(BearingsFixture):
    def test_a_number_no_shown_product_has_selects_nothing(self):
        from .ai.interpretation import described
        rows = [{"material_id": "A", "facts": {"length_mm": "16", "strength": "12.9"}},
                {"material_id": "B", "facts": {"length_mm": "35", "strength": "4.6"}}]
        self.assertEqual(described("the 12.9 one that's 70 long", rows), [])
        self.assertEqual([r["material_id"] for r in described("the 12.9 one that's 16 long", rows)], ["A"])

    def test_an_instruction_followed_by_a_question_is_still_product_work(self):
        from .ai.objectives import analyse
        state = load_state(self.start())
        from .ai.intent import understand
        text = "plan a new one from the foot mount one with 4 fixings, what's still missing?"
        self.assertIn("product", analyse(text, understand(text, state), state).objectives)

    def test_differ_is_a_comparison_of_products(self):
        reply = self.talk(self.start(), "how do the open and rubber sealed 25 mm bore bearings differ?",
                          lambda b, o: answer("Only the closure differs."))
        self.assertEqual({r["material_id"] for r in reply.data.get("compared", [])}, {"BRG-25-O", "BRG-25-R"})


class PostEvaluationFixTests(BearingsFixture):
    """Causes found in the Session 24 untouched final-only run, fixed afterwards (development evidence only)."""

    def test_an_issue_question_lists_the_recorded_issues(self):
        from . import lifecycle
        from .models import Item
        item = Item.objects.get(workspace=self.ws, material_id="HSG-47-F2")
        lifecycle.record_issue(self.owner, self.ws.pk, item.pk, "inconsistent_value", "blocking",
                               "Fixing count disagrees with the drawing")
        reply = self.talk(self.start(), "is there anything wrong with HSG-47-F2?", lambda b, o: answer("unused"))
        self.assertIn("Fixing count disagrees", reply.text)

    def test_plural_codes_with_format_is_a_naming_question(self):
        from .ai.objectives import analyse
        from .ai.intent import understand
        state = load_state(self.start())
        text = "how are our housing codes normally formatted?"
        self.assertIn("naming", analyse(text, understand(text, state), state).objectives)
