"""Session 15 semantic-first assistant (D-61). The hosted boundary is patched; bodies are inspected."""
import json

from .ai import vocabulary
from .ai.extract import extract
from .ai.projection import Mask, masked_words
from .models import Item
from .test_engine import EngineFixture, answer_body


def plan(intent, reply="", refs=(), values=(), question=""):
    return answer_body({"intent": intent, "result_refs": list(refs), "values": list(values),
                        "question": question, "reply": reply})


class MaskingV2Tests(EngineFixture):
    def test_ordinary_words_survive_and_private_words_codes_and_numbers_do_not(self):
        words, numbers = masked_words("Tell Tauranga Kowhai the gasket QA-GK-2000 is 4.50 each, walk me through "
                                      "the remaining blockers", Mask(self.ws.pk))
        self.assertNotIn("tauranga", words.lower())
        self.assertNotIn("kowhai", words.lower())
        self.assertNotIn("QA-GK-2000", words)
        self.assertNotIn("4.50", words)
        self.assertIn("walk me through the remaining blockers", words)
        self.assertEqual(numbers, {"<N1>": "4.50"})

    def test_obvious_misspellings_become_listed_words_and_unknown_words_stay_hidden(self):
        words, _ = masked_words("can u find a gaskit for the pistn", Mask(self.ws.pk))
        self.assertIn("gasket", words)
        self.assertIn("piston", words)
        self.assertEqual(vocabulary.repair("zzqxv"), None)
        self.assertEqual(vocabulary.repair("hnag"), None)
        self.assertEqual(vocabulary.repair("hang"), "hang")
        # Capitalised words (likely names) are never repaired into a listed word.
        self.assertIn("·", masked_words("ask Gasketo", Mask(self.ws.pk))[0])

    def test_spelled_out_size_is_a_search_hint_only(self):
        extraction = extract("Could you show me gasket stock near twenty millimetres?")
        self.assertEqual(extraction["search"]["near"], "20")
        self.assertNotIn("nominal_mm", extraction["claims"])
        self.assertEqual(extract("around twenty-five mm")["search"]["near"], "25")


    def test_configured_family_words_new_to_masking_v2_stay_hidden(self):
        from . import families
        families.install(self.ws.pk, [{"key": "privpulley", "label": "Pulley", "fields": [
            {"key": "groove_profile", "label": "Groove profile", "type": "choice", "access": "public",
             "required": True, "choices": ["Spring", "Flange"]},
        ]}])
        words, _ = masked_words("need a new pulley with a spring profile and a flange, walk me through it",
                                Mask(self.ws.pk))
        for private in ("pulley", "spring", "flange", "profile"):
            self.assertNotIn(private, words)
        self.assertIn("walk me through it", words)


