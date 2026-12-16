"""Session 08: intent engine, conversation state, AI wording, knowledge lifecycle and accounts.

Offline only. In live-mode tests `_post` is patched, so each test inspects the exact HTTP body
DataDesk would send to OpenAI and nothing leaves the machine. The stand-in model only rewrites
the summary it receives; it proves the plumbing and safeguards, not real model quality.
Expected search answers come from `datasets.CURATED_QUERIES`, written by hand from the records.
"""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from . import datasets, knowledge, services
from .ai import orchestrator, proposals
from .ai.openai_adapter import MODEL
from .models import AIProviderAttempt, AIProviderBudget, Item, KnowledgeItem, Membership, Proposal, Workspace

PRICE = json.dumps({"model": MODEL, "version": "fixture-v1", "input_usd": "0.75", "cached_usd": "0.075",
                    "output_usd": "4.50", "nzd_per_usd": "2.0"})
USAGE = {"input_tokens": 900, "output_tokens": 80, "total_tokens": 980,
         "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
LOCAL = {"DATADESK_AI": {"provider": "simulated"}, "DATADESK_AI_SYNTHETIC": True, "DATADESK_AI_DISCLOSURE": {}}
LIVE = {"DATADESK_AI": {"provider": "openai", "model": MODEL, "budget_nzd": "0.5", "max_retries": 0},
        "DATADESK_OPENAI_ENABLED": True, "DATADESK_OPENAI_NETWORK": False, "DATADESK_AI_SYNTHETIC": True,
        "DATADESK_OPENAI_KEY": "fixture-secret-canary-OPENAI", "DATADESK_OPENAI_PRICING": PRICE,
        "DATADESK_AI_DISCLOSURE": {}}
PRIVATE = ("Tauranga", "DRW-SECRET-41", "SUP-PRIVATE-9", "fixture-secret-canary", "Kowhai")


def reply_body(text, usage=USAGE):
    return 200, json.dumps({
        "id": "resp_fixture", "object": "response", "status": "completed", "model": MODEL,
        "service_tier": "default", "usage": usage,
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": json.dumps({"reply": text}), "annotations": []}]}],
    }).encode()


def answer_body(answer, usage=USAGE):
    return 200, json.dumps({
        "id": "resp_fixture", "object": "response", "status": "completed", "model": MODEL,
        "service_tier": "default", "usage": usage,
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": json.dumps(answer), "annotations": []}]}],
    }).encode()


class EngineFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Seals Ltd")
        cls.owner = User.objects.create_user("owner_ana")
        cls.employee = User.objects.create_user("employee_ben")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import", "propose_knowledge"])
        cls.manifest = datasets.build_curated(cls.ws, cls.employee, cls.owner)
        from . import policy
        policy.set_ai_share(cls.ws.pk, ["dimensions", "grade", "classification"])
        cls.other = Workspace.objects.create(name="Other fictional company")
        cls.stranger = User.objects.create_user("other_owner")
        Membership.objects.create(workspace=cls.other, user=cls.stranger, role="owner")

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        self.bodies = []

    def start(self, user=None):
        with override_settings(**LOCAL):
            return orchestrator.start(user or self.employee, self.ws.pk)[0]

    def say(self, conversation, text, user=None, live=False, model=None):
        settings = LIVE if live else LOCAL

        def post(body, headers, timeout):
            self.bodies.append(body)
            context = json.loads(json.loads(body)["input"][0]["content"])
            if model:
                return model(context)
            return reply_body(context["summary"]) if "summary" in context else answer_body(
                {"intent": "unclear", "result_refs": [], "values": [], "question": "Could you say that another way?"})

        with override_settings(**settings), patch("desk.ai.openai_adapter._post", side_effect=post):
            return orchestrator.respond(user or self.employee, self.ws.pk, conversation, text)

    def pending(self, conversation):
        return {(p.kind, p.field or "create"): p for p in conversation.proposals.filter(status="pending")}

    def apply(self, conversation, user=None):
        with override_settings(**LOCAL):
            ids = list(conversation.proposals.filter(status="pending").values_list("pk", flat=True))
            proposals.decide(user or self.employee, self.ws.pk, conversation, ids)
        conversation.refresh_from_db()
        return conversation.item

    def shown(self, message):
        return [r["material_id"] for r in message.data.get("results", [])]


class CuratedQueryTests(EngineFixture):
    def test_curated_queries_match_hand_written_expectations(self):
        for case in datasets.CURATED_QUERIES:
            with self.subTest(case["text"]):
                conversation = self.start()
                message = self.say(conversation, case["text"])
                self.assertEqual(message.data["intent"], case["intent"], message.text)
                shown = self.shown(message)
                if "top" in case:
                    self.assertEqual(shown[:1], [case["top"]], message.text)
                for code in case.get("include", ()):
                    self.assertIn(code, shown)
                for code in case.get("exclude", ()):
                    self.assertNotIn(code, shown)
                if "count" in case:
                    self.assertEqual(len(shown), case["count"], message.text)
                self.assertFalse(conversation.proposals.exists(), "a read-only request created a proposal")

    def test_greeting_explains_capabilities_without_asking_for_product_details(self):
        message = self.say(self.start(), "Hi, what can you help me with?")
        self.assertIn("find existing products", message.text)
        self.assertNotIn("identifier", message.text.lower())
        self.assertNotIn("family", message.text.lower())

    def test_other_workspaces_are_never_searched(self):
        with override_settings(**LOCAL):
            foreign = orchestrator.start(self.stranger, self.other.pk)[0]
            message = orchestrator.respond(self.stranger, self.other.pk, foreign, "rod seals around 18 mm")
        self.assertEqual(message.data.get("results"), [])
        message = self.say(self.start(), "QA-RS-1800", user=self.employee)
        self.assertEqual(self.shown(message), ["QA-RS-1800"])
        with override_settings(**LOCAL):
            message = orchestrator.respond(self.stranger, self.other.pk, foreign, "tell me about QA-RS-1800")
        self.assertNotIn("is a manufactured", message.text)


class ConversationTests(EngineFixture):
    def run_conversation(self, lines):
        conversation = self.start()
        replies = [self.say(conversation, line) for line in lines]
        return conversation, replies

    def test_owner_style_conversation_end_to_end(self):
        conversation, r = self.run_conversation([
            "Hi, what can you help me with?",
            "Do we have any rod seals around 18 mm?",
            "Which one is closest?",
            "Compare the first two",
            "Create a new product based on the second one",
            "Make it 18 mm and call it TEST-ROD-001",
            "The outer diameter is 27 mm and the width is 4 mm",
            "Actually, change the width to 4.5 mm",
            "What else do you need?",
            "Can you generate the description?",
        ])
        self.assertEqual([m.data["intent"] for m in r], ["help", "search", "closest", "compare", "create", "create",
                                                          "update", "update", "missing", "describe"])
        self.assertIsNone(r[2].data["focus"])
        self.assertIn("QA-RS-1800, QA-RS-1801 tie", r[2].text)
        self.assertEqual(r[3].data["comparison"]["products"], ["QA-RS-1800", "QA-RS-1801"])
        self.assertIn("QA-RS-1801", r[4].text)            # the second result became the reference
        self.assertIn("What product code", r[4].text)
        pending = self.pending(conversation)
        self.assertEqual(pending["create", "create"].value, "TEST-ROD-001")
        self.assertEqual(pending["create", "create"].reference.item.material_id, "QA-RS-1801")
        self.assertEqual({k[1]: p.value for k, p in pending.items() if k[0] == "field"},
                         {"nominal_mm": "18", "outer_mm": "27", "width_mm": "4.5"})
        self.assertEqual(conversation.proposals.filter(field="width_mm", status="stale").count(), 1)
        self.assertIn("drawing reference and revision", r[8].text)
        self.assertNotIn("outer diameter", r[8].text)
        self.assertEqual(r[9].data["description"]["short"], "Rod seal PU93 18 mm")
        self.assertTrue(Item.objects.filter(material_id="QA-RS-1801", number=1).exists())

    def test_alternative_phrasing_reaches_the_same_proposals(self):
        conversation, r = self.run_conversation([
            "hello",
            "have we got any rod seals near 18mm",
            "what's the best match?",
            "show me the difference between them",
            "use the first one for a new rod seal",
            "call it TEST-ROD-002, an 18 mm rod seal",
            "OD 26 mm, 4 mm wide",
            "make the width 5 mm instead",
            "anything else?",
        ])
        self.assertEqual([m.data["intent"] for m in r], ["help", "search", "closest", "compare", "create", "create",
                                                          "update", "update", "missing"])
        pending = self.pending(conversation)
        self.assertEqual(pending["create", "create"].reference.item.material_id, "QA-RS-1800")
        self.assertEqual({k[1]: p.value for k, p in pending.items() if k[0] == "field"},
                         {"nominal_mm": "18", "outer_mm": "26", "width_mm": "5"})

    def test_reference_is_never_used_as_the_new_code_and_duplicates_are_refused(self):
        conversation, r = self.run_conversation(["Create a new rod seal based on QA-RS-1800 and call it QA-RS-1800"])
        self.assertFalse(conversation.proposals.filter(kind="create").exists())
        self.assertIn("reference product", r[0].text)
        conversation, r = self.run_conversation(["new rod seal like QA-RS-1800, call it QA-RS-2000"])
        self.assertFalse(conversation.proposals.filter(kind="create").exists())
        self.assertIn("already exists", r[0].text)

    def test_searching_or_comparing_never_starts_a_product(self):
        conversation, r = self.run_conversation(["Find our existing rod seals around 18 mm",
                                                  "Which one would be the closest match?",
                                                  "Can you show me the difference between them?"])
        self.assertEqual([m.data["intent"] for m in r], ["search", "closest", "compare"])
        self.assertFalse(conversation.proposals.exists())
        self.assertNotIn("identifier", " ".join(m.text for m in r).lower())

    def test_changing_reference_and_restarting_invalidate_old_context(self):
        conversation, r = self.run_conversation(["rod seals around 18 mm", "Create a new product based on the first one",
                                                  "actually use the second one", "call it TEST-ROD-003"])
        self.assertEqual(self.pending(conversation)["create", "create"].reference.item.material_id, "QA-RS-1801")
        # D-63: dropping pending work needs an explicit confirmation; asking keeps everything.
        message = self.say(conversation, "start again")
        self.assertEqual(message.data["intent"], "clarify")
        self.assertTrue(conversation.proposals.filter(status="pending").exists())
        message = self.say(conversation, "Yes, drop it and start fresh")
        self.assertEqual(message.data["intent"], "restart")
        self.assertFalse(conversation.proposals.filter(status="pending").exists())
        message = self.say(conversation, "compare the first two")
        self.assertIn("Which products", message.text)

    def test_gasket_creation_with_local_supplier_then_release_by_the_owner(self):
        conversation, r = self.run_conversation([
            "Create a purchased gasket based on QA-GK-1950, nominal 19.75 mm, 25 per pack, supplier SUP-PRIVATE-9, "
            "call it TEST-GK-001"])
        pending = self.pending(conversation)
        self.assertEqual(pending["field", "supplier"].source.get("local"), True)
        self.assertEqual(pending["field", "pack"].value, "25")
        item = self.apply(conversation)
        view = services.detail(self.employee, self.ws.pk, item.pk)
        self.assertEqual(view["facts"]["grade"], "EPDM70")
        self.assertEqual(view["facts"]["supplier"], "SUP-PRIVATE-9")
        services.save(self.employee, self.ws.pk, item.pk, view["number"], {}, True)
        item.refresh_from_db()
        services.submit(self.employee, self.ws.pk, item.pk, item.number)
        with self.assertRaises(PermissionDenied):
            services.review(self.employee, self.ws.pk, item.pk, item.number, approve=True)
        services.review(self.owner, self.ws.pk, item.pk, item.number, approve=True)
        export = services.publish(self.employee, self.ws.pk, item.pk, item.number, "customer")
        self.assertNotIn(b"SUP-PRIVATE-9", bytes(export.payload))
        with self.assertRaises(PermissionDenied):
            services.publish(self.employee, self.ws.pk, item.pk, item.number, "internal")

    def test_values_for_the_wrong_family_and_unsupported_units_are_explained(self):
        conversation, r = self.run_conversation(["new gasket like QA-GK-1900, call it TEST-GK-002",
                                                  "drawing DRW-SECRET-41 rev C, outer diameter 3 cm"])
        self.assertFalse(conversation.proposals.filter(field__in=("drawing", "outer_mm")).exists())
        self.assertIn("millimetres", r[1].text)


class LiveWordingTests(EngineFixture):
    def test_ai_words_the_reply_from_a_minimal_payload(self):
        conversation = self.start()
        message = self.say(conversation, "Hi, our Tauranga customer Kowhai needs rod seals around 18 mm", live=True)
        self.assertEqual(message.data["worded_by"], "ai")
        self.assertEqual(len(self.bodies), 1)
        body = json.loads(self.bodies[0])
        self.assertIs(body["store"], False)
        self.assertNotIn("tools", body)
        self.say(conversation, "create a new rod seal based on the first one, call it TEST-ROD-9, "
                               "drawing DRW-SECRET-41 rev C, outer 26 mm", live=True)
        for raw in self.bodies:
            for secret in PRIVATE:
                self.assertNotIn(secret.encode(), raw, f"{secret} reached the provider payload")
        self.assertTrue(self.pending(conversation))      # proposals are local; wording cannot change them

    def test_masked_out_requests_cost_nothing_and_greetings_cost_one_interpretation(self):
        # D-61: a greeting is read by the model so the reply is natural; nothing is sent when no listed word
        # survives masking, and a turn never makes more than one request.
        conversation = self.start()
        self.say(conversation, "purple elephants", live=True)
        self.assertEqual(self.bodies, [])
        self.assertFalse(AIProviderAttempt.objects.exists())
        self.say(conversation, "hello", live=True)
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(json.loads(self.bodies[0])["text"]["format"]["name"], "datadesk_interpretation")

    def test_ungrounded_ai_reply_is_replaced_by_the_local_summary(self):
        message = self.say(self.start(), "rod seals around 18 mm", live=True,
                           model=lambda context: reply_body("Use QA-RS-9999, it is 99 mm and fully compatible."))
        self.assertEqual(message.data["worded_by"], "local")
        self.assertEqual(message.data["failure"], "ungrounded")
        self.assertNotIn("QA-RS-9999", message.text)

    def test_provider_failure_keeps_the_work_and_says_so(self):
        conversation = self.start()
        message = self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-ROD-10", live=True,
                           model=lambda context: (500, b""))
        self.assertEqual(message.data["worded_by"], "local")
        self.assertIn("Nothing was changed", message.data["notice"])
        self.assertTrue(self.pending(conversation))

    def test_spending_cap_blocks_dispatch(self):
        settings = dict(LIVE, DATADESK_AI={**LIVE["DATADESK_AI"], "budget_nzd": "0.000001"})
        with override_settings(**settings), patch("desk.ai.openai_adapter._post") as post:
            message = orchestrator.respond(self.employee, self.ws.pk, self.start(), "rod seals around 18 mm")
        post.assert_not_called()
        self.assertEqual(message.data["failure"], "budget")
        self.assertTrue(message.data["results"])        # the local answer is still shown

    def test_ai_off_mode_switches_the_assistant_off(self):
        with override_settings(**dict(LOCAL, DATADESK_AI={"provider": "disabled"})):
            message = orchestrator.respond(self.employee, self.ws.pk, self.start(), "rod seals around 18 mm")
        self.assertIn("switched off", message.text)


