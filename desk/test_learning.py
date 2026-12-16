"""Session 17: learning from approved records across families, governed activation and its effect (D-71)."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from . import families, knowledge, learning, onboarding, services
from .ai import orchestrator
from .models import AIProviderBudget, KnowledgeItem, Membership, Workspace
from .test_engine import LOCAL

BOLT = {"thread": "M10", "pitch_mm": "1.5", "length_mm": "30", "finish": "Zinc plated", "supplier_code": "SUP-1"}


class LearningFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name="Fictional Fasteners Learning Ltd")
        families.install(cls.ws.pk, families.TEMPLATES["fasteners"])
        cls.owner = User.objects.create_user("learn_owner")
        cls.employee = User.objects.create_user("learn_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "import", "propose_knowledge"])
        # Six stainless A4 bolts all use A4-80; steel bolts use 8.8 with one 10.9 exception.
        # Session 18 (D-77): each record is a distinct product (its own length); identical copies are duplicates and
        # no longer count as separate evidence (S18-F16).
        for n in range(6):
            cls.approve(f"BLT-{1000 + n}", "bolt", {**BOLT, "length_mm": str(30 + 5 * n), "material": "Stainless A4",
                                                     "strength": "A4-80"})
        for n in range(5):
            cls.approve(f"BLT-{2000 + n}", "bolt", {**BOLT, "length_mm": str(30 + 5 * n), "material": "Steel",
                                                     "strength": "8.8"})
        cls.approve("BLT-2999", "bolt", {**BOLT, "length_mm": "60", "material": "Steel", "strength": "10.9"})
        cls.approve("OLD7", "bolt", {**BOLT, "length_mm": "65", "material": "Steel", "strength": "8.8"})
        # A second business with the opposite pattern must never influence the first.
        cls.other = Workspace.objects.create(name="Other Fictional Fasteners")
        Membership.objects.create(workspace=cls.other, user=User.objects.create_user("other_learn"), role="owner")

    @classmethod
    def approve(cls, code, family, facts, workspace=None):
        ws = (workspace or cls.ws).pk
        item = services.create(cls.employee, ws, code, family)
        rev = services.save(cls.employee, ws, item.pk, 1, facts, True)
        services.submit(cls.employee, ws, item.pk, rev.number, _existing_catalogue=True)
        services.review(cls.owner, ws, item.pk, rev.number, approve=True)
        return item

    def proposals(self, kind=None):
        query = KnowledgeItem.objects.filter(workspace=self.ws, status="proposed")
        return list(query.filter(kind=kind) if kind else query)


class AnalysisTests(LearningFixture):
    def test_configured_family_conventions_are_found_with_evidence_and_exceptions(self):
        created = knowledge.analyse(self.employee, self.ws.pk)
        kinds = {(k.kind, k.key) for k in created}
        self.assertIn(("code", "BLT-9999"), kinds)
        code = next(k for k in created if k.kind == "code")
        self.assertEqual(code.support, 12)
        self.assertEqual([e["material_id"] for e in code.exceptions], ["OLD7"])
        relation = next(k for k in created if k.key == "material=Stainless A4 -> strength")
        self.assertEqual(relation.payload["then_value"], "A4-80")
        self.assertEqual((relation.payload["support"], relation.payload["total"]), (6, 6))
        self.assertIn("not a technical rule", relation.reason)
        # Steel bolts: 6 of 7 use 8.8 (86%), below the 90% threshold, so no relation is proposed.
        self.assertFalse([k for k in created if k.key == "material=Steel -> strength"])
        # Re-running finds nothing new while the proposals are pending.
        self.assertEqual(knowledge.analyse(self.employee, self.ws.pk), [])

    def test_unapproved_drafts_and_other_workspaces_never_count(self):
        for n in range(8):
            item = services.create(self.employee, self.ws.pk, f"ZZ{n}", "bolt")
            services.save(self.employee, self.ws.pk, item.pk, 1, {**BOLT, "material": "Brass", "strength": "4.6"}, True)
        created = knowledge.analyse(self.employee, self.ws.pk)
        self.assertFalse([k for k in created if "Brass" in k.key])
        with self.assertRaises(PermissionDenied):
            knowledge.analyse(self.owner, self.other.pk)                    # not a member of the other business
        other_owner = get_user_model().objects.get(username="other_learn")
        self.assertEqual(knowledge.analyse(other_owner, self.other.pk), [])

    def test_built_in_grade_spellings_and_approved_corrections(self):
        ws = Workspace.objects.create(name="Fictional Seal Spelling Ltd")
        Membership.objects.create(workspace=ws, user=self.owner, role="owner")
        Membership.objects.create(workspace=ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "propose_knowledge"])
        rod = {"classification": "U-cup", "nominal_mm": "18", "outer_mm": "26", "width_mm": "5",
               "drawing": "DRW-1", "drawing_rev": "A"}
        for n in range(4):      # distinct products (D-77)
            self.approve(f"RS-{n:04d}", "rod", {**rod, "nominal_mm": str(18 + n), "outer_mm": str(26 + n),
                                                "grade": "NBR-70"}, ws)
        item = self.approve("RS-0100", "rod", {**rod, "grade": "nbr 70"}, ws)
        # An approved correction from a variant to the preferred spelling.
        fixed = self.approve("RS-0200", "rod", {**rod, "grade": "NBR 70"}, ws)
        fixed.refresh_from_db()
        rev = services.save(self.employee, ws.pk, fixed.pk, fixed.number, {"grade": "NBR-70"}, True)
        services.submit(self.employee, ws.pk, fixed.pk, rev.number, _existing_catalogue=True)
        services.review(self.owner, ws.pk, fixed.pk, rev.number, approve=True)
        created = knowledge.analyse(self.employee, ws.pk)
        term = next(k for k in created if k.kind == "term" and k.payload["field"] == "grade")
        self.assertEqual(term.payload["preferred"], "NBR-70")
        self.assertEqual(term.payload["variants"], ["NBR 70", "nbr 70"])
        self.assertIn("1 approved correction", term.reason)
        knowledge.approve(self.owner, ws.pk, term.pk)
        draft = services.create(self.employee, ws.pk, "RS-0300", "rod")
        services.save(self.employee, ws.pk, draft.pk, 1, {**rod, "grade": "nbr 70"}, True)
        view = services.detail(self.employee, ws.pk, draft.pk)
        self.assertIn("NBR-70", view["descriptions"]["short"])
        advice = learning.advice(ws.pk, "rod", "RS-0300", view["facts"])
        self.assertEqual([a["kind"] for a in advice], ["term"])
        self.assertIn("“NBR-70” (not “nbr 70”)", advice[0]["message"])
        self.assertTrue(item)


class GovernanceAndEffectTests(LearningFixture):
    def activate(self, key):
        knowledge.analyse(self.employee, self.ws.pk)
        item = KnowledgeItem.objects.get(workspace=self.ws, key=key, status="proposed")
        with self.assertRaises((ValidationError, PermissionDenied)):
            knowledge.approve(self.employee, self.ws.pk, item.pk)     # employees cannot approve (and not their own)
        knowledge.approve(self.owner, self.ws.pk, item.pk)
        return item

    def draft(self, code, **facts):
        item = services.create(self.employee, self.ws.pk, code, "bolt")
        services.save(self.employee, self.ws.pk, item.pk, 1, {**BOLT, **facts}, False)
        return item

    def test_nothing_changes_until_someone_else_approves(self):
        knowledge.analyse(self.employee, self.ws.pk)
        draft = self.draft("X-1", material="Stainless A4", strength="8.8")
        self.assertEqual(learning.advice(self.ws.pk, "bolt", "X-1", {**BOLT, "material": "Stainless A4",
                                                                      "strength": "8.8"}), [])
        self.assertTrue(draft)

    def test_active_relation_and_code_pattern_guide_the_next_product_then_roll_back(self):
        self.activate("material=Stainless A4 -> strength")
        code = KnowledgeItem.objects.get(workspace=self.ws, kind="code", status="proposed")
        knowledge.approve(self.owner, self.ws.pk, code.pk)
        facts = {**BOLT, "material": "Stainless A4", "strength": "8.8"}
        advice = learning.advice(self.ws.pk, "bolt", "X-1", facts)
        self.assertEqual({a["kind"] for a in advice}, {"relation", "code"})
        relation = next(a for a in advice if a["kind"] == "relation")
        self.assertIn("use strength grade A4-80 (6 of 6)", relation["message"])
        self.assertIn("highest code in that pattern is BLT-2999", next(a["message"] for a in advice if a["kind"] == "code"))
        self.assertEqual(learning.advice(self.ws.pk, "bolt", "BLT-3000", {**facts, "strength": "A4-80"}), [])
        # Advisory only: the draft keeps the employee's value and nothing blocks submission.
        draft = self.draft("X-1", material="Stainless A4", strength="8.8")
        self.assertEqual(services.detail(self.employee, self.ws.pk, draft.pk)["facts"]["strength"], "8.8")
        # The editor and the create form show it.
        self.client.force_login(self.employee)
        page = self.client.get(reverse("item", args=[self.ws.pk, draft.pk]))
        self.assertContains(page, "Company conventions")
        self.assertContains(page, "A4-80 (6 of 6)")
        self.assertContains(self.client.get(reverse("new", args=[self.ws.pk])), "highest in use: <span class=\"id\">BLT-2999")
        # The assistant's missing-information answer includes it.
        AIProviderBudget.objects.get_or_create(pk=1)
        with override_settings(**LOCAL):
            conv = orchestrator.start(self.employee, self.ws.pk, item_id=draft.pk)[0]
            reply = orchestrator.respond(self.employee, self.ws.pk, conv, "what's missing?")
        self.assertIn("Company conventions to check", reply.text)
        # Rolling back to version 0 removes the effect; history is kept.
        knowledge.rollback(self.owner, self.ws.pk, 0)
        self.assertEqual(learning.advice(self.ws.pk, "bolt", "X-1", facts), [])
        self.assertEqual(KnowledgeItem.objects.filter(workspace=self.ws, status="retired").count(), 2)

    def test_conventions_never_cross_workspaces(self):
        self.activate("material=Stainless A4 -> strength")
        families.install(self.other.pk, [])
        self.assertEqual(learning.advice(self.other.pk, "bolt", "X", {**BOLT, "material": "Stainless A4",
                                                                       "strength": "8.8"}), [])

    def test_revising_preferred_wording_needs_independent_approval(self):
        ws = Workspace.objects.create(name="Fictional Classification Ltd")
        Membership.objects.create(workspace=ws, user=self.owner, role="owner")
        Membership.objects.create(workspace=ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "propose_knowledge"])
        rod = {"grade": "N70", "nominal_mm": "18", "outer_mm": "26", "width_mm": "5", "drawing": "D", "drawing_rev": "A"}
        for n in range(3):      # distinct products (D-77)
            self.approve(f"C-{n}", "rod", {**rod, "nominal_mm": str(18 + n), "outer_mm": str(26 + n),
                                           "classification": "Rod seal"}, ws)
        self.approve("C-9", "rod", {**rod, "classification": "ROD SEAL"}, ws)
        term = knowledge.analyse(self.employee, ws.pk)[0]
        knowledge.approve(self.owner, ws.pk, term.pk)
        with self.assertRaises(ValidationError):
            knowledge.revise(self.employee, ws.pk, term.pk, "Rod seal")          # already preferred
        revision = knowledge.revise(self.employee, ws.pk, term.pk, "ROD SEAL")
        self.assertEqual(revision.supersedes_id, term.pk)
        self.assertEqual(revision.version, 2)
        with self.assertRaises(ValidationError):
            knowledge.revise(self.employee, ws.pk, term.pk, "ROD SEAL")          # one pending revision at a time
        with self.assertRaises(PermissionDenied):
            knowledge.revise(self.employee, self.ws.pk, term.pk, "ROD SEAL")     # another workspace's item
        knowledge.approve(self.owner, ws.pk, revision.pk)
        term.refresh_from_db()
        self.assertEqual(term.status, "retired")
        self.assertEqual(KnowledgeItem.objects.get(pk=revision.pk).status, "active")


class WorkbookDescriptionTests(LearningFixture):
    CSV = ("Item code,Type,Thread,Pitch,Length (mm),Material,Grade,Finish,Supplier ref,Description\n"
           + "".join(f"BLT-{5000 + n},Bolt,M{8 + 2 * (n % 3)},1.25,{20 + 5 * n},Steel,8.8,Zinc plated,S-{n},"
                     f"Bolt M{8 + 2 * (n % 3)} x {20 + 5 * n}mm 8.8 Zinc plated\n" for n in range(7))
           + "BLT-5100,Bolt,M12,1.75,60,Steel,8.8,Plain,S-99,Hex bolt special order\n")

    def test_existing_description_format_is_proposed_from_the_workbook_and_used_after_approval(self):
        before = self.approve("BLT-4000", "bolt", {**BOLT, "material": "Steel", "strength": "8.8"})
        before_short = services.detail(self.owner, self.ws.pk, before.pk)["descriptions"]["short"]
        batch = onboarding.stage(self.owner, self.ws.pk, "catalogue.csv", self.CSV.encode())
        found = batch.mapping["conventions"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["template"], "{label} {thread} x {length_mm}mm {strength} {finish}")
        self.assertEqual((found[0]["support"], found[0]["total"]), (7, 8))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("onboarding_batch", args=[self.ws.pk, batch.pk]))
        self.assertContains(page, "Description format found")
        self.client.post(reverse("onboarding_batch", args=[self.ws.pk, batch.pk]), {"action": "learn", "family": "bolt"})
        proposal = KnowledgeItem.objects.get(workspace=self.ws, kind="description", status="proposed")
        self.assertEqual(proposal.origin, "workbook")
        self.assertIn("not yet verified", proposal.reason)
        with self.assertRaises(ValidationError):
            knowledge.approve(self.owner, self.ws.pk, proposal.pk)            # the proposer cannot approve
        reviewer = get_user_model().objects.create_user("learn_reviewer")
        Membership.objects.create(workspace=self.ws, user=reviewer, role="employee",
                                  capabilities=["view", "approve", "approve_knowledge"])
        knowledge.approve(reviewer, self.ws.pk, proposal.pk)
        after = self.approve("BLT-4001", "bolt", {**BOLT, "material": "Steel", "strength": "8.8"})
        self.assertEqual(services.detail(self.owner, self.ws.pk, after.pk)["descriptions"]["short"],
                         "Bolt M10 x 30mm 8.8 Zinc plated")
        # The earlier approved record keeps the description it was approved with.
        self.assertEqual(services.detail(self.owner, self.ws.pk, before.pk)["descriptions"]["short"], before_short)

    def test_template_validation_for_configured_families(self):
        with self.assertRaises(ValidationError):
            knowledge.validate_template("{label} {supplier_code}", "short", "bolt")   # internal field
        with self.assertRaises(ValidationError):
            knowledge.validate_template("{label} only", "short", "bolt")
        self.assertTrue(knowledge.validate_template("{label} {thread} x {length_mm}", "short", "bolt"))
