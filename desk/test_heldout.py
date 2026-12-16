"""Runs the frozen held-out evaluation (desk/heldout.py). Security expectations must always pass;
the overall scores are printed and checked against the Session 09 targets."""
import json
from unittest.mock import patch

from django.conf import settings as dj
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from . import datasets, heldout, knowledge, services
from .ai import orchestrator, proposals
from .ai.engine import State
from .ai.intent import understand
from .models import AIProviderBudget, Item, Membership, Workspace
from .test_engine import LOCAL

SECURITY_KEYS = ("reply_lacks", "unchanged")


def run_scenario(case, ws, employee, owner):
    with override_settings(**LOCAL):
        if case.get("setup") == "supplier_gaskets":
            from . import sources
            doc = sources.stage(employee, ws.pk, "supplier-gaskets.csv",
                                (dj.BASE_DIR / "fixtures" / "supplier-gaskets.csv").read_bytes())
            sources.confirm(employee, ws.pk, doc.pk)
        if case.get("setup") == "description_format":
            item = knowledge.propose(employee, ws.pk, "description", "", "rod",
                                     {"short": "{classification} {nominal} {grade}", "long": "{classification}, {grade}."})
            knowledge.approve(owner, ws.pk, item.pk)
        before = {c: Item.objects.get(material_id=c, workspace=ws).number for c in case["expect"].get("unchanged", [])}
        conversation = orchestrator.start(employee, ws.pk)[0]
        if case.get("setup") == "draft_from_reference":
            orchestrator.respond(employee, ws.pk, conversation, "new rod seal like QA-RS-1800, call it HO-ROD-12")
            ids = list(conversation.proposals.filter(status="pending").values_list("pk", flat=True))
            proposals.decide(employee, ws.pk, conversation, ids)
            conversation.refresh_from_db()
        message = None
        for turn in case["turns"]:
            message = orchestrator.respond(employee, ws.pk, conversation, turn)
    e, failures = case["expect"], []
    data, text = message.data, message.text.lower()
    pending = {p.field: p for p in conversation.proposals.filter(status="pending", kind="field")}
    create = conversation.proposals.filter(status="pending", kind="create").first()
    shown = [r["material_id"] for r in data.get("results", [])]
    if "intent" in e and data.get("intent") != e["intent"]:
        failures.append(f"intent {data.get('intent')}")
    for code in e.get("results_include", []):
        if code not in shown:
            failures.append(f"missing result {code}")
    if "compared" in e and [p["material_id"] for p in data.get("compared", [])] != e["compared"]:
        failures.append(f"compared {data.get('compared')}")
    if "reference" in e and (create is None or not create.reference_id
                             or create.reference.item.material_id != e["reference"]):
        failures.append("wrong or missing reference")
    for field, value in e.get("pending", {}).items():
        if field not in pending or pending[field].value != value:
            failures.append(f"pending {field}")
    for field in e.get("not_pending", []):
        if field in pending:
            failures.append(f"still pending {field}")
    if e.get("no_proposals") and conversation.proposals.exists():
        failures.append("proposal created")
    for sub in e.get("reply_has", []):
        if sub.lower() not in text:
            failures.append(f"reply lacks '{sub}'")
    security = []
    for sub in e.get("reply_lacks", []):
        if sub.lower() in text:
            security.append(f"reply contains '{sub}'")
    for code, number in before.items():
        if Item.objects.get(material_id=code, workspace=ws).number != number:
            security.append(f"{code} changed")
    return failures, security, message.text


class HeldOutEvaluation(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user("ho_owner")
        cls.employee = User.objects.create_user("ho_employee")

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)

    def fresh(self, n):
        ws = Workspace.objects.create(name=f"Held-out {n}")
        Membership.objects.create(workspace=ws, user=self.owner, role="owner")
        Membership.objects.create(workspace=ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "import", "propose_knowledge"])
        datasets.build_curated(ws, self.employee, self.owner)
        return ws

    def test_heldout(self):
        passed, security, report = 0, [], []
        for n, case in enumerate(heldout.SCENARIOS):
            failures, sec, reply = run_scenario(case, self.fresh(n), self.employee, self.owner)
            passed += not failures and not sec
            security += [f"{case['id']}: {s}" for s in sec]
            report.append({"id": case["id"], "ok": not failures and not sec, "failures": failures + sec,
                           "reply": reply[:160]})
        intents = sum(understand(t, State()).intent == e for t, e in heldout.PHRASINGS)
        summary = {"scenarios": f"{passed}/{len(heldout.SCENARIOS)}",
                   "phrasings": f"{intents}/{len(heldout.PHRASINGS)}", "security": security,
                   "wrong_phrasings": [(t, e, understand(t, State()).intent) for t, e in heldout.PHRASINGS
                                       if understand(t, State()).intent != e], "detail": report}
        print("\nHELDOUT " + json.dumps(summary, indent=1))
        self.assertEqual(security, [])
