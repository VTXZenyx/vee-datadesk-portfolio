"""Conversation regressions and unfamiliar employee turns. The hosted boundary is patched."""
import json
from uuid import uuid4

from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from . import services, sources
from .ai import orchestrator
from .models import Item
from .test_engine import LOCAL, EngineFixture, answer_body


class ConversationExperienceTests(EngineFixture):
    def test_conversational_contraction_is_not_product_terminology(self):
        reply = self.say(self.start(), "I'm looking for a seal around 20 mm. What have we got?")
        self.assertTrue(self.shown(reply))
        self.assertNotIn("i'm", json.dumps(reply.data.get("notes", [])).lower())

    def test_prefix_question_is_answered_without_guessing_what_it_expands_to(self):
        conversation = self.start()
        self.say(conversation, "Open QA-GK-2000")
        reply = self.say(conversation, "What does QA stand for in QA-GK-2000?")
        self.assertEqual(reply.data["intent"], "terminology")
        self.assertIn("approved convention", reply.text)
        self.assertFalse(conversation.proposals.exists())

    @override_settings(**LOCAL)
    def test_new_family_request_can_continue_elsewhere_without_overwriting_the_first_plan(self):
        conversation = self.start()
        self.say(conversation, "Create a new rod seal")
        reply = self.say(conversation, "Create a new product based on QA-GK-2000.")
        self.assertEqual(reply.data["intent"], "switch_task")
        self.assertEqual(self.say(conversation, "what else do you need?").data["stage"], "plan")
        self.client.force_login(self.employee)
        url = reverse("conversation_switch", args=[self.ws.pk, conversation.pk])
        response = self.client.post(url, {"request": reply.data["switch_request"], "submission": uuid4()})
        self.assertEqual(response.status_code, 302)
        separate = orchestrator.owned(self.employee, self.ws.pk, response.url.rstrip("/").split("/")[-1])
        self.assertIn("QA-GK-2000", separate.messages.last().text)
        self.assertEqual(separate.messages.last().data["planned"]["family"], "gasket")

    def test_relative_edit_from_second_result_survives_a_correction_before_code(self):
        from decimal import Decimal
        conversation = self.start()
        found = self.say(conversation, "rod seals around 18 mm").data["results"][1]
        expected = Decimal(found["dimensions"]["width_mm"]) + 3
        self.say(conversation, "I need to make a new one similar to the second one but 2 mm wider.")
        self.say(conversation, "Actually, sorry, I meant 3 mm wider.")
        self.say(conversation, "call it RS-S15-WIDE")
        pending = self.pending(conversation)
        self.assertEqual(pending["create", "create"].reference.item.material_id, found["material_id"])
        self.assertEqual(Decimal(pending["field", "width_mm"].value), expected)
        item = self.apply(conversation)
        self.assertFalse(item.revisions.get(number=item.number).verified)

    def test_supplier_fill_stays_on_a_plan_without_a_product_code(self):
        data = b"Supplier part,Description,Nominal (mm),Pack qty\nTEST-SUP-15,Ring gasket,27,16\n"
        doc = sources.stage(self.employee, self.ws.pk, "confirmed-gaskets.csv", data)
        sources.confirm(self.employee, self.ws.pk, doc.pk)
        conversation = self.start()
        self.say(conversation, "Create a new gasket, nominal 27 mm")
        reply = self.say(conversation, "Check our supplier documents and fill in whatever you can.")
        self.assertIn("confirmed-gaskets.csv", reply.text)
        self.assertFalse(conversation.proposals.exists())
        self.say(conversation, "call it QA-S15-GASKET")
        self.assertEqual(self.pending(conversation)["field", "pack"].value, "16")

    def test_why_question_cites_current_proposal_and_approved_reference(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it RS-S15-WHY, width 5 mm")
        reply = self.say(conversation, "Why did you choose those specifications?")
        self.assertEqual(reply.data["intent"], "provenance")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertIn("your message", reply.text)

    def test_casual_and_off_topic_turns_preserve_the_active_task(self):
        conversation = self.start()
        self.say(conversation, "Create a new rod seal")
        self.assertEqual(self.say(conversation, "Thanks mate.").data["intent"], "casual")
        self.assertEqual(self.say(conversation, "Can you get me a burger?").data["intent"], "off_topic")
        reply = self.say(conversation, "Help me finish this product so it's ready for approval.")
        self.assertEqual(reply.data["stage"], "plan")
        followup = self.say(conversation, "call it RS-S15-FINISH")
        self.assertEqual(followup.data["intent"], "create")

    def test_previous_provider_failure_can_be_explained_without_a_provider_call(self):
        conversation = self.start()
        previous = self.say(conversation, "rod seals near 18 mm")
        previous.data["failure"] = "busy"
        previous.save(update_fields=["data"])
        reply = self.say(conversation, "Why was AI wording unavailable?", live=True)
        self.assertIn("another request", reply.text)
        self.assertEqual(self.bodies, [])

    def test_semantic_planner_can_choose_readiness_for_unfamiliar_phrasing(self):
        conversation = self.start()
        self.say(conversation, "new gasket code S15-READY, nominal 20 mm")
        def plan(context):
            self.assertTrue(context["product_in_progress"])
            return answer_body({"intent": "missing", "result_refs": [], "values": [], "question": ""})
        reply = self.say(conversation, "can you run through the gaps before handover", live=True, model=plan)
        self.assertEqual(reply.data["intent"], "missing")
        self.assertEqual(reply.data["interpreted_by"], "ai")
        self.assertFalse(Item.objects.filter(workspace=self.ws, material_id="S15-READY").exists())

    @override_settings(**LOCAL)
    def test_existing_and_initial_http_posts_reuse_the_same_submission(self):
        self.client.force_login(self.employee)
        start_url = reverse("assistant", args=[self.ws.pk])
        payload = {"text": "Create a new rod seal", "submission": uuid4()}
        first = self.client.post(start_url, payload)
        second = self.client.post(start_url, payload)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, second.url)
        conversation = orchestrator.owned(self.employee, self.ws.pk, first.url.rstrip("/").split("/")[-1])
        self.assertEqual(conversation.messages.count(), 2)
        respond = reverse("conversation_message", args=[self.ws.pk, conversation.pk])
        payload = {"text": "call it RS-S15-REPLAY", "submission": uuid4()}
        for _ in range(2):
            self.assertEqual(self.client.post(respond, payload).status_code, 302)
        self.assertEqual(conversation.messages.count(), 4)
        self.assertEqual(conversation.proposals.filter(kind="create").count(), 1)


