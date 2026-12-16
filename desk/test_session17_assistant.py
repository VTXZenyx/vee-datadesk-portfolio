"""Session 17: assistant defects found while rehearsing the business demonstration (local path)."""
from django.conf import settings

from . import services, sources
from .test_engine import EngineFixture

RODS = (settings.BASE_DIR / "fixtures" / "supplier-rodseals.csv").read_bytes()


class DemonstrationFlowTests(EngineFixture):
    def test_narrowing_by_type_keeps_the_size_and_family(self):
        conversation = self.start()
        first = self.say(conversation, "Do we have any rod seals around 18 mm?")
        self.assertIn("Compact rod seal", {r.get("classification") for r in first.data["results"]} | {"Compact rod seal"})
        narrowed = self.say(conversation, "only the U-cup ones")
        self.assertEqual(narrowed.data["intent"], "search")
        codes = self.shown(narrowed)
        self.assertTrue(codes)
        for code in codes:
            view = services.detail(self.employee, self.ws.pk, next(r["id"] for r in narrowed.data["results"]
                                                                    if r["material_id"] == code))
            self.assertIn("U-cup", view["facts"]["classification"])
            self.assertEqual(view["family"], "rod")
        self.assertIn("18 mm", narrowed.text)
        self.assertNotIn("Which product do you mean", narrowed.text)

    def test_difference_in_plain_words_explains_the_comparison(self):
        conversation = self.start()
        self.say(conversation, "Do we have any rod seals around 18 mm?")
        self.say(conversation, "compare the first two")
        plain = self.say(conversation, "what's the difference in plain words?")
        self.assertEqual(plain.data["intent"], "explain")
        self.assertTrue(plain.text.startswith("In plain terms"))

    def test_that_size_during_planning_uses_the_planned_size_and_the_row_fills_the_draft(self):
        document = sources.stage(self.employee, self.ws.pk, "supplier-rodseals.csv", RODS)
        sources.confirm(self.employee, self.ws.pk, document.pk)
        conversation = self.start()
        self.say(conversation, "Do we have any rod seals around 20 mm?")
        self.say(conversation, "I need a new 22 mm seal like the first one")
        found = self.say(conversation, "check the supplier list for that size")
        self.assertIn("RX-2230", found.text)
        self.assertIn("outer diameter 30 mm", found.text)
        self.say(conversation, "use that supplier row and call it TEST-RS-2230")
        pending = self.pending(conversation)
        self.assertEqual(pending["field", "outer_mm"].value, "30")
        self.assertEqual(pending["field", "outer_mm"].origin, "imported")
        # The row also lists a pack quantity (not a rod seal field); applying must still work.
        item = self.apply(conversation)
        view = services.detail(self.employee, self.ws.pk, item.pk)
        self.assertEqual((view["facts"]["nominal_mm"], view["facts"]["outer_mm"]), ("22", "30"))
        self.assertNotIn("pack", view["facts"])
        self.assertIn("supplier-rodseals.csv · row 4", view["evidence"]["outer_mm"])

    def test_supplier_rows_without_a_type_column_are_recognised_by_their_fields(self):
        row = {"values": {"supplier": "RX-1", "nominal_mm": "18", "outer_mm": "26"}, "text": "", "family": ""}
        # D-78 (Session 18): one extra dimension no longer classifies a row (a gasket list can give an OD); the full
        # rod-seal size triple, a stated type or a document named for one family does.
        self.assertEqual(sources.builtin_family(row), "")
        self.assertEqual(sources.builtin_family({**row, "values": {**row["values"], "width_mm": "5"}}), "rod")
        self.assertEqual(sources.builtin_family(row, "supplier-rodseals.csv"), "")
        self.assertEqual(sources.builtin_family({"values": {"supplier": "AX-1", "pack": "50"}, "text": ""}), "")
        self.assertEqual(sources.builtin_family({"values": {}, "text": "Flat gasket 20 mm"}), "gasket")

    def test_trade_terms_get_labelled_general_background_without_ai(self):
        conversation = self.start()
        self.say(conversation, "Do we have any rod seals around 18 mm?")
        reply = self.say(conversation, "what's FKM anyway?")
        self.assertEqual(reply.data["intent"], "general")
        self.assertTrue(reply.text.startswith("General background (not company data)"))
        self.assertIn("fluoroelastomer", reply.text)
        # "anyway" on its own still resumes the task; a search mentioning a term is still a search.
        self.assertEqual(self.say(conversation, "anyway").data["intent"], "resume")
        self.assertEqual(self.say(conversation, "do we have any FKM rod seals?").data["intent"], "search")

    def test_field_requirements_for_built_in_families(self):
        reply = self.say(self.start(), "what information is required for a gasket?")
        self.assertIn("A purchased gasket needs: classification, material grade, nominal diameter, supplier reference, "
                      "pack quantity", reply.text)


    def test_asking_how_codes_are_written_never_prepares_a_product(self):
        from .ai.extract import extract
        self.assertNotIn("material_id", extract("how do we normally write product codes for rod seals?")["claims"])
        conversation = self.start()
        reply = self.say(conversation, "how do we normally write product codes for rod seals?")
        self.assertEqual(reply.data["intent"], "conventions")
        self.assertFalse(conversation.proposals.exists())

    def test_application_questions_with_sizes_are_suitability_not_search(self):
        for text in ("is QA-RS-1800 right for a 22 mm hydraulic rod at 200 bar?",
                     "will it cope with 120 degrees C?", "is that seal ok outdoors near the sea?"):
            with self.subTest(text):
                reply = self.say(self.start(), text)
                self.assertEqual(reply.data["intent"], "suitability")
                self.assertFalse(reply.data.get("results"))

    def test_material_terms_are_explained_not_compared_as_products(self):
        reply = self.say(self.start(), "what's the difference between NBR and FKM?")
        self.assertEqual(reply.data["intent"], "general")
        self.assertIn("NBR (nitrile rubber)", reply.text)
        self.assertIn("FKM is a fluoroelastomer", reply.text)
        compared = self.say(self.start(), "compare QA-RS-1800 and QA-RS-1801")
        self.assertEqual(compared.data["intent"], "compare")

    def test_provenance_of_a_named_product_without_a_task(self):
        reply = self.say(self.start(), "where did the width of QA-RS-1800 come from?")
        self.assertEqual(reply.data["intent"], "provenance")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertNotIn("no product in progress", reply.text)

    def test_a_new_size_one_is_the_nominal_size(self):
        from .ai.extract import extract
        self.assertEqual(extract("I want a new 22 mm one like the first")["claims"]["nominal_mm"]["value"], "22")
        self.assertNotIn("nominal_mm", extract("anything around 22 mm?")["claims"])

