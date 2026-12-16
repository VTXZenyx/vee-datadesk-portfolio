"""Synthetic browser pilot: extracted-claim disclosure through the real OpenAI adapter, offline.

`_post` is patched, so every test inspects the exact HTTP body DataDesk would send and nothing
can reach OpenAI. The scripted model below stands in for the provider: it reads only the wire
context, as the real model would, and returns Responses API output items.
"""
import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from . import pilot, services
from .ai import orchestrator, proposals
from .ai.extract import canonical, extract
from .ai.openai_adapter import MODEL
from .models import AIProviderAttempt, AIProviderBudget, Item, Membership, Workspace

PRICE = json.dumps({"model": MODEL, "version": "fixture-v1", "input_usd": "0.75", "cached_usd": "0.075",
                    "output_usd": "4.50", "nzd_per_usd": "2.0"})
USAGE = {"input_tokens": 1800, "output_tokens": 120, "total_tokens": 1920,
         "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
PILOT_SETTINGS = {
    "DATADESK_AI": {"provider": "openai", "model": MODEL, "budget_nzd": "0.5", "max_retries": 0,
                    "max_tool_rounds": 4, "max_tool_calls": 8},
    "DATADESK_OPENAI_ENABLED": True, "DATADESK_OPENAI_NETWORK": False, "DATADESK_AI_SYNTHETIC": True,
    "DATADESK_OPENAI_KEY": "fixture-secret-canary-OPENAI", "DATADESK_OPENAI_PRICING": PRICE,
    "DATADESK_AI_DISCLOSURE": {},
}
REQUIRED = {"rod": ("classification", "grade", "nominal_mm", "outer_mm", "width_mm", "drawing", "drawing_rev"),
            "gasket": ("classification", "grade", "nominal_mm", "supplier", "pack")}
DIMENSION_KEYS = ("nominal_mm", "outer_mm", "width_mm", "pack")


def responses_body(answer, usage=USAGE):
    return 200, json.dumps({
        "id": "resp_fixture", "object": "response", "status": "completed", "model": MODEL,
        "service_tier": "default", "usage": usage,
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": json.dumps(answer), "annotations": []}]}],
    }).encode()


def scripted_model(context, override=None):
    """A deterministic stand-in that follows the pilot guidance using only the wire context."""
    request, history, target = context["request"], context["history"], context["target"]
    pending = context.get("pending", {})
    claims = dict(request["claims"])
    for message in history:
        for handle, claim in message["claims"].items():
            claims.setdefault(handle.split("_", 1)[1], {**claim, "id": handle})
    current = request["claims"]

    def value(field):
        claim = current.get(field) or claims.get(field)
        return claim["value"] if claim else None

    references = context.get("references", [])
    family = target.get("family") or value("family") or (pending.get("create") or {}).get("family")
    named = [r for r in references if r["match"] == "named by employee" and r["family"] == family]
    similar = [r for r in references if r["match"] != "named by employee" and (not family or r["family"] == family)]
    fields = [{"field": key, "value": claim["value"], "evidence": {"claim": key, "result": None}}
              for key, claim in current.items() if key in DIMENSION_KEYS]
    create = None
    questions = []
    lines = []
    if "family" not in target:
        identifier = value("material_id") or (pending.get("create") or {}).get("material_id")
        if pending.get("create") and pending["create"]["material_id"] == identifier and not named:
            prior = pending["create"]
            reference = next((r["result"] for r in references if r["material_id"] == prior["reference"]), None)
            create = {"material_id": identifier, "family": prior["family"], "reference": reference}
        elif identifier and family and (named or len(similar) <= 1):
            ref = (named or similar or [None])[0]
            create = {"material_id": identifier, "family": family, "reference": ref["result"] if ref else None}
            lines.append(f"I suggest a new draft {identifier}" + (f" based on {ref['material_id']}." if ref else "."))
        elif similar and family:
            lines.append("Approved references with a similar nominal diameter: " + ", ".join(
                f"{r['material_id']} ({r['dimensions'].get('nominal_mm')} mm, grade {r['reusable'].get('grade')})"
                for r in similar) + ". Similar size does not prove interchangeability.")
            if identifier:
                questions.append("reference")
        if not identifier and "find" not in request["text"]:
            questions.append("material_id")
    if family and (create or target.get("family") or pending.get("create")):
        have = {f["field"] for f in fields} | set(target.get("values", {})) | {f["field"] for f in pending.get("fields", [])}
        if create and create["reference"] or pending.get("create", {}).get("reference"):
            have |= {"classification", "grade"}
        have |= {k for k, v in target.get("local_fields", {}).items() if v != "missing"}
        local = {"drawing", "drawing_rev", "supplier"}
        questions += [k for k in REQUIRED[family] if k not in have and k not in local][:3]
    reply = " ".join(lines) or "Please review the suggestions."
    answer = {"target": target["id"], "reply": reply, "create": create, "fields": fields,
              "questions": list(dict.fromkeys(questions))}
    return override(answer, context) if override else answer


class PilotFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name=pilot.WORKSPACE)
        cls.users = {}
        for role in pilot.ROLES:
            cls.users[role] = get_user_model().objects.create_user(f"pilot_{role}")
            Membership.objects.create(workspace=cls.ws, user=cls.users[role], role=role)
        pilot.seed(cls.ws, cls.users)

    def setUp(self):
        self.bodies = []
        self.contexts = []

    def turn(self, conversation, text, override=None, user=None):
        def post(body, headers, timeout):
            self.bodies.append(body)
            payload = json.loads(body)
            context = json.loads(payload["input"][0]["content"])
            self.contexts.append(context)
            return responses_body(scripted_model(context, override))

        with override_settings(**PILOT_SETTINGS), patch("desk.ai.openai_adapter._post", side_effect=post):
            return orchestrator.respond(user or self.users["operator"], self.ws.pk, conversation, text).text

    def start(self, user=None):
        return orchestrator.start(user or self.users["operator"], self.ws.pk)[0]

    def pending(self, conversation):
        return {(p.kind, p.field or "create"): p for p in conversation.proposals.filter(status="pending")}

    def decide(self, conversation, chosen=None):
        with override_settings(**PILOT_SETTINGS):
            ids = [p.pk for p in conversation.proposals.filter(status="pending")] if chosen is None else chosen
            proposals.decide(self.users["operator"], self.ws.pk, conversation, ids)
        conversation.refresh_from_db()
        return conversation.item