class ProviderPlanningTests(EngineFixture):
    def test_configured_products_offer_opaque_choices_without_sending_configured_facts(self):
        from . import families, policy

        families.install(self.ws.pk, [{"key": "privatecoupl", "label": "Coupling", "fields": [
            {"key": "tooth_count", "label": "Tooth count", "type": "integer", "access": "public", "required": True},
        ]}])
        policy.set_ai_share(self.ws.pk, ["dimensions"])
        conversation = self.start()
        self.say(conversation, "new coupling code S15-OPAQUE, tooth count 24")
        def plan(context):
            self.assertEqual(context["stage"], "proposal")
            self.assertEqual(context["fields"], [])
            return answer_body({"intent": "missing", "result_refs": [], "values": [], "question": ""})
        reply = self.say(conversation, "Could you run through the handover gaps, ClientCanary 725.125", live=True, model=plan)
        self.assertEqual(reply.data.get("interpreted_by"), "ai")
        self.assertEqual(reply.data.get("intent"), "missing")
        self.assertEqual(len(self.bodies), 1)
        for private in (b"privatecoupl", b"ClientCanary", b"725.125", b"S15-OPAQUE", b"tooth_count"):
            self.assertNotIn(private, self.bodies[0])

    def test_inferred_creation_requires_a_confirmation_and_creates_no_proposal(self):
        conversation = self.start()
        def plan(_context):
            return answer_body({"intent": "create", "result_refs": [], "values": [], "question": ""})
        answer = self.say(conversation, "perhaps we could get a record going please", live=True, model=plan)
        self.assertEqual(answer.data["intent"], "clarify")
        self.assertIn("Create a new product", answer.data["suggestions"])
        self.assertFalse(conversation.proposals.exists())


@override_settings(**LOCAL)
class BrowserTurnAdmissionTests(TransactionTestCase):
    def test_concurrent_posts_cannot_start_or_repeat_the_same_turn(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        from django.contrib.auth import get_user_model
        from django.db import connection

        from .models import Membership, Workspace

        user = get_user_model().objects.create_user("s15_browser")
        workspace = Workspace.objects.create(name="Fictional concurrent assistant test")
        Membership.objects.create(user=user, workspace=workspace, role="owner")
        conversation, _ = orchestrator.start(user, workspace.pk)
        token = uuid4()
        message = "Create a new rod seal"
        entered, release = Event(), Event()
        respond = orchestrator._respond

        def delayed(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("The adversarial request did not finish.")
            return respond(*args)

        def original():
            try:
                return orchestrator.respond(user, workspace.pk, conversation, message, submission=token)
            finally:
                connection.close()

        with patch.object(orchestrator, "_respond", side_effect=delayed), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(original)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(orchestrator.TurnInProgress):
                    orchestrator.respond(user, workspace.pk, conversation, message, submission=token)
                with self.assertRaises(orchestrator.TurnInProgress):
                    orchestrator.respond(user, workspace.pk, conversation, "Find gaskets", submission=uuid4())
            finally:
                release.set()
            answer = pending.result(timeout=5)
        self.assertEqual(orchestrator.respond(user, workspace.pk, conversation, message, submission=token).pk, answer.pk)
        self.assertEqual(conversation.messages.count(), 2)