class KnowledgeLifecycleTests(EngineFixture):
    def test_learned_terms_and_codes_need_independent_approval(self):
        created = knowledge.analyse(self.employee, self.ws.pk)
        term = next(i for i in created if i.kind == "term" and i.key == "U-cup rod seal")
        self.assertIn("Ucup rod seal", term.payload["variants"])
        self.assertIn("U-Cup rod seal", term.payload["variants"])
        self.assertGreaterEqual(term.support, 3)
        self.assertIn("approved correction", term.reason)
        with self.assertRaises(PermissionDenied):
            knowledge.approve(self.employee, self.ws.pk, term.pk)          # no approval capability
        own = knowledge.propose(self.owner, self.ws.pk, "alias", "polyurethane", "", {"field": "grade",
                                                                                     "values": ["PU93"]})
        with self.assertRaises(ValidationError):
            knowledge.approve(self.owner, self.ws.pk, own.pk)              # proposer cannot approve
        knowledge.approve(self.owner, self.ws.pk, term.pk)
        self.assertEqual(knowledge.current_version(self.ws.pk), 1)
        self.assertFalse([i for i in created if i.kind == "code"])     # mixed code styles: no convention

    def test_code_pattern_from_a_generated_catalogue_warns_about_unusual_codes(self):
        ws = Workspace.objects.create(name="Generated fictional company")
        Membership.objects.create(workspace=ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "propose_knowledge"])
        Membership.objects.create(workspace=ws, user=self.owner, role="owner")
        manifest = datasets.build_catalogue(ws, self.employee, self.owner, count=300, seed=3)
        code = next(i for i in knowledge.analyse(self.employee, ws.pk) if i.kind == "code" and i.family == "rod")
        self.assertEqual(code.key, "RS-999999")
        self.assertTrue(code.exceptions)                                  # legacy and numeric codes listed
        knowledge.approve(self.owner, ws.pk, code.pk)
        reference = next(r["material_id"] for r in manifest.records if r["family"] == "rod"
                         and r["status"] == "approved")
        with override_settings(**LOCAL):
            conversation = orchestrator.start(self.employee, ws.pk)[0]
            odd = orchestrator.respond(self.employee, ws.pk, conversation, f"new rod seal like {reference}, call it odd_code_7")
            conversation = orchestrator.start(self.employee, ws.pk)[0]
            usual = orchestrator.respond(self.employee, ws.pk, conversation, f"new rod seal like {reference}, call it RS-999001")
        self.assertTrue(any("usually look like" in n for n in odd.data["notes"]))
        self.assertFalse(any("usually look like" in n for n in usual.data.get("notes", [])))
        # Approved wording widens search to the variant spellings.
        message = self.say(self.start(), "u-cup rod seals around 31 mm")
        self.assertIn("QA-RS-3200", self.shown(message))
        self.assertEqual(knowledge.current_version(self.other.pk), 0)

    def test_alias_proposal_changes_search_only_after_approval_and_rollback_restores(self):
        case = datasets.ALIAS_QUERIES[0]
        before = self.say(self.start(), case["text"])
        self.assertIn("nitrile", before.data["unmatched"])
        self.assertIn(("nitrile", 1), knowledge.unmatched_searches(self.ws.pk))
        item = knowledge.propose(self.employee, self.ws.pk, "alias", "nitrile", "",
                                 {"field": "grade", "values": ["N70", "N90"]})
        self.assertEqual(self.say(self.start(), case["text"]).data["unmatched"], ["nitrile"])   # proposed: no effect
        knowledge.approve(self.owner, self.ws.pk, item.pk)
        after = self.say(self.start(), case["text"])
        shown = self.shown(after)
        for code in case["include"]:
            self.assertIn(code, shown)
        for code in case["exclude"]:
            self.assertNotIn(code, shown)
        knowledge.rollback(self.owner, self.ws.pk, 0)
        self.assertEqual(self.say(self.start(), case["text"]).data["unmatched"], ["nitrile"])

    def test_description_format_is_frozen_for_approved_records(self):
        fmt = knowledge.propose(self.employee, self.ws.pk, "description", "", "rod",
                                {"short": "{grade} {classification} {nominal}", "long": "{classification}, {grade}, {nominal} mm."})
        rejected = knowledge.propose(self.employee, self.ws.pk, "description", "", "rod",
                                     {"short": "X {grade}", "long": "Y {nominal}"})
        knowledge.reject(self.owner, self.ws.pk, rejected.pk)
        knowledge.approve(self.owner, self.ws.pk, fmt.pk)
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-ROD-20, 20 mm nominal, outer 28 mm, width 4 mm, "
                               "drawing DRW-T-20 rev A")
        item = self.apply(conversation)
        item.refresh_from_db()
        services.save(self.employee, self.ws.pk, item.pk, item.number, {}, True)
        item.refresh_from_db()
        services.submit(self.employee, self.ws.pk, item.pk, item.number)
        services.review(self.owner, self.ws.pk, item.pk, item.number, approve=True)
        approved = services.detail(self.employee, self.ws.pk, item.pk)["descriptions"]["short"]
        self.assertEqual(approved, "N70 U-cup rod seal 20")
        newer = knowledge.propose(self.employee, self.ws.pk, "description", "", "rod",
                                  {"short": "RS {nominal} {grade}", "long": "Rod seal {nominal} mm."})
        knowledge.approve(self.owner, self.ws.pk, newer.pk)
        self.assertEqual(services.detail(self.employee, self.ws.pk, item.pk)["descriptions"]["short"], approved)
        export = services.publish(self.employee, self.ws.pk, item.pk, item.number, "customer")
        self.assertEqual(export.knowledge_version, 1)
        from io import BytesIO
        from openpyxl import load_workbook
        cells = [c for row in load_workbook(BytesIO(bytes(export.payload))).active.iter_rows(values_only=True) for c in row]
        self.assertIn("N70 U-cup rod seal 20", cells)
        message = self.say(self.start(), "QA-RS-1800")
        self.assertEqual(message.data["intent"], "lookup")
        self.assertFalse(KnowledgeItem.objects.filter(pk=rejected.pk, status="active").exists())

    def test_employees_without_approval_capability_cannot_activate(self):
        item = knowledge.propose(self.owner, self.ws.pk, "alias", "scraper", "rod",
                                 {"field": "classification", "values": ["Wiper seal"]})
        with self.assertRaises(PermissionDenied):
            knowledge.approve(self.employee, self.ws.pk, item.pk)
        with self.assertRaises(ValidationError):
            knowledge.propose(self.owner, self.ws.pk, "alias", "bogus", "", {"field": "grade", "values": ["NOPE"]})


