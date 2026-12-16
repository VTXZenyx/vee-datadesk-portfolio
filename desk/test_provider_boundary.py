"""Integration tests at the serialized provider boundary."""
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier, Event
from time import monotonic

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from . import services
from .ai import orchestrator, proposals
from .ai.disclosure import DisclosureProfile
from .ai.transport import FakeTransport, RetryableTransportError
from .models import AIProviderAttempt, AIProviderBudget, Conversation, Item, Membership, Workspace
from .test_access import CanaryWorkspace, RESTRICTED

ROD = "Create a manufactured rod seal similar to 000073; identifier: 000081; nominal diameter: 18 mm"
ROD_MORE = "outer diameter: 28 mm; width: 5 mm"
GASKET = "Create a purchased gasket similar to Δ-GK-000000000000000000047; identifier: GK-NEW; nominal diameter: 19 mm; pack: 12"
USAGE = {"input_tokens": 20, "output_tokens": 10}
BUDGET = Decimal("1")
PUBLIC_TEXT = frozenset((("classification", "Seal"), ("grade", "P-7"),
                         ("classification", "Gasket"), ("grade", "G-9")))


def answer(payload, *, create=None, fields=(), questions=(), reply="Please review the draft."):
    return {"usage": USAGE, "answer": {"target": payload["target"]["id"], "reply": reply,
                                     "create": create, "fields": list(fields), "questions": list(questions)}}


def tool(payload, name, **arguments):
    return {"usage": USAGE, "tool_calls": [{"id": f"c{len(payload['results']) + 1}",
                                           "name": name, "arguments": arguments}]}


def supplied(payload, field):
    claim = payload["request"]["claims"][field]
    return {"field": field, "value": claim["value"], "evidence": {"claim": claim["id"]}}


