"""Responses API fixtures at the serialized HTTP boundary. Tests cannot dispatch to OpenAI."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from . import services
from .ai import orchestrator, proposals
from .ai.openai_adapter import FRAMING_TOKENS, MODEL
from .models import AIProviderAttempt, AIProviderBudget
from .test_access import CanaryWorkspace
from .test_provider_boundary import GASKET, PUBLIC_TEXT, ROD
from .ai.disclosure import DisclosureProfile

PRICE = json.dumps({
    "model": MODEL, "version": "fixture-v1", "input_usd": "0.75", "cached_usd": "0.075",
    "output_usd": "4.50", "nzd_per_usd": "2.0",
})
USAGE = {"input_tokens": 300, "output_tokens": 60, "total_tokens": 360,
         "input_tokens_details": {"cached_tokens": 80}, "output_tokens_details": {"reasoning_tokens": 10}}


def response(*items, status="completed", usage=USAGE):
    return 200, json.dumps({"id": "resp_synthetic", "object": "response", "status": status,
                            "model": MODEL, "service_tier": "default", "output": items, "usage": usage}).encode()


def call(name, call_id, **arguments):
    return {"type": "function_call", "id": "fc_fixture", "status": "completed", "call_id": call_id,
            "name": name, "arguments": json.dumps(arguments)}


def message(payload):
    return {"type": "message", "role": "assistant", "status": "completed", "content": [
        {"type": "output_text", "text": json.dumps(payload), "annotations": []},
    ]}


def answer(context, *, create=None, fields=(), questions=()):
    return message({"target": context["target"]["id"], "reply": "Please review the suggested information.",
                    "create": create, "fields": list(fields), "questions": list(questions)})


class OpenAIAdapterTests(CanaryWorkspace):
    def config(self, text, **overrides):
        self.profile = DisclosureProfile(
            frozenset([text]), frozenset([(str(self.rod.pk), self.rod_rev.number),
                                        (str(self.gasket.pk), self.gasket_rev.number)]), public_text=PUBLIC_TEXT,
        )
        base = {
            "DATADESK_AI": {"provider": "openai", "model": MODEL, "budget_nzd": "1", "max_retries": 0},
            "DATADESK_OPENAI_ENABLED": True, "DATADESK_OPENAI_NETWORK": False,
            "DATADESK_OPENAI_KEY": "fixture-secret-canary-OPENAI",
            "DATADESK_OPENAI_PRICING": PRICE, "DATADESK_AI_DISCLOSURE": {self.ws.pk: self.profile},
        }
        return override_settings(**{**base, **overrides})

    def run_turn(self, text, script, *, item=None, **overrides):
        user = self.users["steward"]
        conversation = orchestrator.start(user, self.ws.pk, item.pk if item else None)[0]
        self.requests = []

        def post(body, headers, timeout):
            self.requests.append(body)
            return script(json.loads(body), json.loads(json.loads(body)["input"][0]["content"]))

        with self.config(text, **overrides), patch("desk.ai.openai_adapter._post", side_effect=post):
            reply = orchestrator.respond(user, self.ws.pk, conversation, text)
        return conversation, reply.text

    def test_smoke_reference_creation_leaves_a_final_round_after_required_lookups(self):
        def script(payload, context):
            outputs = [json.loads(item["output"]) for item in payload["input"]
                       if item.get("type") == "function_call_output"]
            claims = context["request"]["claims"]
            choice = payload["tool_choice"]
            if choice == "auto":
                # Equivalent to the three live rounds reconstructed from the ledger,
                # followed by another tool call instead of a final answer.
                calls = (
                    call("get_family_schema", "call_schema", family="rod"),
                    call("get_approved_rules", "call_rules", family="rod"),
                    call("search_products", "call_lookup", material_id=claims["reference"]["value"]),
                    call("get_product", "call_release", result_id=outputs[-1]["id"] if outputs else ""),
                )
                return response(calls[len(outputs)])
            if choice == {"type": "function", "name": "search_products"}:
                return response(call("search_products", "call_lookup", material_id=claims["reference"]["value"]))
            if choice == {"type": "function", "name": "get_product"}:
                return response(call("get_product", "call_release", result_id=outputs[-1]["id"]))
            return response(answer(
                context, create={"material_id": claims["material_id"]["value"], "family": "rod",
                                 "reference": outputs[-1]["id"]},
                fields=({"field": "nominal_mm", "value": "18", "evidence": {"claim": "nominal_mm", "result": None}},),
                questions=("drawing",),
            ))

        config = {"provider": "openai", "model": MODEL, "budget_nzd": "1",
                  "max_tool_rounds": 3, "max_tool_calls": 6, "max_retries": 0}
        conv, reply = self.run_turn(ROD, script, DATADESK_AI=config)
        self.assertNotIn("product form works", reply)
        self.assertIn("drawing", reply)
        conv.refresh_from_db()
        self.assertEqual(conv.tool_calls, 2)
        self.assertIsNone(conv.item_id)
        self.assertEqual(conv.proposals.get(kind="create", status="pending").reference_id, self.rod_rev.pk)
        self.assertEqual(conv.proposals.get(field="nominal_mm", status="pending").value, "18")
        requests = [json.loads(body) for body in self.requests]
        self.assertEqual([p["tool_choice"] for p in requests], [
            {"type": "function", "name": "search_products"},
            {"type": "function", "name": "get_product"},
            "none",
        ])
        self.assertIn("drawing", json.loads(requests[0]["input"][0]["content"])["family_schema"]["manual"])
        for body in self.requests:
            self.assertClean(body, "reference creation wire")

    def test_reference_creation_stops_after_a_missing_reference(self):
        text = ROD.replace(self.rod.material_id, "MISSING-REF")

        def script(payload, context):
            if len(payload["input"]) == 1:
                return response(call("search_products", "call_missing", material_id="MISSING-REF"))
            return response(answer(context))

        conv, reply = self.run_turn(text, script)
        self.assertNotIn("product form works", reply)
        self.assertFalse(conv.proposals.exists())
        self.assertEqual(len(self.requests), 2)
        final = json.loads(self.requests[-1])
        self.assertEqual(final["tool_choice"], "none")
        self.assertEqual(json.loads(final["input"][-1]["output"])["data"], {"found": False})

    def test_http_workflows_for_both_families_replay_correlated_tools(self):
        for text, family, missing in ((ROD, "rod", "drawing"), (GASKET, "gasket", "supplier")):
            with self.subTest(family=family):
                def script(payload, context):
                    claims = context["request"]["claims"]
                    outputs = [json.loads(i["output"]) for i in payload["input"][1:]
                               if i["type"] == "function_call_output"]
                    if not outputs:
                        return response(call("search_products", "call_PRIVATE-PROVIDER-ID",
                                             material_id=claims["reference"]["value"]))
                    if len(outputs) == 1:
                        return response(call("get_product", "call_retrieve_2", result_id=outputs[0]["id"]))
                    fields = [{"field": field, "value": claims[field]["value"],
                               "evidence": {"claim": field, "result": None}}
                              for field in ("nominal_mm", "pack") if field in claims]
                    return response(answer(context, create={"material_id": claims["material_id"]["value"],
                                                           "family": family, "reference": outputs[1]["id"]},
                                           fields=fields, questions=[missing]))

                user = self.users["steward"]
                self.client.force_login(user)
                captured = []

                def post(body, headers, timeout):
                    captured.append((body, headers, timeout))
                    p = json.loads(body)
                    return script(p, json.loads(p["input"][0]["content"]))

                with self.config(text), patch("desk.ai.openai_adapter._post", side_effect=post):
                    view = self.client.post(reverse("assistant", args=[self.ws.pk]), {"text": text}, follow=True)
                self.assertContains(view, "OpenAI · synthetic evaluation")
                self.assertContains(view, services.TERMS[missing])
                self.assertEqual(len(captured), 3)
                for body, headers, timeout in captured:
                    self.assertClean(body, "OpenAI serialized POST")
                    for canary in (b"PRIVATE-PROVIDER-ID", b"fixture-secret-canary", str(self.rod.pk).encode()):
                        self.assertNotIn(canary, body)
                    request = json.loads(body)
                    self.assertIs(request["store"], False)
                    self.assertNotIn("previous_response_id", request)
                    self.assertTrue(request["text"]["format"]["strict"])
                    self.assertTrue(all(tool["strict"] for tool in request["tools"]))
                    items = request["input"][1:]
                    for function, output in zip(items[::2], items[1::2]):
                        self.assertEqual(function["call_id"], output["call_id"])
                        self.assertEqual(output["type"], "function_call_output")
                    attempt = AIProviderAttempt.objects.get(request_id=headers["X-Client-Request-Id"])
                    self.assertEqual(attempt.input_limit, len(body) + FRAMING_TOKENS)
                    self.assertEqual((attempt.cached_input_tokens, attempt.reasoning_tokens, attempt.settled),
                                     (80, 10, 882))
                conversation = user.conversation_set.latest("created")
                with override_settings(DATADESK_AI_DISCLOSURE={self.ws.pk: self.profile}):
                    proposals.decide(user, self.ws.pk, conversation, list(conversation.proposals.values_list("pk", flat=True)))
                conversation.refresh_from_db()
                item = conversation.item
                head = item.revisions.get(number=item.number)
                self.assertEqual(head.facts["grade"], "P-7" if family == "rod" else "G-9")
                self.assertFalse(head.verified)
                self.assertEqual(head.evidence["nominal_mm"]["assistant_evidence"]["kind"], "employee")
                with self.assertRaises(ValidationError):
                    services.submit(user, self.ws.pk, item.pk, head.number)

    def test_provider_failures_are_safe_and_ledger_is_conservative(self):
        refusal = {"type": "message", "role": "assistant", "content": [
            {"type": "refusal", "refusal": "PRIVATE-ERROR-CANARY"},
        ]}
        cases = (
            # D-62: a request refused before processing (401/403/404/400) is recorded as rejected and costs
            # nothing; every other failure stays conservatively held.
            (lambda p, c: (401, b"PRIVATE-ERROR-CANARY"), "credential", "rejected"),
            (lambda p, c: (403, b"PRIVATE-ERROR-CANARY"), "does not have access", "rejected"),
            (lambda p, c: (429, b"PRIVATE-ERROR-CANARY"), "limiting", "uncertain"),
            (lambda p, c: (418, b"PRIVATE-ERROR-CANARY"), "could not complete", "uncertain"),
            (lambda p, c: response(refusal), "could not help", "settled"),
            (lambda p, c: response(status="incomplete"), "could not finish", "settled"),
            (lambda p, c: response(message({"unexpected": True})), "invalid response", "settled"),
            (lambda p, c: response(call("approve_revision", "call_1")), "invalid response", "settled"),
            (lambda p, c: response(call("get_family_schema", "call_1", family="rod")), "invalid response", "settled"),
            (lambda p, c: response(call("search_products", "call_1", material_id=self.rod.material_id, workspace=6)),
             "invalid response", "settled"),
            (lambda p, c: response(call("get_family_schema", "call_1", family="rod"),
                                    call("get_family_schema", "call_1", family="rod")),
             "invalid response", "settled"),
            (lambda p, c: response(call("get_family_schema", "invalid id", family="rod")),
             "invalid response", "settled"),
        )
        for script, reason, charge in cases:
            with self.subTest(reason=reason), self.assertNoLogs("desk.ai", level="DEBUG"):
                conv, reply = self.run_turn(ROD, script)
                self.assertIn(reason, reply)
                self.assertIn("product form", reply)
                self.assertNotIn("PRIVATE-ERROR-CANARY", reply)
                self.assertFalse(conv.proposals.exists())
                self.assertEqual(AIProviderAttempt.objects.get(turn__message__conversation=conv).state, charge)

    def test_invalid_or_excessive_usage_pauses_subsequent_dispatch(self):
        invalid_usages = (None, {**USAGE, "total_tokens": 7},
                          {**USAGE, "input_tokens": 400_000, "total_tokens": 400_060},
                          {**USAGE, "input_tokens_details": {"cached_tokens": "x" * 20_000}})
        for usage in invalid_usages:
            with self.subTest(usage=usage):
                AIProviderBudget.objects.update(blocked=False)
                conv, reply = self.run_turn(ROD, lambda p, c: response(answer(c), usage=usage))
                self.assertIn("invalid usage", reply)
                self.assertFalse(conv.proposals.exists())
                self.assertTrue(AIProviderBudget.objects.get(pk=1).blocked)
                self.assertEqual(AIProviderAttempt.objects.get(turn__message__conversation=conv).state, "uncertain")
                _, reply = self.run_turn(ROD, lambda p, c: response(answer(c)))
                self.assertEqual(self.requests, [])
                self.assertIn("usage review", reply)
        AIProviderBudget.objects.update(blocked=False)
        _, reply = self.run_turn(ROD, lambda p, c: (200, b'{"broken":'))
        self.assertIn("invalid usage", reply)
        self.assertTrue(AIProviderBudget.objects.get(pk=1).blocked)

    def test_enablement_budget_and_missing_pricing_block_before_http(self):
        for settings, fragment in (
            ({"DATADESK_OPENAI_ENABLED": False}, "switched off"),
            ({"DATADESK_OPENAI_KEY": ""}, "credential"),
            ({"DATADESK_OPENAI_PRICING": "{}"}, "pricing"),
            ({"DATADESK_AI": {"provider": "openai", "model": MODEL, "budget_nzd": "0"}}, "spending limit"),
        ):
            with self.subTest(settings=settings):
                _, reply = self.run_turn(ROD, lambda p, c: response(answer(c)), **settings)
                self.assertIn(fragment, reply)
                self.assertEqual(self.requests, [])
        self.assertFalse(AIProviderAttempt.objects.exists())

    def test_retry_uses_a_second_reservation_and_timeouts_hold(self):
        config = {"provider": "openai", "model": MODEL, "budget_nzd": Decimal("1"), "max_retries": 1}
        text = "Show me how to start."

        def transient(payload, context):
            return (503, b"") if len(self.requests) == 1 else response(answer(context))

        conv, reply = self.run_turn(text, transient, DATADESK_AI=config)
        self.assertNotIn("product form", reply)
        attempts = AIProviderAttempt.objects.filter(turn__message__conversation=conv).order_by("pk")
        self.assertEqual(list(attempts.values_list("state", flat=True)), ["uncertain", "settled"])
        self.assertNotEqual(attempts[0].request_id, attempts[1].request_id)

        def timeout(payload, context):
            raise TimeoutError("PRIVATE-ERROR-CANARY")

        conv, reply = self.run_turn(text, timeout, DATADESK_AI=config)
        self.assertIn("ran out of time", reply)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(AIProviderAttempt.objects.get(turn__message__conversation=conv).state, "uncertain")

    def test_openai_payload_keeps_local_chat_and_draft_details_out(self):
        user = self.users["steward"]
        item = services.create(user, self.ws.pk, "PRIVATE-DRAFT-ID-557", "rod")
        conv = orchestrator.start(user, self.ws.pk, item.pk)[0]
        conv.messages.create(author="employee", text="PRIVATE-EMPLOYEE-HISTORY-445")
        conv.messages.create(author="assistant", text="PRIVATE-ASSISTANT-HISTORY-332")
        request = "width: 5 mm"
        with self.config(request), patch("desk.ai.openai_adapter._post") as post:
            post.return_value = response(message({"target": "wrong"}))
            orchestrator.respond(user, self.ws.pk, conv, request)
            orchestrator.respond(user, self.ws.pk, conv, "PRIVATE-CURRENT-MESSAGE-881")
        post.assert_called_once()
        body = post.call_args.args[0]
        self.assertIn(request.encode(), body)
        for marker in ("PRIVATE-DRAFT-ID", "PRIVATE-EMPLOYEE-HISTORY", "PRIVATE-ASSISTANT-HISTORY",
                       "PRIVATE-CURRENT-MESSAGE", str(item.pk)):
            self.assertNotIn(marker.encode(), body)
        self.assertFalse(conv.proposals.exists())

    def test_http_transport_never_sends_with_network_gate_off(self):
        from .ai.openai_adapter import _post, HTTPTransportError
        with override_settings(DATADESK_OPENAI_NETWORK=False), patch("http.client.HTTPSConnection") as connection:
            with self.assertRaises(HTTPTransportError):
                _post(b"{}", {}, 1)
            connection.assert_not_called()

    def test_only_exact_employee_selected_references_can_be_compared(self):
        text = f"Compare {self.rod.material_id} and {self.gasket.material_id}"

        def script(payload, context):
            result = [json.loads(i["output"]) for i in payload["input"]
                      if i.get("type") == "function_call_output"]
            if not result:
                return response(call("search_products", "call_rod", material_id=self.rod.material_id),
                                call("search_products", "call_gasket", material_id=self.gasket.material_id))
            if len(result) == 2:
                return response(call("get_product", "call_get_rod", result_id=result[0]["id"]),
                                call("get_product", "call_get_gasket", result_id=result[1]["id"]))
            if len(result) == 4:
                return response(call("compare_products", "call_compare", result_ids=[result[2]["id"], result[3]["id"]]))
            return response(answer(context))

        conv, reply = self.run_turn(text, script)
        self.assertNotIn("product form", reply)
        self.assertFalse(conv.proposals.exists())
        self.assertEqual(len(self.requests), 4)
        output = json.loads(json.loads(self.requests[-1])["input"][-1]["output"])["data"]
        self.assertEqual([p["facts"]["grade"] for p in output["products"]], ["P-7", "G-9"])
        self.assertEqual(output["equivalence"], "not assessed")
        self.assertClean(self.requests[-1], "comparison wire")

    def test_evaluation_plan_is_runnable_and_paid_execution_is_gated(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError

        output = StringIO()
        with patch("desk.ai.openai_adapter._post") as post, override_settings(DATADESK_OPENAI_NETWORK=False):
            call_command("evaluate_openai", stdout=output)
            with self.assertRaisesMessage(CommandError, "dedicated synthetic database"):
                call_command("evaluate_openai", execute=True, stdout=StringIO())
            post.assert_not_called()
        plan = json.loads(output.getvalue())
        self.assertEqual((len(plan["cases"]), plan["maximum_requests"]), (16, 56))
        self.assertEqual(sum(case["blocked"] for case in plan["cases"]), 2)
        self.assertEqual(plan["conservative_estimate_nzd"], "1.481088")

    def test_error_bodies_keep_only_the_providers_machine_readable_code(self):
        """Session 25 (D-147): a refused request's error type and code are kept; message text, organisation and project
        identifiers never leave the sender."""
        from .ai.openai_adapter import _post
        quota = (b'{"error":{"message":"You exceeded your current quota, please check your plan and billing details. '
                 b'org-PRIVATECANARY proj_PRIVATECANARY","type":"insufficient_quota","param":null,'
                 b'"code":"insufficient_quota"}}')
        with override_settings(DATADESK_OPENAI_NETWORK=True), patch("http.client.HTTPSConnection") as https:
            resp = https.return_value.getresponse.return_value
            resp.status = 429
            resp.read.return_value = quota
            status, kept = _post(b"{}", {}, 2)
            resp.read.assert_called_once_with(4096)
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(kept), {"type": "insufficient_quota", "code": "insufficient_quota"})
        self.assertNotIn(b"PRIVATECANARY", kept)
        for junk in (b"PRIVATE-ERROR-CANARY", b'{"error":{"code":"Bearer sk-PRIVATE value"}}', b"\xff\xfe", b"[]"):
            with override_settings(DATADESK_OPENAI_NETWORK=True), patch("http.client.HTTPSConnection") as https:
                resp = https.return_value.getresponse.return_value
                resp.status, resp.read.return_value = 429, junk
                self.assertEqual(_post(b"{}", {}, 2), (429, b""))

    def test_exhausted_quota_is_refused_and_costless_while_rate_limits_stay_uncertain(self):
        quota = json.dumps({"type": "insufficient_quota", "code": "insufficient_quota"}).encode()
        # Observed live on 4 December 2026: the project's spending limit, typed as insufficient quota.
        project = json.dumps({"type": "insufficient_quota", "code": "project_spend_limit_exceeded"}).encode()
        limited = json.dumps({"type": "requests", "code": "rate_limit_exceeded"}).encode()
        for kept, reason, charge in (
                (quota, "quota or prepaid credit is exhausted (provider code insufficient_quota)", "rejected"),
                (project, "spending limit has been reached (provider code project_spend_limit_exceeded/insufficient_quota)",
                 "rejected"),
                (limited, "provider code rate_limit_exceeded/requests", "uncertain")):
            with self.subTest(charge=charge):
                conv, reply = self.run_turn(ROD, lambda p, c, kept=kept: (429, kept))
                self.assertIn(reason, reply)
                self.assertEqual(AIProviderAttempt.objects.get(turn__message__conversation=conv).state, charge)
        from .ai.structured import failure_code
        from .ai.providers import ProviderUnavailable
        from .ai.transport import QUOTA
        self.assertEqual(failure_code(ProviderUnavailable(QUOTA.format("x", "insufficient_quota"))), "quota")

    def test_https_sender_is_pinned_and_reads_one_bounded_body(self):
        from .ai.openai_adapter import HOST, MAX_HTTP_BODY, PATH, _post
        with override_settings(DATADESK_OPENAI_NETWORK=True), patch("http.client.HTTPSConnection") as https:
            connection = https.return_value
            resp = connection.getresponse.return_value
            resp.status = 200
            resp.read.return_value = b"{}"
            self.assertEqual(_post(b"{}", {"X-Client-Request-Id": "fixture"}, 2), (200, b"{}"))
            https.assert_called_once_with(HOST, timeout=2)
            connection.request.assert_called_once_with("POST", PATH, body=b"{}",
                                                       headers={"X-Client-Request-Id": "fixture"})
            resp.read.assert_called_once_with(MAX_HTTP_BODY + 1)
            connection.close.assert_called_once()