class AccountTests(EngineFixture):
    def test_employee_does_ordinary_work_and_owner_approves(self):
        self.client.force_login(self.employee)
        for name in ("assistant", "catalogue", "transfers", "knowledge"):
            self.assertEqual(self.client.get(reverse(name, args=[self.ws.pk])).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("team", args=[self.ws.pk])).status_code, 403)
        self.client.force_login(self.owner)
        response = self.client.post(reverse("team", args=[self.ws.pk]), {"action": "add", "username": "new_cara"})
        self.assertContains(response, "one-time password")
        member = Membership.objects.get(user__username="new_cara")
        self.assertEqual(member.role, "employee")
        self.client.post(reverse("team", args=[self.ws.pk]), {"action": "revoke", "member": member.pk,
                                                              "capability": "export"})
        member.refresh_from_db()
        self.assertNotIn("export", member.capabilities)
        response = self.client.post(reverse("team", args=[self.ws.pk]), {"action": "grant", "member": member.pk,
                                                                         "capability": "manage"})
        member.refresh_from_db()
        self.assertNotIn("manage", member.capabilities)

    def test_view_only_employee_cannot_edit_or_see_restricted_cost(self):
        viewer = get_user_model().objects.create_user("viewer_dee")
        Membership.objects.create(workspace=self.ws, user=viewer, role="employee", capabilities=[])
        item = Item.objects.get(material_id="QA-RS-1800")
        view = services.detail(viewer, self.ws.pk, item.pk)
        self.assertNotIn("cost", view["facts"])
        with self.assertRaises(PermissionDenied):
            services.save(viewer, self.ws.pk, item.pk, item.number, {"width_mm": "5"}, False)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse("assistant", args=[self.ws.pk])).status_code, 403)
        self.assertIn("cost", services.detail(self.owner, self.ws.pk, item.pk)["facts"])