class ProviderBoundaryTests(CanaryWorkspace):
    def run_turn(self, text, handler, *, conv=None, messages=None, profile=None, role="steward", **config):
        transport = FakeTransport(handler)
        self.wire = transport
        user = self.users[role]
        conv = conv or orchestrator.start(user, self.ws.pk)[0]
        profile = profile if profile is not None else DisclosureProfile(
            messages=frozenset([text] if messages is None else messages),
            approved=frozenset([(str(self.rod.pk), self.rod_rev.number),
                                (str(self.gasket.pk), self.gasket_rev.number)]),
            public_text=PUBLIC_TEXT,
        )
        with override_settings(DATADESK_AI={"provider": "structured", "budget_nzd": BUDGET, **config},
                               DATADESK_AI_DISCLOSURE={self.ws.pk: profile},
                               DATADESK_AI_FAKE_TRANSPORT=transport):
            reply = orchestrator.respond(user, self.ws.pk, conv, text)
        return conv, reply

    def accept(self, conv):
        with override_settings(DATADESK_AI_DISCLOSURE={self.ws.pk: self.profile}):
            proposals.decide(self.users["steward"], self.ws.pk, conv,
                             list(conv.proposals.filter(status="pending").values_list("pk", flat=True)))
        conv.refresh_from_db()
        return conv.item.revisions.get(number=conv.item.number)

    def create_script(self, family, physical_fields, question):
        def script(p):
            results = p["results"]
            if not results:
                return tool(p, "search_products", material_id=p["request"]["claims"]["reference"]["value"])
            if len(results) == 1:
                return tool(p, "get_product", result_id=results[0]["id"])
            if len(results) == 2:
                return tool(p, "get_family_schema", family=family)
            self.assertEqual(results[1]["data"]["family"], family)
            self.assertIn(question, results[2]["data"]["required"])
            return answer(p, create={"material_id": p["request"]["claims"]["material_id"]["value"],
                                      "family": family, "reference": results[1]["id"]},
                          fields=[supplied(p, field) for field in physical_fields], questions=[question])
        return script

    def test_both_families_from_wire_to_separate_manual_verification(self):
        self.profile = DisclosureProfile(
            messages=frozenset([ROD, ROD_MORE, GASKET]),
            approved=frozenset([(str(self.rod.pk), self.rod_rev.number),
                                (str(self.gasket.pk), self.gasket_rev.number)]),
            public_text=PUBLIC_TEXT,
        )
        for text, family, fields, hidden, expected in (
            (ROD, "rod", ("nominal_mm",), "drawing", ("Seal", "P-7", "18")),
            (GASKET, "gasket", ("nominal_mm", "pack"), "supplier", ("Gasket", "G-9", "19")),
        ):
            with self.subTest(family=family):
                conv, reply = self.run_turn(text, self.create_script(family, fields, hidden), profile=self.profile)
                self.assertNotIn("product form works", reply.text)
                self.assertIn(services.TERMS[hidden], reply.text)
                for payload in self.wire.requests:
                    self.assertClean(payload, "serialized provider request")
                self.assertIn(expected[1].encode(), self.wire.requests[-1])
                self.assertFalse(Item.objects.filter(material_id__in=["000081" if family == "rod" else "GK-NEW"]).exists())
                head = self.accept(conv)
                self.assertEqual(tuple(head.facts[k] for k in ("classification", "grade", "nominal_mm")), expected)
                self.assertFalse(head.verified)
                self.assertEqual(head.evidence["nominal_mm"]["assistant_evidence"]["kind"], "employee")
                self.assertEqual(head.evidence["grade"]["source"], "approved reference")
                source = head.evidence["grade"]["assistant_evidence"]
                self.assertEqual(source["result"], json.loads(self.wire.requests[-1])["results"][1]["id"])
                self.assertEqual((source["field"], source["value"]), ("grade", expected[1]))
                self.assertNotIn(hidden, head.facts)

                if family == "rod":
                    def follow(p):
                        if not p["results"]:
                            return tool(p, "get_draft_issues", target=p["target"]["id"])
                        return answer(p, fields=[supplied(p, "outer_mm"), supplied(p, "width_mm")])
                    conv, reply = self.run_turn(ROD_MORE, follow, conv=conv, profile=self.profile)
                    self.assertIn(ROD.encode(), self.wire.requests[0])
                    head = self.accept(conv)
                    self.assertEqual((head.facts["outer_mm"], head.facts["width_mm"]), ("28", "5"))
                    final = {"drawing": "FICT-LOCAL-01", "drawing_rev": "A"}
                else:
                    self.assertEqual(head.facts["pack"], "12")
                    final = {"supplier": "FICT-LOCAL-02"}
                with self.assertRaises(ValidationError):
                    services.submit(self.users["steward"], self.ws.pk, conv.item_id, head.number)
                verified = services.save(self.users["steward"], self.ws.pk, conv.item_id, head.number, final, True)
                self.assertTrue(verified.verified)
                services.submit(self.users["steward"], self.ws.pk, conv.item_id, verified.number)

    def test_disclosure_is_default_deny_for_current_text_and_history(self):
        canaries = ("CANARY-REQUEST-691", "CANARY-HISTORY-217", "CANARY-ASSISTANT-473")
        conv = orchestrator.start(self.users["steward"], self.ws.pk)[0]
        conv.messages.create(author="employee", text=canaries[1])
        conv.messages.create(author="assistant", text=canaries[2])
        _, reply = self.run_turn(canaries[0], lambda p: answer(p), conv=conv, messages=[ROD])
        self.assertEqual(self.wire.requests, [])
        self.assertIn("product form", reply.text)
        _, reply = self.run_turn(ROD, lambda p: answer(p), conv=conv)
        self.assertIn(ROD.encode(), self.wire.requests[0])
        for marker in canaries:
            self.assertNotIn(marker.encode(), self.wire.requests[0])

    def test_forged_values_targets_scope_and_malformed_outputs_fail_closed(self):
        def changed(p, field, **updates):
            return answer(p, fields=[{**supplied(p, field), **updates}])
        cases = (
            lambda p: changed(p, "width_mm", value="8"),
            lambda p: changed(p, "width_mm", evidence={"claim": "invented"}),
            lambda p: changed(p, "width_mm", evidence={"result": "invented"}),
            lambda p: {**answer(p), "workspace": self.foreign_ws.pk},
            lambda p: {**answer(p), "answer": {**answer(p)["answer"], "target": "different"}},
            lambda p: tool(p, "approve_revision"),
            lambda p: tool(p, "get_draft_issues", target=p["target"]["id"], workspace=self.foreign_ws.pk),
            lambda p: b'{"malformed":',
            lambda p: answer(p, fields=[supplied(p, "width_mm")] * 2),
        )
        item = services.create(self.users["steward"], self.ws.pk, "TEST-BOUND", "rod")
        for response in cases:
            with self.subTest(response=response):
                conv = orchestrator.start(self.users["steward"], self.ws.pk, item.pk)[0]
                _, reply = self.run_turn("width: 5 mm", response, conv=conv)
                self.assertIn("product form", reply.text)
                self.assertFalse(conv.proposals.exists())

    def test_ambiguous_or_non_mm_text_is_not_actionable(self):
        item = services.create(self.users["steward"], self.ws.pk, "AMBIG", "rod")
        for text in ("width: 4,5 mm", "width: 2 cm", "width: 5 mm; width: 7 mm", "not width: 5 mm"):
            with self.subTest(text=text):
                conv = orchestrator.start(self.users["steward"], self.ws.pk, item.pk)[0]
                def script(p):
                    return answer(p, fields=[{"field": "width_mm", "value": "5", "evidence": {"claim": "width_mm"}}])
                _, reply = self.run_turn(text, script, conv=conv)
                self.assertEqual(json.loads(self.wire.requests[0])["request"]["claims"], {})
                self.assertIn("product form", reply.text)
                self.assertFalse(conv.proposals.exists())

    def test_budget_timeout_retry_and_invalid_usage(self):
        secret = "TRANSPORT-DIAGNOSTIC-CANARY-399"
        def failing(p):
            raise RetryableTransportError(secret)
        for handler, config, expected in (
            (failing, {"budget_nzd": Decimal("0")}, []),
            (failing, {"budget_nzd": Decimal("0.06")}, ["uncertain"]),
            (failing, {"max_retries": 1}, ["uncertain", "uncertain"]),
            (lambda p: {**answer(p), "usage": {"input_tokens": -1, "output_tokens": 0}}, {}, ["uncertain"]),
        ):
            with self.subTest(config=config):
                with self.assertNoLogs("desk.ai", level="DEBUG"):
                    conv, reply = self.run_turn(ROD, handler, **config)
                attempts = AIProviderAttempt.objects.filter(turn__message__conversation=conv)
                self.assertEqual(list(attempts.order_by("pk").values_list("state", flat=True)), expected)
                self.assertEqual(len(self.wire.requests), len(expected))
                self.assertNotIn(secret, reply.text)
                self.assertIn("product form", reply.text)

    def test_approved_evidence_must_match_value_family_policy_and_latest_release(self):
        request = "reference: 000073"
        item = services.create(self.users["steward"], self.ws.pk, "BOUND-REUSE", "rod")
        self.profile = DisclosureProfile(messages=frozenset([request]),
                                         approved=frozenset([(str(self.rod.pk), self.rod_rev.number)]),
                                         public_text=PUBLIC_TEXT)

        def reuse(field, value):
            def script(p):
                if not p["results"]:
                    return tool(p, "search_products", material_id="000073")
                if len(p["results"]) == 1:
                    return tool(p, "get_product", result_id=p["results"][0]["id"])
                return answer(p, fields=[{"field": field, "value": value,
                                          "evidence": {"result": p["results"][1]["id"]}}])
            return script

        for field, value in (("grade", "INVENTED"), ("drawing", "CANARY-DRAW-5512")):
            conv = orchestrator.start(self.users["steward"], self.ws.pk, item.pk)[0]
            self.run_turn(request, reuse(field, value), conv=conv, profile=self.profile)
            self.assertFalse(conv.proposals.exists())

        gasket = services.create(self.users["steward"], self.ws.pk, "WRONG-FAMILY", "gasket")
        other_conv = orchestrator.start(self.users["steward"], self.ws.pk, gasket.pk)[0]
        self.run_turn(request, reuse("grade", "P-7"), conv=other_conv, profile=self.profile)
        self.assertFalse(other_conv.proposals.exists())

        conv = orchestrator.start(self.users["steward"], self.ws.pk, item.pk)[0]
        self.run_turn(request, reuse("grade", "P-7"), conv=conv, profile=self.profile)
        pending = conv.proposals.get(status="pending")
        self.assertEqual(pending.source["boundary"]["revision"], self.rod_rev.number)
        self.assertEqual(pending.source["boundary"]["value"], "P-7")
        user = self.users["steward"]
        changed = services.save(user, self.ws.pk, self.rod.pk, self.rod_rev.number, {"width_mm": "5.0"}, True)
        services.submit(user, self.ws.pk, self.rod.pk, changed.number)
        services.review(self.users["reviewer"], self.ws.pk, self.rod.pk, changed.number, True)
        with self.assertRaisesMessage(ValidationError, "evidence is no longer available"):
            self.accept(conv)
        self.assertEqual(item.revisions.count(), 1)

    def test_foreign_policy_pin_and_unapproved_public_text_do_not_disclose(self):
        request = "reference: 000073"
        for approved, texts in (
            (frozenset(), PUBLIC_TEXT),
            (frozenset([(str(self.rod.pk), self.rod_rev.number)]), frozenset()),
        ):
            profile = DisclosureProfile(messages=frozenset([request]), approved=approved, public_text=texts)
            ws = self.foreign_ws if not approved else self.ws
            user = self.foreign if not approved else self.users["steward"]
            # Even a mistaken explicit pin in the other workspace cannot widen local access.
            if not approved:
                profile = DisclosureProfile(messages=profile.messages, public_text=PUBLIC_TEXT,
                                            approved=frozenset([(str(self.rod.pk), self.rod_rev.number)]))
            conv = orchestrator.start(user, ws.pk)[0]

            def script(p):
                if not p["results"]:
                    return tool(p, "search_products", material_id="000073")
                return tool(p, "get_product", result_id=p["results"][0]["id"])

            fake = FakeTransport(script)
            with override_settings(DATADESK_AI={"provider": "structured", "budget_nzd": BUDGET},
                                   DATADESK_AI_DISCLOSURE={ws.pk: profile}, DATADESK_AI_FAKE_TRANSPORT=fake):
                reply = orchestrator.respond(user, ws.pk, conv, request)
            self.assertEqual(json.loads(fake.requests[1])["results"][0]["data"], {"found": False})
            self.assertIn("product form", reply.text)
            self.assertFalse(conv.proposals.exists())

    def test_imports_expose_pinned_row_and_value_but_cannot_create_facts(self):
        from .contract import HEADERS
        from .workbook import write_workbook

        user = self.users["steward"]
        source = write_workbook([{"material_id": "IMPORT-BOUND", "family": "gasket", "pack": "10",
                                  "nominal_mm": "19", "notes": "CANARY-IMPORT-650",
                                  "supplier": "CANARY-IMPORT-SUPPLIER-663"}], HEADERS)
        batch = services.stage(user, self.ws.pk, source)
        services.confirm(user, self.ws.pk, batch.pk)
        item = Item.objects.get(material_id="IMPORT-BOUND")
        conv = orchestrator.start(user, self.ws.pk, item.pk)[0]
        request = "What was imported into this draft?"
        profile = DisclosureProfile(messages=frozenset([request]), imported=frozenset([(str(item.pk), item.number)]))

        def script(p):
            if not p["results"]:
                return tool(p, "get_authorized_import_facts", target=p["target"]["id"])
            return answer(p, fields=[{"field": "pack", "value": "10",
                                      "evidence": {"result": p["results"][0]["id"]}}])

        _, reply = self.run_turn(request, script, conv=conv, profile=profile)
        wire = self.wire.requests[1]
        data = json.loads(wire)["results"][0]["data"]
        self.assertEqual(data, {"revision": item.number, "read_only": True, "facts": [
            {"field": "nominal_mm", "value": "19", "row": 2, "batch": str(batch.pk)},
            {"field": "pack", "value": "10", "row": 2, "batch": str(batch.pk)},
        ]})
        self.assertNotIn(b"CANARY-IMPORT", wire)
        self.assertIn("product form", reply.text)
        self.assertFalse(conv.proposals.exists())

    def test_http_entry_point_rejects_live_and_missing_policy_then_uses_fake(self):
        user = self.users["steward"]
        self.client.force_login(user)
        url = reverse("assistant", args=[self.ws.pk])
        fake = FakeTransport(lambda p: answer(p))
        for provider, policies in (("live", {}), ("structured", {}), ("structured", {self.ws.pk: {}})):
            with override_settings(DATADESK_AI={"provider": provider, "budget_nzd": BUDGET},
                                   DATADESK_AI_DISCLOSURE=policies, DATADESK_AI_FAKE_TRANSPORT=fake):
                response = self.client.post(url, {"text": ROD}, follow=True)
            self.assertContains(response, "product form")
        self.assertEqual(fake.requests, [])
        with override_settings(DATADESK_AI={"provider": "structured", "budget_nzd": BUDGET},
                               DATADESK_AI_DISCLOSURE={self.ws.pk: DisclosureProfile(frozenset([ROD]))},
                               DATADESK_AI_FAKE_TRANSPORT=fake):
            response = self.client.post(url, {"text": ROD}, follow=True)
        self.assertContains(response, "Please review the draft.")
        self.assertEqual(len(fake.requests), 1)
        attempt = AIProviderAttempt.objects.get()
        self.assertEqual((attempt.state, attempt.settled, attempt.pricing_version),
                         ("settled", 600, "synthetic-nzd-v1"))
        self.assertGreater(attempt.reserved, attempt.settled)
        self.assertEqual(attempt.request_id.hex, json.loads(fake.requests[0])["attempt_id"])

    def test_execution_limits_and_transport_timeout(self):
        for overrides, script, expected in (
            ({"max_tool_rounds": 0}, lambda p: tool(p, "get_family_schema", family="rod"), 1),
            ({"max_tool_calls": 0}, lambda p: tool(p, "get_family_schema", family="rod"), 1),
            ({"max_payload_bytes": 64}, lambda p: answer(p), 0),
            ({"max_response_bytes": 64}, lambda p: answer(p), 1),
        ):
            with self.subTest(overrides=overrides):
                conv, reply = self.run_turn(ROD, script, **overrides)
                self.assertEqual(len(self.wire.requests), expected)
                self.assertIn("product form", reply.text)
                self.assertFalse(conv.proposals.exists())

        started, release, finished = Event(), Event(), Event()

        def blocking(p):
            started.set()
            try:
                release.wait(timeout=4)
                return answer(p)
            finally:
                finished.set()

        try:
            began = monotonic()
            conv, reply = self.run_turn(ROD, blocking, timeout_seconds=0.2)
            self.assertLess(monotonic() - began, 2)
            self.assertTrue(started.is_set())
            self.assertFalse(finished.is_set())
            self.assertIn("ran out of time", reply.text)
            self.assertEqual(AIProviderAttempt.objects.get(turn__message__conversation=conv).state, "uncertain")
            self.assertFalse(conv.proposals.exists())
        finally:
            release.set()
            finished.wait(timeout=2)