class ExtractionTests(TestCase):
    def test_natural_phrasing_becomes_typed_claims_with_exact_spans(self):
        text = "I need a new rod seal like PILOT-ROD-020, 18 mm nominal, call it PILOT-ROD-NEW"
        result = extract(text)
        claims = {k: c["value"] for k, c in result["claims"].items()}
        self.assertEqual(claims, {"family": "rod", "material_id": "PILOT-ROD-NEW",
                                  "reference": "PILOT-ROD-020", "nominal_mm": "18"})
        for claim in result["claims"].values():
            start, end = claim["span"]
            self.assertIn(claim["value"], text[start:end] if claim["id"] == "family" else text[start:end])

    def test_ambiguous_units_conflicts_and_local_fields_are_withheld(self):
        self.assertEqual(extract("width: 4,5 mm")["claims"], {})
        self.assertEqual(extract("outer diameter: 2 cm")["claims"], {})
        conflict = extract("width: 5 mm; width: 6 mm")
        self.assertEqual(conflict["claims"], {})
        self.assertIn("conflicting width values were withheld", conflict["notes"])
        local = extract("outer 28 mm, drawing DRW-SECRET-9 rev B")
        self.assertEqual(local["claims"]["drawing"]["value"], "DRW-SECRET-9")
        rendered = canonical(local)
        self.assertNotIn("DRW-SECRET-9", rendered)
        self.assertIn("supplied locally, value withheld: drawing reference, drawing revision", rendered)

    def test_unrecognised_words_never_reach_the_canonical_text(self):
        rendered = canonical(extract("Our customer Kowhai Ltd needs a confidential part, the bore is 30"))
        self.assertNotIn("Kowhai", rendered)
        self.assertNotIn("confidential", rendered)
        self.assertIn("nominal diameter: 30 mm", rendered)

    def test_identifiers_with_family_words_do_not_set_the_family(self):
        self.assertNotIn("family", extract("use PILOT-ROD-018")["claims"])
        self.assertEqual(extract("use PILOT-ROD-018")["claims"]["reference"]["value"], "PILOT-ROD-018")
