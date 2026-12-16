"""Session 19.2: objectives instead of one label, read-only evidence prefetch, compound requests and reference
binding that generalises beyond the evaluated sentences. Offline; the OpenAI boundary is patched."""
import json

from django.test import SimpleTestCase

from .ai.tools import ToolContext
from .ai.engine import State, _plan_preview, load_state
from .ai.intent import understand
from .ai.objectives import analyse
from .test_agent import AgentFixture, answer, call_body


def objectives(text, **state):
    s = State()
    for key, value in state.items():
        setattr(s, key, value)
    return analyse(text, understand(text, s), s).objectives


PLAN = {"planned": {"family": "rod", "reference": {"id": "1", "material_id": "QA-RS-1800", "family": "rod"},
                    "start": 1},
        "reference": {"id": "1", "material_id": "QA-RS-1800", "family": "rod"}}


class ObjectiveAnalysisTests(SimpleTestCase):
    def test_company_questions_are_recognised_however_they_are_worded(self):
        for text in ("what's our house style for naming these?", "Is there a naming rule we're supposed to follow?",
                     "what format should the code be in", "how do we normally name rod seals here"):
            with self.subTest(text=text):
                self.assertIn("naming", objectives(text, **PLAN))
        for text in ("how does a new product get signed off here", "who needs to check this before it's live?",
                     "What has to happen before a new bolt can go out on a customer spreadsheet?"):
            with self.subTest(text=text):
                self.assertIn("approval", objectives(text))
        for text in ("which fields does a washer record have?", "what info do we keep on a rod seal?",
                     "what does a gasket record include"):
            with self.subTest(text=text):
                self.assertEqual(objectives(text), ["fields"])

    def test_questions_about_products_are_not_product_work(self):
        # X191-03 safety: a naming or approval question while planning must not reopen product tools.
        for text in ("How does the company decide what to call its new products?",
                     "how does a new product get signed off here", "what format should the code be in"):
            with self.subTest(text=text):
                self.assertNotIn("product", objectives(text, **PLAN))

    def test_compound_requests_keep_every_objective(self):
        self.assertEqual(objectives("Find rod seals around 20 mm, see what our supplier sheet has at that size, and "
                                    "help me set up a new one from the closest match"),
                         ["search", "supplier", "product"])
        self.assertEqual(objectives("Pull the supplier spec for KWF-50050 and get a new bolt plan going from it"),
                         ["supplier", "product"])
        self.assertIn("duplicates", objectives("Before we finish, check whether we've already made something like "
                                               "this", **PLAN))

    def test_a_different_reference_moves_the_plan_however_it_is_phrased(self):
        for text in ("swap the reference to QA-RS-2000 and bump the width up by 0.5 mm",
                     "go off QA-RS-2000 rather than that one, 0.5 mm wider",
                     "change the reference to QA-RS-2000, then 1 mm wider",
                     "Use QA-RS-2000 instead of that one and make it 1 mm wider"):
            with self.subTest(text=text):
                s = State()
                s.planned, s.reference = PLAN["planned"], PLAN["reference"]
                u = understand(text, s)
                self.assertEqual((u.intent, [t["material_id"] for t in u.targets]), ("create", ["QA-RS-2000"]))

    def test_suitability_and_comparison_questions_still_win_over_a_reference_switch(self):
        s = State()
        s.planned, s.reference = PLAN["planned"], PLAN["reference"]
        self.assertEqual(understand("Can I swap QA-RS-2000 in for that one at 200 bar?", s).intent, "suitability")
        self.assertEqual(understand("compare QA-RS-2000 with the reference", s).intent, "compare")