class ProviderConcurrencyTests(TransactionTestCase):
    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        self.ws = Workspace.objects.create(name="Wire concurrency")
        self.users = [get_user_model().objects.create_user(f"edit-{i}") for i in range(2)]
        for user in self.users:
            Membership.objects.create(workspace=self.ws, user=user, role="operator")

    def race(self, budget, slots, expected):
        request = "width: 5 mm"
        gate = Barrier(2)
        started, release, blocked = Event(), Event(), Event()

        def handler(payload):
            started.set()
            release.wait(timeout=6)
            return answer(payload)

        fake = FakeTransport(handler)
        convs = [orchestrator.start(u, self.ws.pk)[0] for u in self.users]

        def worker(user, conversation_id):
            try:
                gate.wait(timeout=5)
                conv = Conversation.objects.get(pk=conversation_id)
                reply = orchestrator.respond(user, self.ws.pk, conv, request).text
                if expected in reply:
                    blocked.set()
                return reply
            finally:
                connections.close_all()

        with override_settings(DATADESK_AI={"provider": "structured", "budget_nzd": budget,
                                           "max_concurrent": slots, "timeout_seconds": 8},
                               DATADESK_AI_DISCLOSURE={self.ws.pk: DisclosureProfile(frozenset([request]))},
                               DATADESK_AI_FAKE_TRANSPORT=fake), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker, user, conv.pk) for user, conv in zip(self.users, convs)]
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertTrue(blocked.wait(timeout=5))
                self.assertEqual(len(fake.requests), 1)
                self.assertEqual(AIProviderAttempt.objects.get().state, "reserved")
            finally:
                release.set()
            replies = [f.result(timeout=5) for f in futures]
        self.assertEqual(sum(expected in reply for reply in replies), 1)
        self.assertEqual(sum("Please review" in reply for reply in replies), 1)
        self.assertEqual(AIProviderAttempt.objects.get().settled, 600)

    def test_concurrent_postgresql_reservations_cannot_spend_the_same_headroom(self):
        self.race(Decimal("0.06"), slots=2, expected="spending limit")

    def test_concurrent_postgresql_admission_blocks_a_second_active_turn(self):
        self.race(BUDGET, slots=1, expected="assistant is busy")

    def test_edit_on_another_connection_during_transport_discards_stale_answer(self):
        request = "width: 5 mm"
        item = services.create(self.users[0], self.ws.pk, "CONCURRENT-DRAFT", "rod")
        conv = orchestrator.start(self.users[0], self.ws.pk, item.pk)[0]

        def handler(payload):
            try:
                services.save(self.users[1], self.ws.pk, item.pk, 1, {"width_mm": "8"}, False)
                return answer(payload, fields=[supplied(payload, "width_mm")])
            finally:
                connections.close_all()

        with override_settings(DATADESK_AI={"provider": "structured", "budget_nzd": BUDGET},
                               DATADESK_AI_DISCLOSURE={self.ws.pk: DisclosureProfile(frozenset([request]))},
                               DATADESK_AI_FAKE_TRANSPORT=FakeTransport(handler)):
            reply = orchestrator.respond(self.users[0], self.ws.pk, conv, request)
        self.assertIn("draft changed", reply.text)
        self.assertFalse(conv.proposals.exists())
        self.assertEqual(item.revisions.get(number=2).facts["width_mm"], "8")
