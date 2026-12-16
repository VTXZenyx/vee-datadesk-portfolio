"""Session 20: replies cannot claim a plan or a reference that DataDesk's state does not hold (S19.2 F192-01,
F192-11), and the presentation seed is free of test artifacts. Offline; the OpenAI boundary is patched."""
import json
import re

from .ai.engine import load_state
from .test_agent import AgentFixture, answer, call_body

SEARCH = {"family": "rod", "near_mm": "<N1>", "min_mm": None, "max_mm": None, "outer_mm": None, "width_mm": None,
          "words": [], "keep_previous": False}


class StateClaimTests(AgentFixture):
    def test_a_reference_the_plan_does_not_hold_is_never_claimed(self):
        conversation = self.start()

        def script(body, outputs):
            if not outputs:
                return call_body(("search_products", SEARCH))
            if len(outputs) == 1:      # the model starts a plan but leaves the reference unset
                return call_body(("product_step", {"action": "start_or_update_product", "reference": None}))
            first = outputs[0]["results_in_order"][0]["ref"]
            return answer(f"The best starting point is {first}. I've set this up as a new rod seal plan.")

        reply = self.talk(conversation, "I need a new rod seal near 18 mm, start one off whatever fits", script,
                          DATADESK_AI_EVERY_TURN=True)
        self.assertIsNone(load_state(conversation).reference)
        self.assertEqual((reply.data["worded_by"], reply.data["check"]), ("local", "reference claim"))
        self.assertNotIn("best starting point", reply.text)

    def test_a_plan_is_never_claimed_when_nothing_was_prepared(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        reply = self.talk(conversation, "use the zinc one as the base for a new plan",
                          lambda b, o: answer("I've set the plan around that one as the base."))
        state = load_state(conversation)
        if not (state.planned or state.pending_create):
            self.assertNotEqual(reply.data.get("worded_by"), "ai")
            self.assertNotIn("I've set the plan", reply.text)

    def test_an_accurate_reference_claim_is_kept_in_the_model_words(self):
        conversation = self.start()
        reply = self.talk(conversation, "Start a new rod seal based on QA-RS-1800",
                          lambda b, o: answer("Planned: a new rod seal based on "
                                              + re.search(r"P\d+", json.dumps(o))[0] + ", approved revision 1."))
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1800")
        self.assertEqual(reply.data["worded_by"], "local")      # Session 27 (D-164): plan steps are told in DataDesk's exact words
        self.assertIn("based on QA-RS-1800", reply.text)

    def test_a_switch_the_model_did_not_perform_is_not_claimed(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        reply = self.talk(conversation, "hmm, what about the 20 mm one",
                          lambda b, o: answer("Got it, I've switched the plan to QA-RS-2000."))
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1800")
        self.assertNotIn("switched the plan to QA-RS-2000", reply.text)


class DemonstrationFixTests(AgentFixture):
    def test_a_prepared_change_is_described_in_datadesk_words(self):
        conversation = self.start()
        self.say(conversation, "Create a new rod seal based on QA-RS-1800, code S20-RS-01")
        reply = self.talk(conversation, "Drawing is DRW-22030 rev A",
                          lambda b, o: answer("Got it, the drawing values stay as they were."))
        self.assertEqual(reply.data["worded_by"], "local")
        self.assertNotIn("stay as they were", reply.text)
        self.assertEqual(self.pending(conversation)[("field", "drawing")].value, "DRW-22030")

    def test_the_supplier_row_matching_the_reference_size_is_the_one_meant(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "r.csv", (
            "Supplier part,Nominal (mm),OD (mm),Width (mm)\nRX-1826,18,26,4.5\nRX-1725,17.5,25.5,4\n").encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        self.say(conversation, "what does the supplier list have around 18 mm?")
        self.assertGreaterEqual(len(load_state(conversation).sources), 2)
        self.say(conversation, "Use the supplier row for the sizes and call it S20-RS-02")
        pending = self.pending(conversation)
        self.assertEqual(pending[("field", "outer_mm")].value, "26")
        self.assertEqual(pending[("field", "nominal_mm")].value, "18")


class SupplierCorrectionFlowTests(AgentFixture):
    def test_the_demonstration_flow_keeps_the_reference_change_and_applies_the_employee_correction(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "r.csv", (
            "Supplier part,Nominal (mm),OD (mm),Width (mm)\nRX-1826,18,26,4.5\nRX-1725,17.5,25.5,4\n").encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        self.say(conversation, "Let's make a new rod seal based on QA-RS-1800, but 1 mm wider")
        self.say(conversation, "what does the supplier list have around 18 mm?")
        self.say(conversation, "Use the supplier row for the sizes and call it S20-RS-03")
        pending = self.pending(conversation)
        self.assertEqual(pending[("field", "width_mm")].value, "5")      # QA-RS-1800's 4 mm + 1, not the row's 4.5 + 1
        self.assertEqual(pending[("field", "outer_mm")].value, "26")
        self.say(conversation, "Sorry, make the width 5.5 instead")
        item = self.apply(conversation)
        facts = item.revisions.get(number=item.number).facts
        self.assertEqual((facts["nominal_mm"], facts["outer_mm"], facts["width_mm"]), ("18", "26", "5.5"))


class ConfiguredRefinementTests(AgentFixture):
    def test_a_model_size_argument_cannot_send_a_fastener_refinement_to_the_seal_search(self):
        from . import datasets, families
        families.install(self.ws.pk, families.TEMPLATES["fasteners"])
        datasets.build_fasteners(self.ws, self.employee, self.owner, count=150)
        conversation = self.start()
        self.say(conversation, "M10 bolts in zinc")
        before = load_state(conversation).configured_search
        self.assertEqual(before["family"], "bolt")
        refine = {"family": "any", "near_mm": "<N1>", "min_mm": None, "max_mm": None, "outer_mm": None,
                  "width_mm": None, "words": [], "keep_previous": True}
        reply = self.talk(conversation, "Only the 8.8 ones please",
                          lambda b, o: call_body(("search_products", refine)) if not o else answer("Here they are."))
        after = load_state(conversation).configured_search
        self.assertEqual((after["family"], after["filters"].get("strength"), after["filters"].get("thread")),
                         ("bolt", "8.8", "M10"))
        self.assertIsNotNone(reply.data.get("configured_search"))     # answered by the configured finder


class GlossaryWhilePlanningTests(AgentFixture):
    def test_a_trade_term_question_while_planning_is_answered_and_the_plan_kept(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        reply = self.say(conversation, "What does FKM actually mean?")
        self.assertEqual(reply.data["intent"], "general")
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1800")
        self.assertFalse(conversation.proposals.exists())
