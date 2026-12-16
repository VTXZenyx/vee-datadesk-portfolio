"""Session 09: configured product families (fictional fasteners wholesaler), onboarding import,
cross-business isolation and restricted-information checks. Offline."""
import csv
import io
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from . import datasets, families, onboarding, policy, services
from .ai import orchestrator
from .models import AIProviderBudget, Item, Membership, Workspace
from .test_engine import LIVE, LOCAL, reply_body


class FastenerBusinessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.b = Workspace.objects.create(name=datasets.FASTENER_COMPANY)
        families.install(cls.b.pk, families.TEMPLATES["fasteners"])
        policy.set_ai_share(cls.b.pk, ["dimensions"])
        cls.owner = User.objects.create_user("fast_owner")
        cls.employee = User.objects.create_user("fast_employee")
        cls.sales = User.objects.create_user("fast_sales")
        Membership.objects.create(workspace=cls.b, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.b, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "import", "propose_knowledge"])
        Membership.objects.create(workspace=cls.b, user=cls.sales, role="employee", capabilities=["export"])
        cls.manifest = datasets.build_fasteners(cls.b, cls.employee, cls.owner, count=150)
        cls.a = Workspace.objects.create(name="Fictional Seals Ltd")
        cls.seal_owner = User.objects.create_user("seal_owner")
        cls.seal_employee = User.objects.create_user("seal_employee")
        Membership.objects.create(workspace=cls.a, user=cls.seal_owner, role="owner")
        Membership.objects.create(workspace=cls.a, user=cls.seal_employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit"])
        datasets.build_curated(cls.a, cls.seal_employee, cls.seal_owner)

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)

    def test_bolt_lifecycle_uses_the_configured_schema_and_filters_exports(self):
        item = services.create(self.employee, self.b.pk, "BLT-TEST-1", "bolt")
        with self.assertRaises(ValidationError) as bad:
            services.save(self.employee, self.b.pk, item.pk, 1, {"thread": "M7", "pitch_mm": "1,25"}, False)
        self.assertIn("thread", bad.exception.message_dict)
        self.assertIn("pitch_mm", bad.exception.message_dict)
        services.save(self.employee, self.b.pk, item.pk, 1, {
            "thread": "M8", "pitch_mm": "1.25", "length_mm": "30", "material": "Steel", "strength": "8.8",
            "finish": "Zinc plated", "supplier_code": "KWF-PRIVATE-7"}, True)
        item.refresh_from_db()
        view = services.detail(self.employee, self.b.pk, item.pk)
        self.assertEqual(view["assessment"], [])
        self.assertEqual(view["descriptions"]["short"], "Bolt M8 x 30 8.8 Zinc plated")
        self.assertNotIn("cost", view["facts"])                         # employee lacks restricted access
        services.submit(self.employee, self.b.pk, item.pk, item.number)
        with self.assertRaises(PermissionDenied):
            services.review(self.employee, self.b.pk, item.pk, item.number, approve=True)
        services.review(self.owner, self.b.pk, item.pk, item.number, approve=True)
        with self.assertRaises(PermissionDenied):
            services.publish(self.employee, self.b.pk, item.pk, item.number, "customer")
        export = services.publish(self.sales, self.b.pk, item.pk, item.number, "customer")
        self.assertNotIn("supplier_code", export.mapping)
        self.assertNotIn("cost", export.mapping)
        self.assertIn("thread", export.mapping)

    def test_declarative_rule_and_required_fields(self):
        item = services.create(self.employee, self.b.pk, "WSH-TEST-1", "washer")
        services.save(self.employee, self.b.pk, item.pk, 1, {"thread": "M8", "inner_mm": "16", "outer_mm": "8.4"}, False)
        kinds = {c["kind"] for c in services.detail(self.employee, self.b.pk, item.pk)["assessment"]}
        self.assertTrue({"missing", "conflict", "unverified"} <= kinds)

    def test_assistant_searches_configured_families_without_crossing_businesses(self):
        target = next(r for r in self.manifest.records if r["status"] == "approved" and r["family"] == "bolt"
                      and r["facts"]["finish"] == "Zinc plated")
        f = target["facts"]
        query = f"any {f['thread']} x {f['length_mm']} zinc plated bolts?"
        with override_settings(**LOCAL):
            conv = orchestrator.start(self.employee, self.b.pk)[0]
            message = orchestrator.respond(self.employee, self.b.pk, conv, query)
            seal_conv = orchestrator.start(self.seal_employee, self.a.pk)[0]
            other = orchestrator.respond(self.seal_employee, self.a.pk, seal_conv, query)
        expected = {r["material_id"] for r in self.manifest.records if r["status"] == "approved"
                    and r["family"] == "bolt" and r["facts"]["thread"] == f["thread"]
                    and r["facts"].get("length_mm") == f["length_mm"] and r["facts"]["finish"] == "Zinc plated"}
        shown = {r["material_id"] for r in message.data["results"]}
        self.assertIn(target["material_id"], expected)
        self.assertTrue(shown and shown <= expected, (shown, expected))
        self.assertEqual(message.data["intent"], "search")
        self.assertFalse(any(r["family"] == "bolt" for r in other.data.get("results", [])))

    def test_cost_questions_and_ai_disclosure_for_configured_families(self):
        code = next(r["material_id"] for r in self.manifest.records if r["status"] == "approved")
        cost = next(r["facts"]["cost"] for r in self.manifest.records if r["material_id"] == code)
        bodies = []
        with override_settings(**LIVE), patch("desk.ai.openai_adapter._post",
                                              side_effect=lambda b, h, t: (bodies.append(b), reply_body("x"))[1]):
            conv = orchestrator.start(self.owner, self.b.pk)[0]
            orchestrator.respond(self.owner, self.b.pk, conv, f"tell me about {code}")
            reply = orchestrator.respond(self.owner, self.b.pk, conv, "What did we pay the supplier for this?")
            orchestrator.respond(self.owner, self.b.pk, conv, "stainless A4 nuts M10")
        self.assertEqual(reply.data["intent"], "restricted")
        self.assertNotIn(cost, reply.text)
        for raw in bodies:                                              # grades/materials not shared by B
            for secret in (b"KWF-", b"TAS-", b"NBS-", b"Stainless", cost.encode()):
                self.assertNotIn(secret, raw)

    def test_onboarding_import_previews_maps_and_never_overwrites(self):
        rows = datasets.fastener_workbook_rows(count=12)
        existing = Item.objects.filter(workspace=self.b).first()
        rows.append([existing.material_id, "Bolt", "M8", "1.25", "30", "Steel", "8.8", "Zinc plated", "KWF-9", "0.1", ""])
        out = io.StringIO()
        csv.writer(out).writerows(rows)
        data = out.getvalue().encode()
        with self.assertRaises(PermissionDenied):
            onboarding.stage(self.employee, self.b.pk, "list.csv", data)
        batch = onboarding.stage(self.owner, self.b.pk, "list.csv", data)
        columns = {batch.mapping["headers"][int(i)]: t for i, t in batch.mapping["columns"].items()}
        self.assertEqual(columns["Item No"], "material_id")
        self.assertEqual(columns["Thread"], "thread")
        self.assertEqual(columns["Cost NZD"], "cost")
        self.assertEqual((columns["Len (mm)"], columns["Matl"], columns["Supplier Ref"], columns["Grade"]),
                         ("length_mm", "material", "supplier_code", "strength"))
        problems = {r["code"]: " ".join(r["errors"]) for r in batch.rows if r["errors"]}
        self.assertIn("Thread size", problems["NEW-BAD-1"])
        self.assertIn("Pitch", problems["NEW-BAD-2"])
        self.assertIn("Already in the catalogue", problems[existing.material_id])
        self.assertTrue(any("Repeated in this file" in p for p in problems.values()))
        before = existing.revisions.count()
        created = onboarding.confirm(self.owner, self.b.pk, batch.pk)
        self.assertEqual(created, sum(1 for r in batch.rows if not r["errors"]))
        self.assertEqual(existing.revisions.count(), before)
        imported = Item.objects.get(workspace=self.b, material_id=rows[1][0])
        self.assertEqual(imported.status, "historical")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("onboarding_batch", args=[self.b.pk, batch.pk]))
        self.assertContains(page, "What each column means")

    def test_forms_offer_configured_families_and_the_assistant_starts_fastener_creation(self):
        self.client.force_login(self.employee)
        self.assertContains(self.client.get(reverse("new", args=[self.b.pk])), 'value="washer"')
        self.client.force_login(self.seal_employee)
        self.assertNotContains(self.client.get(reverse("new", args=[self.a.pk])), 'value="washer"')
        code = next(r["material_id"] for r in self.manifest.records if r["status"] == "approved" and r["family"] == "bolt")
        with override_settings(**LOCAL):
            conv = orchestrator.start(self.employee, self.b.pk)[0]
            message = orchestrator.respond(self.employee, self.b.pk, conv, f"Create a new product based on {code}")
        # Session 11: configured families are created through the assistant too (see test_configured.py).
        self.assertIn("a new bolt based on " + code, message.text)
        self.assertIn("What product code", message.text)
        self.assertFalse(conv.proposals.exists())

    def test_family_keys_cannot_collide_across_businesses_and_rules_are_declarative(self):
        with self.assertRaises(ValidationError):
            families.install(self.a.pk, families.TEMPLATES["fasteners"])
        with self.assertRaises(ValidationError):
            families.validate_family({"key": "valve", "fields": [{"key": "x", "type": "decimal"}],
                                      "rules": [{"type": "python", "code": "__import__('os')"}]})

    def test_direct_urls_cannot_reach_another_business(self):
        seal = Item.objects.filter(workspace=self.a).first()
        self.client.force_login(self.employee)
        self.assertIn(self.client.get(reverse("item", args=[self.a.pk, seal.pk])).status_code, (403, 404))
        self.assertIn(self.client.get(reverse("item", args=[self.b.pk, seal.pk])).status_code, (403, 404))
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(reverse("onboarding", args=[self.b.pk])).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("onboarding", args=[self.b.pk])).status_code, 200)