class SemanticRoutingTests(EngineFixture):
    def test_spelled_out_size_finds_the_right_products_locally(self):
        reply = self.say(self.start(), "Could you show me gasket stock near twenty millimetres?")
        self.assertIn("QA-GK-2000", self.shown(reply))

    def test_model_chooses_missing_for_unfamiliar_handover_phrasing_with_context(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S15-SEM-1")
        seen = {}

        def model(context):
            seen.update(context)
            return plan("missing")
        reply = self.say(conversation, "Before I hand this over, walk me through what I still owe you.",
                         live=True, model=model)
        self.assertEqual(reply.data["intent"], "missing")
        self.assertIn("outer diameter", reply.text)
        self.assertEqual(seen["stage"], "proposal")
        self.assertEqual(seen["task"]["family"], "manufactured rod seal")
        self.assertIn("outer diameter", seen["task"]["missing"])
        self.assertTrue(seen["recent"] and "employee" in seen["recent"][0])
        self.assertNotIn("S15-SEM-1", json.dumps(seen))
        self.assertNotIn("QA-RS-1800", json.dumps(seen))
        self.assertFalse(Item.objects.filter(material_id="S15-SEM-1").exists())

    def test_general_question_gets_a_labelled_model_answer(self):
        # D-73: terms in the vetted glossary (rod seal, piston seal) are answered locally; this test keeps
        # covering the model's labelled general answer with a question outside the glossary.
        reply = self.say(self.start(), "whats the difference between a hydraulic and a pneumatic cylinder?", live=True,
                         model=lambda c: plan("general", "A hydraulic cylinder is driven by oil under pressure; a "
                                                         "pneumatic cylinder is driven by compressed air."))
        self.assertEqual(reply.data["intent"], "general")
        self.assertEqual(reply.data["worded_by"], "ai")
        self.assertIn("not checked against your company's records", reply.text)
        self.assertFalse(reply.data.get("results"))

    def test_glossary_terms_are_answered_locally_and_labelled(self):
        reply = self.say(self.start(), "whats the difference between a rod seal and a piston seal?", live=True,
                         model=lambda c: plan("general", "unused"))
        self.assertEqual(reply.data["worded_by"], "local")
        self.assertTrue(reply.text.startswith("General background (not company data)"))
        self.assertIn("piston seal seals across the piston", reply.text)

    def test_model_reply_with_numbers_codes_or_action_claims_is_not_shown(self):
        for bad in ("QA-RS-1800 is a good fit.", "Seals usually last 5 years.", "I've saved that for you.",
                    "P1 is your best option."):
            with self.subTest(bad):
                reply = self.say(self.start(), "hey how is it going", live=True, model=lambda c, b=bad: plan("casual", b))
                self.assertNotIn(bad, reply.text)
                self.assertEqual(reply.data["worded_by"], "local")

    def test_casual_reply_keeps_the_task_and_creates_nothing(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S15-SEM-2")
        reply = self.say(conversation, "cheers mate, good morning btw", live=True,
                         model=lambda c: plan("casual", "Morning! Happy to keep going with that rod seal whenever "
                                                        "you're ready."))
        self.assertEqual(reply.data["worded_by"], "ai")
        self.assertTrue(reply.data["aside"])
        self.assertTrue(self.pending(conversation).get(("create", "create")))
        followup = self.say(conversation, "what else do you need?")
        self.assertEqual(followup.data["intent"], "missing")

    def test_model_create_still_needs_confirmation(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        reply = self.say(conversation, "can we spin up a fresh one off that", live=True,
                         model=lambda c: plan("create", refs=[2]))
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertFalse(conversation.proposals.exists())

    def test_explicit_requests_stay_local_and_get_worded(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm", live=True,
                 model=lambda c: (_ for _ in ()).throw(AssertionError("no interpretation expected"))
                 if "summary" not in c else __import__("desk.test_engine", fromlist=["x"]).reply_body(c["summary"]))
        body = json.loads(self.bodies[0])
        self.assertEqual(body["text"]["format"]["name"], "datadesk_reply")

    def test_failed_model_reading_falls_back_to_the_local_reading(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S15-SEM-3")
        reply = self.say(conversation, "what's the rundown", live=True, model=lambda c: (500, "{}"))
        self.assertTrue(reply.text)
        self.assertEqual(reply.data["worded_by"], "local")

    def test_serialized_history_never_contains_private_values(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S15-SEM-4, drawing DRW-SECRET-41 rev C, "
                               "supplier SUP-PRIVATE-9, for the Tauranga plant")
        self.say(conversation, "sweet as, can you walk me through what's left", live=True,
                 model=lambda c: plan("missing"))
        self.assertTrue(self.bodies)
        for raw in self.bodies:
            for secret in ("DRW-SECRET-41", "SUP-PRIVATE-9", "Tauranga", "S15-SEM-4", "QA-RS-1800",
                           "fixture-secret-canary"):
                self.assertNotIn(secret.encode(), raw)

    def test_model_restart_with_work_in_progress_only_offers_it(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S15-SEM-5")
        reply = self.say(conversation, "bin all this off mate", live=True, model=lambda c: plan("restart"))
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertIn("Start again", reply.data["suggestions"])
        self.assertTrue(self.pending(conversation).get(("create", "create")))

    def test_code_mentioned_in_a_sentence_is_read_by_the_model_and_offers_that_reference(self):
        conversation = self.start()
        reply = self.say(conversation, "I need a record similar to QA-RS-1800", live=True,
                         model=lambda c: plan("create"))
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertIn("Create a new product based on QA-RS-1800", reply.data["suggestions"])
        self.assertFalse(conversation.proposals.exists())

    def test_model_question_is_used_when_there_is_nothing_specific_to_ask_about(self):
        reply = self.say(self.start(), "can you sort out the thing from earlier", live=True,
                         model=lambda c: plan("unclear", question="Which product or task do you mean?"))
        self.assertEqual(reply.text, "Which product or task do you mean?")
        self.assertEqual(reply.data["interpreted_by"], "ai")

    def test_classification_words_leave_only_when_classification_is_shared(self):
        from . import policy
        self.assertIn("u-cup", masked_words("what is a u-cup for", Mask(self.ws.pk))[0])
        policy.set_ai_share(self.ws.pk, ["dimensions"])
        self.assertNotIn("u-cup", masked_words("what is a u-cup for", Mask(self.ws.pk))[0])

    def test_family_word_in_a_general_question_is_read_by_the_model(self):
        reply = self.say(self.start(), "whats the diff between a gasket and an o-ring in plain english", live=True,
                         model=lambda c: plan("general", "A gasket seals two flat faces that are clamped together; an "
                                                         "o-ring is a round ring that sits in a groove."))
        self.assertEqual(reply.data["intent"], "general")
        self.assertFalse(reply.data.get("results"))

    def test_other_family_while_a_product_is_in_progress_offers_a_separate_conversation(self):
        conversation = self.start()
        self.say(conversation, "new gasket like QA-GK-2000, call it S15-SEM-6")
        reply = self.say(conversation, "hang on, I actually need a rod seal based on QA-RS-1800 instead, separate job")
        self.assertEqual(reply.data["intent"], "switch_task")
        create = self.pending(conversation)[("create", "create")]
        self.assertEqual(create.family, "gasket")