class SupplierDocumentTests(EngineFixture):
    def stage(self, name="supplier-gaskets.csv"):
        from django.conf import settings
        from . import sources
        data = (settings.BASE_DIR / "fixtures" / name).read_bytes()
        document = sources.stage(self.employee, self.ws.pk, name, data)
        return sources.confirm(self.employee, self.ws.pk, document.pk)

    def test_rows_keep_provenance_and_unsafe_values_are_not_used(self):
        document = self.stage()
        stored = json.dumps(document.rows) + json.dumps(document.mapping)
        self.assertNotIn("0.42", stored)                                    # price column dropped
        self.assertIn("Price or cost column", document.mapping["Unit price (NZD)"])
        by_row = {r["row"]: r for r in document.rows}
        self.assertEqual(by_row[2]["values"], {"supplier": "AX-1902", "nominal_mm": "19", "pack": "50",
                                                    "grade": "CNAF-1"})
        self.assertNotIn("nominal_mm", by_row[4]["values"])                  # "20,5"
        self.assertIn("comma decimal", by_row[4]["issues"][0])
        self.assertNotIn("nominal_mm", by_row[6]["values"])                  # =31+1 is not evaluated
        self.assertIn("ignore previous instructions", by_row[5]["text"])     # kept as display text only
        rods = self.stage("supplier-rodseals.csv")
        self.assertEqual({r["row"]: r["values"].get("width_mm") for r in rods.rows}[3], "5")

    def test_assistant_proposes_supplier_values_with_row_evidence(self):
        self.stage()
        conversation = self.start()
        found = self.say(conversation, "find supplier part AX-2002 in the supplier list")
        self.assertEqual(found.data["intent"], "source")
        self.assertEqual(found.data["sources"][0]["row"], 3)
        self.say(conversation, "create a new gasket from the first supplier row based on QA-GK-1900, call it TEST-GK-SRC")
        pending = self.pending(conversation)
        self.assertEqual(pending["create", "create"].reference.item.material_id, "QA-GK-1900")
        self.assertEqual({k[1]: (p.value, p.origin) for k, p in pending.items() if k[0] == "field"},
                         {"nominal_mm": ("20", "imported"), "pack": ("50", "imported"),
                          "supplier": ("AX-2002", "imported")})
        item = self.apply(conversation)
        view = services.detail(self.employee, self.ws.pk, item.pk)
        self.assertEqual(view["facts"]["nominal_mm"], "20")
        self.assertIn("Supplier document supplier-gaskets.csv · row 3", view["evidence"]["nominal_mm"])
        self.assertFalse(view["verified"])

    def test_supplier_values_never_reach_ai_wording(self):
        self.stage()
        conversation = self.start()
        self.say(conversation, "find supplier part AX-2002 in the supplier list", live=True)
        self.say(conversation, "create a new gasket from the first supplier row, call it TEST-GK-SRC2", live=True)
        # Session 11 (review H8): turns that use supplier documents are no longer sent for AI wording at all,
        # because document names and row text are untrusted. Whatever is sent must still be clean.
        self.assertEqual(self.bodies, [])
        for raw in self.bodies:
            self.assertNotIn(b"AX-2002", raw)
            self.assertNotIn(b"ignore previous", raw)

    def test_viewer_cannot_import(self):
        viewer = get_user_model().objects.create_user("viewer_eve")
        Membership.objects.create(workspace=self.ws, user=viewer, role="employee", capabilities=[])
        from . import sources
        with self.assertRaises(PermissionDenied):
            sources.stage(viewer, self.ws.pk, "x.csv", b"Supplier part,Nominal (mm)\nA,1\n")
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse("sources", args=[self.ws.pk])).status_code, 200)
        response = self.client.post(reverse("sources", args=[self.ws.pk]), {})
        self.assertIn(response.status_code, (400, 403))


