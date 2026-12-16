"""Session 19 regressions from a live acceptance test (R1-R9). Offline."""
from .models import Item
from .test_engine import EngineFixture


class OwnerFailureTests(EngineFixture):
    def results(self, message):
        return [r["material_id"] for r in message.data.get("results") or []]

    def test_r1_naming_question_never_becomes_a_product_code(self):
        from .ai.extract import extract
        self.assertIsNone(extract("How does our company normally name its products?")["claims"].get("material_id"))
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800")
        self.say(conversation, "How does our company normally name its products?")
        self.assertFalse(conversation.proposals.filter(kind="create", value="s").exists())

    def test_r2_r3_first_suitable_reference_and_no_stale_focus(self):
        conversation = self.start()
        old = self.results(self.say(conversation, "rod seals around 30 mm"))[0]
        self.say(conversation, "where did that come from?")                  # focus on the old product
        new = self.say(conversation, "rod seals around 18 mm")
        first = self.results(new)[0]
        reply = self.say(conversation, "Use the first suitable reference, but I need the width increased by 1 mm.")
        self.assertEqual(reply.data["intent"], "create")
        self.assertIn(first, reply.text)
        self.assertNotIn(old, reply.text)
        from .ai.engine import load_state
        self.assertEqual(load_state(conversation).planned["reference"]["material_id"], first)
        width = Item.objects.get(workspace=self.ws, material_id=first).revisions.order_by("-number").first().facts["width_mm"]
        reply = self.say(conversation, "Actually, make it 2 mm wider than the original.")
        from decimal import Decimal
        self.assertIn(f"{Decimal(width) + 2:g} mm", reply.text)

    def test_r3_ambiguous_original_asks_instead_of_using_an_old_product(self):
        conversation = self.start()
        old = self.results(self.say(conversation, "rod seals around 30 mm"))[0]
        self.say(conversation, "where did that come from?")
        self.say(conversation, "rod seals around 18 mm")
        reply = self.say(conversation, "make a new one 2 mm wider than the original")
        self.assertNotIn(old, reply.text)
        chosen = self.say(conversation, "the first one")
        self.assertEqual(chosen.data["intent"], "create")

    def plan_on_first_result(self, conversation):
        first = self.results(self.say(conversation, "rod seals around 18 mm"))[0]
        self.say(conversation, "Use the first suitable reference, but I need the width increased by 1 mm.")
        return first

    def test_r4_readiness_lists_real_unknowns_not_only_the_code(self):
        conversation = self.start()
        first = self.plan_on_first_result(conversation)
        reply = self.say(conversation, "What else do we need before my manager can approve it?")
        self.assertEqual(reply.data["intent"], "missing")
        self.assertIn(first, reply.text)
        self.assertIn("Still unknown", reply.text)
        self.assertIn("nominal diameter", reply.text)
        self.assertIn("nominal_mm", reply.data["missing"])
        worked = self.say(conversation, "Tell me what you've worked out so far and what you're unsure about.")
        self.assertEqual(worked.data["intent"], "missing")

    def test_r5_supplier_check_uses_the_size_in_play(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "rows.csv",
                            "Supplier part,Nominal (mm),OD (mm),Width (mm)\nZX-1800,18,26,4\n".encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        self.plan_on_first_result(conversation)
        reply = self.say(conversation, "Check our supplier documents and see what else you can find.")
        self.assertIn("ZX-1800", reply.text)
        self.assertNotIn("Which supplier part or size", reply.text)

    def test_r6_description_targets_the_plan_not_an_older_product(self):
        conversation = self.start()
        old = self.results(self.say(conversation, "rod seals around 30 mm"))[0]
        self.say(conversation, "where did that come from?")
        self.plan_on_first_result(conversation)
        reply = self.say(conversation, "Can you help me write the product description?")
        self.assertNotIn(old, reply.text)
        self.assertIn("nominal diameter", reply.text)

    def test_r7_resume_prefers_the_newest_search_and_earlier_results_go_back_one(self):
        conversation = self.start()
        self.plan_on_first_result(conversation)
        gaskets = self.results(self.say(conversation, "Find me some gaskets around 50 mm."))
        self.say(conversation, "Hang on, I'm grabbing a coffee. How's your day going?")
        resumed = self.say(conversation, "Anyway, where were we?")
        self.assertIn("gaskets", resumed.text)
        narrowed = self.say(conversation, "Can you narrow those down to the CNAF ones?")
        self.assertEqual(narrowed.data["intent"], "search")
        back = self.say(conversation, "Actually, let's go back to the earlier results.")
        self.assertEqual(back.data["intent"], "previous_results")
        self.assertEqual(self.results(back), gaskets)
        product = self.say(conversation, "back to the new product")
        self.assertIn("Reference:", product.text)

    def test_r8_patterns_question_is_about_learning(self):
        conversation = self.start()
        self.plan_on_first_result(conversation)
        reply = self.say(conversation, "Have you noticed any patterns in our existing records?")
        self.assertEqual(reply.data["intent"], "conventions")

    def test_empty_search_clears_reference_candidates_and_can_go_back(self):
        from .ai.engine import load_state
        conversation = self.start()
        original = self.results(self.say(conversation, "rod seals around 18 mm"))
        self.say(conversation, "Tell me about the first one")
        self.assertEqual(self.results(self.say(conversation, "Find gaskets between 1 and 2 mm")), [])
        state = load_state(conversation)
        self.assertEqual(state.results, [])
        self.assertIsNone(state.focus)
        reply = self.say(conversation, "Make a new gasket from the first result")
        self.assertIn("There isn't a product at that position", reply.text)
        state = load_state(conversation)
        self.assertIsNone(state.reference)
        self.assertEqual(state.results, [])
        self.assertEqual(self.results(self.say(conversation, "Go back to the earlier results")), original)

    def test_selected_revision_change_blocks_calculation_and_draft_proposal(self):
        from unittest.mock import patch

        conversation = self.start()
        ref = self.plan_on_first_result(conversation)
        item = Item.objects.get(workspace=self.ws, material_id=ref)
        release = item.revisions.get(number=1)
        release.number = 2  # simulate the catalogue advancing after the employee selected revision 1
        with patch("desk.ai.engine.services.latest_release", return_value=release):
            reply = self.say(conversation, "The product code is S19-STALE-1")
        self.assertIn("changed from approved revision 1 to 2", reply.text)
        self.assertFalse(conversation.proposals.exists())

    def test_search_dimensions_cannot_be_carried_into_an_unrelated_pending_plan(self):
        conversation = self.start()
        first = self.plan_on_first_result(conversation)
        self.say(conversation, "Find gaskets around 50 mm")
        self.say(conversation, "Back to the new product")
        self.say(conversation, "Code S19-ISOLATED-1")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, first)
        self.assertNotIn(("field", "nominal_mm"), pending)

    def test_catalogue_lookup_labels_values_with_their_approved_revision(self):
        from . import services

        item = Item.objects.get(workspace=self.ws, material_id="QA-RS-1800")
        release = services.latest_release(item)
        services.save(self.employee, self.ws.pk, item.pk, item.number, {"width_mm": "9.25"}, False)
        reply = self.say(self.start(), "Show me QA-RS-1800")
        result = reply.data["results"][0]
        self.assertEqual(result["number"], release.number)
        self.assertEqual(result["dimensions"]["width_mm"], release.facts["width_mm"])
        self.assertNotIn("9.25", reply.text)

    def test_rebase_and_relative_change_use_the_replacement_release(self):
        conversation = self.start()
        self.say(conversation, "Start a rod seal based on QA-RS-1800")
        self.say(conversation, "Please base the plan on QA-RS-1801 and make the width 1 mm wider")
        self.say(conversation, "Code S191-REBASE")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].reference.item.material_id, "QA-RS-1801")
        self.assertEqual(pending[("field", "width_mm")].value, "6")