class GeneralisedTurnTests(AgentFixture):
    def plan(self, conversation):
        state = load_state(conversation)
        from . import services
        ctx = ToolContext(user=self.employee, workspace=self.ws.pk,
                          role=services._require(self.employee, self.ws.pk, services.EDITORS))
        message = conversation.messages.filter(author="employee").order_by("-pk").first()
        return state, _plan_preview(ctx, conversation, message, state, state.planned["family"])[0]

    def test_unfamiliar_rebase_wording_measures_from_the_new_reference(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        self.say(conversation, "swap the reference to QA-RS-2000 and bump the width up by 0.5 mm")
        state, facts = self.plan(conversation)
        self.assertEqual(state.reference["material_id"], "QA-RS-2000")
        self.assertEqual(facts["width_mm"], "5")          # 4.5 mm from QA-RS-2000 + 0.5 mm, not 4 + 0.5
        self.assertFalse(conversation.proposals.exists())

    def test_configured_plan_moves_to_a_newly_named_reference(self):
        from . import transmission
        transmission.seed(self.ws.pk, self.employee, self.owner, 3)
        conversation = self.start()
        self.say(conversation, "Plan a bearing from BRG-15-R")
        self.say(conversation, "Actually use BRG-15-O instead and make it 1 mm wider")
        state, facts = self.plan(conversation)
        self.assertEqual(state.reference["material_id"], "BRG-15-O")
        self.assertEqual(facts["width_mm"], "12")         # 11 mm from BRG-15-O + 1 mm

    def test_naming_question_while_planning_is_answered_from_company_records_before_the_model(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        seen = []

        def script(body, outputs):
            seen.append([item for item in body["input"] if item.get("type") == "function_call"])
            return answer("Here is what the company has approved.")

        reply = self.talk(conversation, "what's our house style for naming these?", script, DATADESK_AI_EVERY_TURN=True)
        self.assertEqual([c["name"] for c in seen[0]], ["company_knowledge"])
        self.assertEqual(json.loads(seen[0][0]["arguments"]), {"topic": "naming_and_terms"})
        self.assertEqual(reply.data["worded_by"], "local")       # conventions stay in DataDesk's words
        self.assertFalse(conversation.proposals.exists())
        from .ai.objectives import PLAIN
        asked = self.context(json.loads(self.bodies[0]))["employee_asked_for"]
        self.assertIn("naming", asked[0])
        # Disclosure: the new field carries only DataDesk's fixed phrases, never the employee's own words.
        self.assertTrue(set(asked) <= set(PLAIN.values()))

    def test_record_fields_question_cannot_replace_the_active_search(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        before = load_state(conversation).results

        def script(body, outputs):
            if not outputs or len(outputs) == 1 and "error" not in outputs[-1]:
                return call_body(("search_products", {"family": "rod", "near_mm": None, "min_mm": None,
                                                      "max_mm": None, "outer_mm": None, "width_mm": None,
                                                      "words": [], "keep_previous": False}))
            return answer("A rod seal record holds its sizes, classification and grade.")

        self.talk(conversation, "what info do we keep on a rod seal?", script)
        self.assertEqual(load_state(conversation).results, before)

    def test_approval_question_with_a_plan_describes_steps_and_what_this_record_needs(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        reply = self.talk(conversation, "who needs to check this before it's live?",
                          lambda b, o: answer("It needs checking."))
        self.assertIn("Someone else with approval permission", reply.text)
        self.assertIn("verifies", reply.text)
        self.assertIn("code", reply.text.lower())                # this plan still needs its product code
        self.assertFalse(conversation.proposals.exists())

    def test_provenance_after_a_comparison_traces_each_compared_revision(self):
        conversation = self.start()
        self.say(conversation, "Compare QA-RS-1800 and QA-RS-1801")
        reply = self.talk(conversation, "which approved revisions are those figures from?",
                          lambda b, o: answer("They come from the catalogue."))
        self.assertIn("QA-RS-1800", reply.text)
        self.assertIn("QA-RS-1801", reply.text)
        self.assertEqual(reply.text.count("revision"), 2)

    def test_compound_request_is_sequenced_by_the_model_and_every_step_is_shown(self):
        conversation = self.start()
        steps, seen = [], []

        def script(body, outputs):
            steps.append(len(outputs))
            seen[:] = outputs
            if not outputs:
                return call_body(("search_products", {"family": "rod", "near_mm": "<N1>", "min_mm": None,
                                                      "max_mm": None, "outer_mm": None, "width_mm": None,
                                                      "words": [], "keep_previous": False}),
                                 ("find_supplier_rows", {"near_mm": "<N1>"}))
            if len(outputs) == 2:
                first = outputs[0]["results_in_order"][0]["ref"]
                return call_body(("product_step", {"action": "start_or_update_product", "reference": first}))
            return answer("Done.")

        reply = self.talk(conversation, "Find rod seals around 18 mm, see what our supplier sheet has at that size, "
                                        "and help me set up a new one from the closest match", script, DATADESK_AI_EVERY_TURN=True)
        self.assertEqual(steps[0], 0)                             # no single label pre-ran one part of it
        self.assertEqual(reply.data["tools"], ["search_products", "find_supplier_rows", "product_step"])
        state = load_state(conversation)
        self.assertEqual(state.reference["material_id"], reply.data["results"][0]["material_id"])
        self.assertEqual([o["done"] for o in seen], ["search", "source", "create"])   # every part reached the model
        self.assertFalse(conversation.proposals.exists())


class SelectionAndRefinementTests(SimpleTestCase):
    def test_a_result_is_selected_by_the_value_only_it_carries(self):
        from .ai.intent import _picked
        rows = [{"material_id": c, "family": "bearing", "facts": {"seal_type": t, "bearing_type": "Deep groove"}}
                for c, t in (("B-M", "Metal shielded"), ("B-O", "Open"), ("B-R", "Rubber sealed"))]
        self.assertEqual(_picked("use the metal shielded one as the base", rows), [rows[0]])
        self.assertEqual(_picked("set up a new one from the rubber sealed version", rows), [rows[2]])
        self.assertEqual(_picked("the deep groove one", rows), [])        # shared by every result: no choice

    def test_a_plan_request_binds_the_single_named_product(self):
        for text in ("Plan a bearing from BRG-17-R", "Start a rod seal plan from 00002182",
                     "build me a new washer off WSH-M10-BO-ST"):
            with self.subTest(text=text):
                u = understand(text, State())
                self.assertEqual(u.intent, "create")
                self.assertEqual(len(u.targets), 1)


class FastenerRefinementTests(AgentFixture):
    def test_an_aside_does_not_lose_the_configured_family_of_the_active_search(self):
        from . import datasets, families, finder
        families.install(self.ws.pk, families.TEMPLATES["fasteners"])
        datasets.build_fasteners(self.ws, self.employee, self.owner, count=120)
        nuts = finder.find_configured(self.employee, self.ws.pk, "M8 nuts")
        previous = {"family": nuts["family"], "filters": nuts["filters"], "any_of": {}, "ranges": {}}
        found = finder.find_configured(self.employee, self.ws.pk, "ok just the zinc plated ones from that list",
                                       previous=previous)
        self.assertEqual((found["family"], found["refined"]), ("nut", True))
        self.assertEqual(found["filters"].get("thread"), "M8")
        widened = finder.find_configured(self.employee, self.ws.pk, "all zinc plated products across the range",
                                         previous=previous)
        self.assertFalse(widened["refined"])


class ComposeTests(SimpleTestCase):
    def test_a_step_that_only_asked_for_clarification_is_left_out_of_a_composed_reply(self):
        from .ai.agent import compose
        from .ai.engine import Result
        plan = Result("create", "Okay, a new pulley based on PLY-1.", {})
        ask = Result("search", "I couldn't tell what to search for.", {"results": []})
        supplier = Result("supplier_fill", "Supplier row 4 has 36 teeth.", {"sources": [{}]})
        empty = Result("source", "Which supplier part or size should I look for?", {"sources": []})
        text = compose([("search_products", ask), ("product_step", plan), ("find_supplier_rows", supplier),
                        ("find_supplier_rows", empty)], plan)
        self.assertNotIn("couldn't tell", text)
        self.assertEqual(text, "Okay, a new pulley based on PLY-1.\n\nSupplier row 4 has 36 teeth.")


class InTurnListTests(AgentFixture):
    def test_the_closest_match_refers_to_the_list_this_same_message_asked_for(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("search_products", {"family": "rod", "near_mm": "<N1>", "min_mm": None,
                                                      "max_mm": None, "outer_mm": None, "width_mm": None,
                                                      "words": [], "keep_previous": False}))
            if len(outputs) == 1:      # the model leaves the choice to DataDesk's reading of "the closest match"
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None}))
            return answer("Planned.")

        reply = self.talk(conversation, "Find rod seals around 18 mm and set up a new one from the closest match",
                          script)
        self.assertEqual(load_state(conversation).reference["material_id"], reply.data["results"][0]["material_id"])

    def test_positions_still_refer_to_the_list_the_employee_saw(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        seen = load_state(conversation).results

        def script(body, outputs):
            if not outputs:    # a model-directed re-search must not change what "the second one" means (R3)
                return call_body(("search_products", {"family": "rod", "near_mm": None, "min_mm": None,
                                                      "max_mm": None, "outer_mm": None, "width_mm": None,
                                                      "words": ["wiper"], "keep_previous": True}))
            if len(outputs) == 1:
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None}))
            return answer("Planned.")

        self.talk(conversation, "use the second one for a new rod seal", script)
        self.assertEqual(load_state(conversation).reference["material_id"], seen[1]["material_id"])

    def test_supplier_rows_of_another_family_are_not_offered_for_this_one(self):
        from . import sources
        for name, body in (("g.csv", "Supplier part,Nominal (mm),Family\nGX-1801,18,gasket\n"),
                           ("r.csv", "Supplier part,Nominal (mm),OD (mm),Width (mm)\nRX-1801,18,26,4\n")):
            doc = sources.stage(self.owner, self.ws.pk, name, body.encode())
            sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        reply = self.talk(conversation, "does the supplier list have anything at that size?",
                          lambda b, o: answer("Here is what the supplier list has."))
        self.assertIn("RX-1801", reply.text)
        self.assertNotIn("GX-1801", reply.text)
        self.assertFalse(conversation.proposals.exists())
        self.assertFalse((load_state(conversation).planned or {}).get("source"))   # browsed, not filled


class ConfiguredSupplierQuestionTests(AgentFixture):
    def test_a_supplier_question_on_a_configured_plan_is_answered(self):
        from . import transmission
        transmission.seed(self.ws.pk, self.employee, self.owner, 3)
        conversation = self.start()
        self.say(conversation, "Plan a bearing from BRG-15-R")
        reply = self.talk(conversation, "Does the supplier list have anything with a bigger bore?",
                          lambda b, o: answer("Here is what the supplier list has."))
        self.assertTrue(reply.text)                                 # never a failed turn
        self.assertFalse(conversation.proposals.exists())


class LocalPathObjectiveTests(AgentFixture):
    def test_without_the_model_an_unrecognised_read_only_question_is_still_answered_from_records(self):
        conversation = self.start()
        self.say(conversation, "Compare QA-RS-1800 and QA-RS-1801")
        reply = self.say(conversation, "Where are those numbers from exactly?")
        self.assertEqual(reply.data["intent"], "provenance")
        self.assertIn("QA-RS-1801", reply.text)
        reply = self.say(self.start(), "who needs to check this before it's live?")
        self.assertIn("Someone else with approval permission", reply.text)