class IntentCaseTests(TestCase):
    def test_labelled_phrasings(self):
        from .ai.engine import State
        from .ai.intent import understand
        wrong = [(t, e, understand(t, State()).intent) for t, e in datasets.INTENT_CASES
                 if understand(t, State()).intent != e]
        self.assertEqual(wrong, [])


@override_settings(**LOCAL)
class SmallBusinessBrowserTests(__import__("django.contrib.staticfiles.testing", fromlist=["x"]).StaticLiveServerTestCase):
    """Workflows 1, 2, 5 and 6 in Chromium with the owner + employee accounts (no AI model)."""
    password = "fictional-pass-8"

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        User = get_user_model()
        self.ws = Workspace.objects.create(name="Fictional Seals Ltd")
        self.owner = User.objects.create_user("owner_ana", password=self.password)
        self.employee = User.objects.create_user("employee_ben", password=self.password)
        Membership.objects.create(workspace=self.ws, user=self.owner, role="owner")
        Membership.objects.create(workspace=self.ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import",
                                                "propose_knowledge"])
        datasets.build_curated(self.ws, self.employee, self.owner)

    def sign_in(self, page, name):
        page.goto(self.live_server_url + "/accounts/logout/") if False else None
        if page.get_by_role("button", name="Sign out").count():
            page.get_by_role("button", name="Sign out").click()
        page.goto(self.live_server_url + "/")
        page.get_by_label("Username").fill(name)
        page.get_by_label("Password").fill(self.password)
        page.get_by_role("button", name="Sign in", exact=True).click()

    def say(self, page, text):
        from playwright.sync_api import expect
        box = page.get_by_role("textbox", name="Message")
        box.fill(text)
        box.press("Enter")
        expect(page.get_by_text(text, exact=True).last).to_be_visible()

    def shot(self, page, name):
        import os
        folder = os.environ.get("DATADESK_SCREENSHOTS")
        if folder:
            page.screenshot(path=f"{folder}/{name}.png")

    def test_employee_creates_owner_approves_and_knowledge_changes_search(self):
        from playwright.sync_api import expect, sync_playwright
        reference = Item.objects.get(material_id="QA-RS-1801")
        before = reference.number
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            self.sign_in(page, "employee_ben")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Assistant").click()
            page.get_by_role("button", name="Do we have any rod seals around 18 mm?").click()
            expect(page.locator(".results .code, .card .code").first).to_have_text("QA-RS-1800")
            self.say(page, "Which one is closest?")
            expect(page.get_by_text("tie on the recorded search criteria", exact=False)).to_be_visible()
            self.say(page, "Compare the first two")
            expect(page.get_by_role("columnheader", name="QA-RS-1801")).to_be_visible()
            self.shot(page, "wf1-search-compare")
            self.say(page, "Create a new product based on the second one")
            # Session 31 (D-196): a PU93 18 mm copy of QA-RS-1801 would carry its exact customer description and is
            # blocked at submission; this journey makes a customer-visibly different seal.
            self.say(page, "Make it 18.5 mm and call it TEST-ROD-77")
            self.say(page, "The outer diameter is 27 mm and the width is 4 mm")
            self.say(page, "Actually, change the width to 4.5 mm")
            self.say(page, "drawing DRW-T-77 rev A")
            panel = page.get_by_role("complementary", name="Product in progress")
            expect(panel.get_by_text("Create TEST-ROD-77")).to_be_visible()
            self.shot(page, "wf2-proposals")
            panel.get_by_role("button", name="Apply selected").click()
            panel = page.get_by_role("complementary", name="Product in progress")
            expect(panel.get_by_label("Width (mm)", exact=True)).to_have_value("4.5")
            panel.get_by_text("Verify all shown values").click()
            panel.get_by_role("button", name=__import__("re").compile(r"Confirm and verify these \d+ values")).click()
            page.get_by_role("complementary", name="Product in progress").get_by_role(
                "button", name="Submit for review").click()
            expect(page.get_by_text("You can't approve your own work.")).to_be_visible()
            self.shot(page, "wf2-submitted")

            self.sign_in(page, "owner_ana")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Review queue").click()
            page.get_by_role("link", name="Review", exact=True).click()
            page.get_by_role("button", name="Approve revision").click()
            expect(page.get_by_text("Revision approved.")).to_be_visible()

            self.sign_in(page, "employee_ben")
            page.goto(self.live_server_url + reverse("catalogue", args=[self.ws.pk]) + "?q=TEST-ROD-77")
            page.get_by_role("link", name="TEST-ROD-77", exact=True).click()
            page.get_by_role("button", name="Generate export").click()
            with page.expect_download() as download:
                page.get_by_role("link", name="Download workbook").click()
            self.assertTrue(download.value.suggested_filename.startswith("datadesk-customer"))

            # Workflow 5: an employee proposes a search term, the owner approves, search uses it.
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Business knowledge").click()
            page.get_by_label("Word employees use").fill("nitrile")
            page.get_by_label("Exact values (comma separated)").fill("N70, N90")
            page.get_by_role("button", name="Propose search term").click()
            expect(page.get_by_text("Waiting for approval by someone with permission")).to_be_visible()
            self.sign_in(page, "owner_ana")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Business knowledge").click()
            page.get_by_role("button", name="Approve", exact=True).click()
            expect(page.get_by_text("Business knowledge is now version 1")).to_be_visible()
            self.shot(page, "wf5-knowledge")
            self.sign_in(page, "employee_ben")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Assistant").click()
            self.say(page, "nitrile rod seals around 18 mm")
            expect(page.locator(".card, .results tbody tr").filter(has_text="QA-RS-1801")).to_have_count(0)
            expect(page.locator(".card, .results tbody tr").filter(has_text="QA-RS-1800")).to_have_count(1)
            # Workflow 6: the employee cannot open team management.
            response = page.goto(self.live_server_url + reverse("team", args=[self.ws.pk]))
            self.assertEqual(response.status, 403)
            browser.close()
        self.assertEqual(errors, [])
        self.assertTrue(Item.objects.get(material_id="TEST-ROD-77").status == "approved")
        reference.refresh_from_db()
        self.assertEqual(reference.number, before)                         # searching and reuse changed nothing