class SelfDescriptionTests(EngineFixture):
    def test_r9_basically_chatgpt_is_not_shown(self):
        from .test_agent import AGENT, answer
        from unittest.mock import patch
        from django.test import override_settings
        from .ai import orchestrator
        import json
        conversation = self.start()

        def post(body, headers, timeout):
            return answer("I'm basically ChatGPT, but for your products.")
        with override_settings(**AGENT), patch("desk.ai.openai_adapter._post", side_effect=post):
            reply = orchestrator.respond(self.employee, self.ws.pk, conversation, "how are you different from chatgpt?")
        self.assertNotIn("basically ChatGPT", reply.text)


class ContinuationTests(EngineFixture):
    """Failure 9: a full conversation refused further messages and lost the plan, reference and results."""

    def test_full_conversation_continues_with_plan_reference_and_evidence(self):
        from django.test import override_settings
        from django.urls import reverse
        from .ai import orchestrator
        from .ai.engine import load_state
        from .models import Conversation, Message
        from .test_engine import LOCAL
        conversation = self.start()
        first = [r["material_id"] for r in self.say(conversation, "rod seals around 18 mm").data["results"]][0]
        self.say(conversation, "Use the first suitable reference, but I need the width increased by 1 mm.")
        self.say(conversation, "it's 18 mm nominal")
        while conversation.messages.count() < orchestrator.MAX_MESSAGES:
            Message.objects.create(conversation=conversation, author="employee", text="hmm")
        self.client.force_login(self.employee)
        with override_settings(**LOCAL):
            response = self.client.post(reverse("conversation_message", args=[self.ws.pk, conversation.pk]),
                                        {"text": "What else do we need before my manager can approve it?"})
        new = Conversation.objects.exclude(pk=conversation.pk).filter(user=self.employee).latest("created")
        self.assertRedirects(response, reverse("conversation", args=[self.ws.pk, new.pk]), fetch_redirect_response=False)
        reply = new.messages.filter(author="assistant").last()
        self.assertEqual(reply.data["intent"], "missing")
        self.assertIn(first, reply.text)
        self.assertIn("Planned width", reply.text)
        self.assertNotIn("nominal diameter, outer", reply.text)          # 18 mm nominal was carried as evidence
        self.assertEqual(load_state(new).planned["reference"]["material_id"], first)
        self.say(new, "code S19-RS-1")
        self.assertEqual(self.pending(new)[("field", "nominal_mm")].value, "18")

    def test_rollover_replays_same_submission_and_preserves_original(self):
        from unittest.mock import patch
        from uuid import uuid4

        from django.test import override_settings
        from django.urls import reverse

        from .models import Conversation
        from .test_engine import LOCAL

        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        self.client.force_login(self.employee)
        url = reverse("conversation_message", args=[self.ws.pk, conversation.pk])
        post = {"text": "Compare the first two", "submission": str(uuid4())}
        # Force rollover on the next turn without filling the transcript with unrelated employee messages.
        with override_settings(**LOCAL), patch("desk.ai.orchestrator.MAX_MESSAGES", 2):
            # The new conversation has a single summary message, so it can admit the next turn.
            first = self.client.post(url, post)
            second = self.client.post(url, post)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, second.url)
        self.assertEqual(Conversation.objects.filter(user=self.employee).count(), 2)
        self.assertEqual(conversation.messages.count(), 2)