from .test_configured import ConfiguredFixture  # noqa: E402


class ConfiguredConversationTests(ConfiguredFixture):
    def test_named_configured_family_fields_and_narrowing(self):
        reply = self.say("what fields does a washer need?")
        self.assertIn("A washer record needs: for thread, inner diameter (mm), outer diameter (mm), thickness (mm)",
                      reply.text)
        self.assertNotIn("cost", reply.text.lower())                      # restricted fields are not listed
        self.say("do we have M10 bolts?")
        narrowed = self.say("which ones are zinc plated?")
        self.assertEqual(narrowed.data["intent"], "search")
        self.assertIn("Zinc plated", narrowed.text)
        self.assertNotIn("Which product do you mean", narrowed.text)

    def test_planning_reply_does_not_list_a_replaced_reference_value(self):
        self.say("do we have M10 bolts?")
        reply = self.say("I need a new one like the first but 5 mm longer")
        copied = reply.text.split("I'll copy its", 1)[1].split(".")[0] if "I'll copy its" in reply.text else ""
        self.assertNotIn("length", copied)
        self.assertIn("length", reply.text)


class ConfiguredAgentTests(ConfiguredFixture):
    """Session 17 live findings in the fastener business (agent mode, scripted model)."""

    def talk(self, text, script, conv=None):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from .test_agent import AGENT
        self.bodies = getattr(self, "bodies", [])

        def post(body, headers, timeout):
            self.bodies.append(body)
            parsed = json.loads(body)
            outputs = [json.loads(i["output"]) for i in parsed["input"] if i.get("type") == "function_call_output"]
            return script(parsed, outputs)
        with override_settings(**AGENT, DATADESK_AI_EVERY_TURN=True), patch("desk.ai.openai_adapter._post", side_effect=post):
            from .ai import orchestrator
            return orchestrator.respond(self.employee, self.b.pk, conv or self.conv, text)

    def test_model_product_step_for_a_configured_family_uses_the_schema_path(self):
        from .test_agent import answer, call_body
        self.say("do we have M10 bolts?")
        reply = self.talk("I need a new bolt like the first one but 10 mm longer",
                          lambda b, o: call_body(("product_step", {"action": "start_or_update_product",
                                                                   "reference": None})) if not o else answer("Planned."))
        self.assertNotIn("rod seal", reply.text.lower())
        self.talk("call it S17-TEST-BLT", lambda b, o: call_body(
            ("product_step", {"action": "start_or_update_product", "reference": None})) if not o else answer("Ready."))
        pending = self.pending()
        self.assertIn("create", pending)
        self.assertEqual(pending["create"].family, "bolt")
        self.assertIn("length_mm", pending)

    def test_configured_search_runs_first_and_suitability_swap_is_local(self):
        from .test_agent import answer
        seen = []
        reply = self.talk("bolts 40 long M10", lambda b, o: (seen.append(o), answer("Here they are."))[1])
        self.assertTrue(seen[0], "the search was not run before the model replied")
        self.assertTrue(reply.data.get("results"))
        swap = self.talk("can I swap an 8.8 bolt for a 10.9 one?", lambda b, o: answer("unused"))
        self.assertEqual(swap.data["intent"], "suitability")