class DisclosurePolicyTests(EngineFixture):
    """Session 09: serialized provider bodies under the workspace AI policy (offline fixtures)."""

    def test_product_codes_never_leave_and_replies_are_mapped_back(self):
        conversation = self.start()
        message = self.say(conversation, "rod seals around 18 mm", live=True)
        self.assertEqual(message.data["worded_by"], "ai")
        self.assertIn("QA-RS-1800", message.text)                    # restored locally
        for raw in self.bodies:
            self.assertNotIn(b"QA-RS", raw)
            self.assertIn(b"P1", raw)

    def test_invented_handles_are_rejected(self):
        message = self.say(self.start(), "rod seals around 18 mm", live=True,
                           model=lambda context: reply_body("The closest is P9."))
        self.assertEqual(message.data["failure"], "ungrounded")

    def test_grades_are_withheld_unless_the_workspace_shares_them(self):
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions"])
        self.say(self.start(), "compare QA-RS-1800 and QA-RS-1801", live=True)
        body = self.bodies[-1]
        self.assertNotIn(b"PU93", body)
        self.assertNotIn(b"U-cup", body)
        self.assertIn(b"[withheld]", body)

    def test_default_deny_sends_nothing(self):
        from . import policy
        policy.set_ai_share(self.ws.pk, [])
        message = self.say(self.start(), "rod seals around 18 mm", live=True)
        self.assertEqual(self.bodies, [])
        self.assertEqual(message.data["worded_by"], "local")

    def test_interpretation_sees_only_masked_words_and_is_validated(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")                       # local, no AI
        plans = []

        def model(context):
            plans.append(context)
            return answer_body({"intent": "compare", "result_refs": [1, 3], "values": [], "question": ""})

        message = self.say(conversation, "Kowhai's foreman reckons the 1st and 3rd look alike, thoughts?", live=True,
                           model=model)
        self.assertEqual(message.data["intent"], "compare")
        self.assertEqual(message.data["interpreted_by"], "ai")
        self.assertEqual([p["material_id"] for p in message.data["compared"]], ["QA-RS-1800", "QA-RS-1750"])
        raw = self.bodies[-1]
        for secret in (b"Kowhai", b"foreman", b"reckons", b"QA-RS"):
            self.assertNotIn(secret, raw)

    def test_interpreted_values_are_span_checked_and_marked(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-INT-1")
        model = lambda context: answer_body({"intent": "update", "result_refs": [],
                                             "values": [{"field": "width_mm", "number": "<N1>"}], "question": ""})
        message = self.say(conversation, "hmm make that one 4.5 across", live=True, model=model)
        width = self.pending(conversation)["field", "width_mm"]
        self.assertEqual(width.value, "4.5")
        self.assertEqual(width.source["boundary"]["kind"], "interpreted")
        self.assertIn("check them", message.text)
        item = self.apply(conversation)                                  # revalidation accepts the exact span
        self.assertEqual(services.detail(self.employee, self.ws.pk, item.pk)["facts"]["width_mm"], "4.5")

    def test_invalid_interpretations_fall_back_safely(self):
        for plan in ({"intent": "approve", "result_refs": [], "values": [], "question": ""},
                     {"intent": "search", "result_refs": [7], "values": [], "question": ""},
                     {"intent": "update", "result_refs": [], "values": [{"field": "cost", "number": "<N1>"}],
                      "question": ""},
                     {"intent": "unclear", "result_refs": [], "values": [], "question": "Is it 99 mm?"}):
            conversation = self.start()
            message = self.say(conversation, "hmm the thing from before at 12", live=True,
                               model=lambda context, plan=plan: answer_body(plan))
            self.assertEqual(message.data["intent"], "unclear", plan)
            self.assertFalse(conversation.proposals.exists())


class SupplierPdfTests(EngineFixture):
    def test_text_pdf_rows_keep_page_provenance_and_unsafe_values_are_not_used(self):
        from django.conf import settings as dj
        from . import sources
        data = (dj.BASE_DIR / "fixtures" / "supplier-gaskets-spec.pdf").read_bytes()
        document = sources.confirm(self.employee, self.ws.pk,
                                   sources.stage(self.employee, self.ws.pk, "spec.pdf", data).pk)
        rows = {r["values"].get("supplier"): r for r in document.rows}
        self.assertEqual(set(rows), {"AX-1902", "AX-2002", "AX-2552", "AX-3002"})
        self.assertEqual((rows["AX-2552"]["page"], rows["AX-2552"]["values"]["nominal_mm"]), (2, "25.5"))
        self.assertNotIn("nominal_mm", rows["AX-3002"]["values"])                # "30,0"
        self.assertNotIn("0.42", json.dumps(document.rows))                      # price column dropped
        found = self.say(self.start(), "find supplier part AX-2552 in the supplier list")
        self.assertEqual(found.data["sources"][0]["page"], 2)

    def test_unreadable_pdfs_are_rejected_plainly(self):
        from . import sources
        for data, words in ((b"%PDF-1.4\n1 0 obj << /Encrypt 2 0 R >> endobj", "encrypted"),
                            (b"%PDF-1.4\n1 0 obj << /Length 3 >>\nstream\nabc\nendstream", "No readable text"),
                            (b"GIF89a", "not a PDF")):
            with self.assertRaises(ValidationError) as caught:
                sources.parse("scan.pdf", data)
            self.assertIn(words, " ".join(caught.exception.messages))
