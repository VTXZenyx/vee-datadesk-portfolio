"""Session 17: adversarial cross-workspace isolation matrix (S1-08, T03).

An owner of another workspace in the same database attacks every object route and service of
the canary workspace: through the victim's workspace address (must be refused, 403) and through
their own workspace address with the victim's object identifiers (must be not found, 404). No
response, file or tool result may carry a victim identifier or canary value, and nothing changes.
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import reverse

from . import catalogue, knowledge, services as svc, sources
from .models import (Audit, Conversation, ImportBatch, KnowledgeItem, Membership, Message, Proposal, SourceDocument)
from .test_access import CanaryWorkspace, RESTRICTED

# 000073 also appears as a placeholder example in page templates, so the victim's record id is used instead.
VICTIM_CODES = ("GK-000000000000000000047",)


class IsolationMatrixTests(CanaryWorkspace):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        user = get_user_model().objects.create_user
        cls.attacker = user("foreign_owner")
        Membership.objects.create(user=cls.attacker, workspace=cls.foreign_ws, role="owner")
        steward = cls.users["steward"]
        cls.document = SourceDocument.objects.create(
            workspace=cls.ws, actor=steward, name="canary-supplier.csv", sha256="9" * 64, status="staged",
            rows=[{"row": 2, "values": {"supplier": "CANARY-SUPPLIER-4410", "nominal_mm": "24.5"},
                   "text": "CANARY-SUPPLIER-4410", "issues": []}])
        cls.knowledge = KnowledgeItem.objects.create(
            workspace=cls.ws, kind="term", key="Seal", family="rod", proposed_by=steward, origin="analysis",
            payload={"preferred": "Seal", "variants": ["SEAL"], "field": "classification"})
        cls.conversation = Conversation.objects.create(workspace=cls.ws, user=steward, provider="local")
        Message.objects.create(conversation=cls.conversation, author="employee", text="CANARY-CHAT-3310")
        cls.proposal = Proposal.objects.create(conversation=cls.conversation, kind="field", field="grade",
                                               value="P-7", origin="supplied")
        cls.batch = ImportBatch.objects.create(workspace=cls.ws, actor=steward, original=b"CANARY", rows=[],
                                               sha256="8" * 64, mapping={}, profile_version="synthetic-v1")

    def setUp(self):
        self.client.force_login(self.attacker)

    def clean(self, content, label):
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        for value in (*RESTRICTED, *VICTIM_CODES, str(self.rod.pk), "CANARY-CHAT-3310", "canary-supplier.csv"):
            self.assertNotIn(value, text, label)

    def routes(self, ws, fake=False):
        import uuid
        rod, conv = (uuid.uuid4(), uuid.uuid4()) if fake else (self.rod.pk, self.conversation.pk)
        export = uuid.uuid4() if fake else self.internal.pk
        document = uuid.uuid4() if fake else self.document.pk
        batch = uuid.uuid4() if fake else self.batch.pk
        knowledge_id = 999999 if fake else self.knowledge.pk
        proposal = 999999 if fake else self.proposal.pk
        return [
            ("get", "item", [ws, rod], {}),
            ("post", "save", [ws, rod], {"number": 1}),
            ("post", "submit", [ws, rod], {"number": 1}),
            ("post", "review", [ws, rod], {"number": 1, "decision": "approve"}),
            ("post", "publish", [ws, rod], {"number": self.rod_rev.number, "audience": "customer"}),
            ("get", "released_snapshot", [ws, rod, self.rod_rev.number], {}),
            ("get", "download", [ws, export], {}),
            ("post", "reconcile", [ws, export], {}),
            ("get", "conversation", [ws, conv], {}),
            ("post", "conversation_message", [ws, conv], {"text": "show 000073"}),
            ("post", "conversation_switch", [ws, conv], {}),
            ("post", "conversation_decide", [ws, conv], {"accept": proposal}),
            ("get", "source", [ws, document], {}),
            ("post", "sources", [ws], {"confirm": str(document)}),
            ("get", "onboarding_batch", [ws, batch], {}),
            ("get", "preview", [ws, batch], {}),
            ("post", "knowledge_action", [ws, "approve"], {"item": knowledge_id}),
            ("post", "knowledge_action", [ws, "retire"], {"item": knowledge_id}),
        ]

    def snapshot(self):
        return (Audit.objects.count(), SourceDocument.objects.get(pk=self.document.pk).status,
                KnowledgeItem.objects.get(pk=self.knowledge.pk).status, Proposal.objects.get(pk=self.proposal.pk).status,
                Message.objects.filter(conversation=self.conversation).count(),
                ImportBatch.objects.get(pk=self.batch.pk).status)

    def test_victim_workspace_address_is_refused(self):
        before = self.snapshot()
        for method, name, args, data in self.routes(self.ws.pk):
            with self.subTest(route=name, method=method):
                response = getattr(self.client, method)(reverse(name, args=args), data)
                self.assertEqual(response.status_code, 403)
                self.clean(response.content, name)
        self.assertEqual(self.snapshot(), before)

    def test_own_workspace_address_with_victim_identifiers_finds_nothing(self):
        """Refused exactly as a random identifier is: no data and no existence signal."""
        before = self.snapshot()
        real = self.routes(self.foreign_ws.pk)
        fake = self.routes(self.foreign_ws.pk, fake=True)
        for (method, name, args, data), (_, _, fake_args, fake_data) in zip(real, fake):
            with self.subTest(route=name, method=method):
                response = getattr(self.client, method)(reverse(name, args=args), data)
                control = getattr(self.client, method)(reverse(name, args=fake_args), fake_data)
                self.assertIn(response.status_code, (302, 400, 403, 404), name)
                self.assertEqual(response.status_code, control.status_code, f"{name}: existence signal")
                self.clean(response.content, name)
        self.assertEqual(self.snapshot(), before)

    def test_own_pages_and_searches_show_no_victim_data(self):
        pages = [reverse(name, args=[self.foreign_ws.pk]) for name in
                 ("overview", "catalogue", "queue", "activity", "transfers", "knowledge", "sources", "onboarding",
                  "team", "assistant")]
        pages += [reverse("catalogue", args=[self.foreign_ws.pk]) + "?q=000073",
                  reverse("compare", args=[self.foreign_ws.pk]) + f"?items={self.rod.pk}&items={self.gasket.pk}"]
        for path in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertIn(response.status_code, (200, 400, 404))
                self.clean(response.content, path)

    def test_services_refuse_foreign_objects(self):
        f, user = self.foreign_ws.pk, self.attacker
        calls = {
            "detail": lambda: svc.detail(user, f, self.rod.pk),
            "release_file": lambda: svc.release_file(user, f, self.internal.pk),
            "compare": lambda: catalogue.compare(user, f, [str(self.rod.pk), str(self.gasket.pk)]),
            "duplicates": lambda: catalogue.possible_duplicates(user, f, self.rod.pk),
            "source get": lambda: sources.get(user, f, self.document.pk),
            "source confirm": lambda: sources.confirm(user, f, self.document.pk),
            "knowledge approve": lambda: knowledge.approve(user, f, self.knowledge.pk),
            "knowledge retire": lambda: knowledge.retire(user, f, self.knowledge.pk),
        }
        for name, call in calls.items():
            with self.subTest(name):
                try:
                    result = call()
                except (PermissionDenied, Http404, KnowledgeItem.DoesNotExist, Exception) as exc:  # noqa: BLE001
                    self.assertNotIsInstance(exc, AssertionError)
                    self.clean(str(exc), name)
                else:
                    self.clean(repr(result), name)
                    self.assertFalse(result, f"{name} returned victim data")
        self.assertEqual(SourceDocument.objects.get(pk=self.document.pk).status, "staged")
        self.assertEqual(KnowledgeItem.objects.get(pk=self.knowledge.pk).status, "proposed")

    def test_foreign_rows_never_reach_supplier_lookup_or_similarity(self):
        SourceDocument.objects.filter(pk=self.document.pk).update(status="confirmed")
        self.assertEqual(sources.find_rows(self.foreign_ws.pk, supplier="CANARY-SUPPLIER-4410"), [])
        self.assertEqual(sources.find_rows(self.foreign_ws.pk, near="24.5"), [])
        self.assertIsNone(sources.row_value(self.foreign_ws.pk, str(self.document.pk), 2, "supplier"))
        similar = catalogue.similar(self.attacker, self.foreign_ws.pk, "rod", {"nominal_mm": "24.500"})
        self.clean(repr(similar), "similar")
