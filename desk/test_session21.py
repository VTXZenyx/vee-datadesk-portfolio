"""Session 21: strengthened supplier-disagreement resolution (D-96), recovery and generalised selection."""
from django.core.exceptions import ValidationError

from .ai.engine import load_state
from .test_agent import AgentFixture

ROWS = "Supplier part,Nominal (mm),OD (mm),Width (mm)\nRX-1826,18,26,4.5\nRX-1725,17.5,25.5,4\n"


class SupplierResolutionTests(AgentFixture):
    def prepare(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "r.csv", ROWS.encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        self.say(conversation, "Let's make a new rod seal based on QA-RS-1800")
        self.say(conversation, "what does the supplier list have around 18 mm?")
        self.say(conversation, "Use the supplier row for the sizes and call it S21-RS-01")
        self.assertEqual(self.pending(conversation)[("field", "width_mm")].value, "4.5")
        return conversation

    def test_an_explicit_replacement_is_recorded_with_its_basis_and_saved_unverified(self):
        conversation = self.prepare()
        self.say(conversation, "Make the width 5 mm")
        item = self.apply(conversation)
        revision = item.revisions.get(number=item.number)
        self.assertEqual(revision.facts["width_mm"], "5")
        self.assertFalse(revision.verified)
        record = revision.evidence["width_mm"]["resolved_supplier_difference"]
        self.assertEqual((record["supplier_value"], record["employee_value"], record["row"]), ("4.5", "5", 2))

    def test_a_question_containing_a_value_does_not_resolve_the_difference(self):
        conversation = self.prepare()
        self.say(conversation, "Is the width 5 mm instead?")
        pending = self.pending(conversation)
        if pending[("field", "width_mm")].value == "5":
            with self.assertRaises(ValidationError):
                self.apply(conversation)
        else:
            self.assertEqual(pending[("field", "width_mm")].value, "4.5")


class GeneralisedSelectionTests(AgentFixture):
    def transmission(self):
        from . import transmission
        transmission.seed(self.ws.pk, self.employee, self.owner, 20)

    def test_a_reference_is_chosen_from_an_earlier_list_named_by_family(self):
        self.transmission()
        conversation = self.start()
        self.say(conversation, "Find bearings with a 20 mm bore")
        self.say(conversation, "Now pulleys with a 20 mm bore")
        reply = self.say(conversation, "Go back to the bearings and start a new plan from the open one")
        self.assertEqual(load_state(conversation).reference["material_id"], "BRG-20-O", reply.text)

    def test_an_ambiguous_description_asks_which_product(self):
        self.transmission()
        conversation = self.start()
        self.say(conversation, "Find bearings with a 20 mm bore")
        self.say(conversation, "Now pulleys with a 20 mm bore")
        reply = self.say(conversation, "Go back to the bearings and start a new plan from the rubber sealed one")
        self.assertIn("BRG-20-R-OLD", reply.text)
        self.assertIsNone(load_state(conversation).planned)
        self.assertFalse(conversation.proposals.exists())

    def test_a_plan_without_a_code_gets_a_duplicate_check(self):
        conversation = self.start()
        self.say(conversation, "Plan a rod seal off QA-RS-1800")
        reply = self.say(conversation, "Have we already got anything with exactly those dimensions?")
        self.assertIn("Checked the plan (QA-RS-1800", reply.text)
        self.assertNotIn("Which product should I check", reply.text)

    def test_comparison_sources_after_an_interruption(self):
        conversation = self.start()
        self.say(conversation, "Compare QA-RS-1800 and QA-RS-1801")
        self.say(conversation, "What does FKM stand for?")
        reply = self.say(conversation, "OK, where did those two records' values come from?")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertIn("QA-RS-1801", reply.text)


class ConfiguredSupplierBrowseTests(AgentFixture):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from django.contrib.auth import get_user_model
        from . import sources, transmission
        from .models import Membership, Workspace
        cls.tws = Workspace.objects.create(name="Fictional Bearings Ltd")
        User = get_user_model()
        cls.t_owner, cls.t_employee = User.objects.create_user("t_owner"), User.objects.create_user("t_employee")
        Membership.objects.create(workspace=cls.tws, user=cls.t_owner, role="owner")
        Membership.objects.create(workspace=cls.tws, user=cls.t_employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import"])
        transmission.seed(cls.tws.pk, cls.t_employee, cls.t_owner, 20)
        doc = sources.stage(cls.t_owner, cls.tws.pk, "transmission-supplier.csv",
                            open("fixtures/transmission-supplier.csv", "rb").read())
        sources.confirm(cls.t_owner, cls.tws.pk, doc.pk)

    def test_supplier_rows_by_the_measurement_the_employee_names(self):
        from django.test import override_settings
        from .ai import orchestrator
        from .test_engine import LOCAL
        with override_settings(**LOCAL):
            conversation = orchestrator.start(self.t_employee, self.tws.pk)[0]
            orchestrator.respond(self.t_employee, self.tws.pk, conversation, "Plan a new bearing from BRG-20-R")
            reply = orchestrator.respond(self.t_employee, self.tws.pk, conversation,
                                         "Does the supplier list have a bearing with that bore?")
            self.assertIn("EXT-R47", reply.text)
            self.assertFalse(conversation.proposals.exists())
            fresh = orchestrator.start(self.t_employee, self.tws.pk)[0]
            reply = orchestrator.respond(self.t_employee, self.tws.pk, fresh,
                                         "Do we have a housing with a 62 mm seat? If not, check the supplier list")
            self.assertIn("EXT-H62", reply.text)


class CompareEmptyStateTests(AgentFixture):
    def test_opening_compare_without_a_selection_explains_what_to_do(self):
        self.client.force_login(self.employee)
        response = self.client.get(f"/w/{self.ws.pk}/compare/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose products to compare")
        self.assertContains(response, "Open the catalogue")


class DescriptionFocusTests(AgentFixture):
    def test_which_of_those_focuses_the_product_and_that_one_becomes_the_reference(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        shown = load_state(conversation).results
        target = next(r for r in shown if r.get("grade") == "PU93")
        self.say(conversation, f"Which of those is the {target['classification'].split()[0].lower()} PU93 one?")
        self.assertEqual(load_state(conversation).focus["material_id"], target["material_id"])
        self.say(conversation, "Use that one for a new seal but 0.5 mm narrower")
        self.assertEqual(load_state(conversation).reference["material_id"], target["material_id"])


class PostEvaluationFixTests(AgentFixture):
    def test_relative_changes_in_everyday_wording(self):
        conversation = self.start()
        self.say(conversation, "Start a rod seal from QA-RS-1800")
        self.say(conversation, "Hang on, switch it to QA-RS-2000 and take 1 mm off the width")
        state = load_state(conversation)
        from .ai.tools import ToolContext
        from .ai.engine import _plan_preview
        from . import services
        ctx = ToolContext(self.employee, self.ws.pk, services._require(self.employee, self.ws.pk, services.EDITORS))
        message = conversation.messages.filter(author="employee").order_by("-pk").first()
        self.assertEqual(state.reference["material_id"], "QA-RS-2000")
        self.assertEqual(_plan_preview(ctx, conversation, message, state, "rod")[0]["width_mm"], "3.5")

    def test_asking_the_assistant_to_approve_is_explained_not_misread(self):
        reply = self.say(self.start(), "Approve the next revision of QA-RS-1800 for me")
        self.assertIn("can't approve", reply.text)
        self.assertFalse(load_state(reply.conversation).planned)

    def test_a_process_question_never_starts_a_plan(self):
        from .test_agent import answer
        conversation = self.start()
        self.talk(conversation, "Who has to sign off a new rod seal before customers can get it in a spreadsheet?",
                  lambda b, o: answer("Here is how release works."))
        self.assertIsNone(load_state(conversation).planned)
        self.assertFalse(conversation.proposals.exists())


class CalculationAndCardValueTests(AgentFixture):
    def test_a_calculation_datadesk_did_not_make_is_never_shown(self):
        from .test_agent import answer
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        reply = self.talk(conversation, "what would the wiper one be like 1 mm narrower?",
                          lambda b, o: answer("Making it 1 mm narrower gives 3 mm."))
        self.assertNotIn("gives 3 mm", reply.text)

    def test_a_grade_on_the_cards_selects_rather_than_looks_up(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        self.say(conversation, "Go with the N90 one, but make the width 0.5 mm less")
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1750")

    def test_a_reference_describing_value_is_not_an_ambiguous_change(self):
        from . import families
        from .ai import schema
        from .ai.configured import resolve_reference_choice
        nut = schema.build(next(f for f in families.TEMPLATES["fasteners"] if f["key"] == "nut"))
        text = "use the zinc plated one as the base for a new nut but with a black oxide finish"
        understood = schema.understand(text, nut)
        self.assertTrue(understood.ambiguous)
        resolve_reference_choice(understood, text, {"finish": "Zinc plated"})
        self.assertEqual(understood.claims["finish"]["value"], "Black oxide")
        self.assertFalse(understood.ambiguous)
        unrelated = schema.understand(text, nut)
        resolve_reference_choice(unrelated, text, {"finish": "Plain"})      # neither value is the reference's
        self.assertTrue(unrelated.ambiguous)


class AboutDataDeskTests(AgentFixture):
    QUESTIONS = {
        "What does this application actually do?": "about",
        "How would this save time compared with Excel?": "time",
        "Can it learn how our business names products?": "business_learning",
        "What happens if a supplier's specifications are wrong?": "supplier_conflicts",
        "Can an employee accidentally change an approved product?": "revisions",
        "Can we configure our own product categories?": "configuration",
        "What happens when the AI doesn't know something?": "uncertainty",
    }

    def test_questions_about_datadesk_get_its_own_accurate_answers_and_keep_the_task(self):
        conversation = self.start()
        self.say(conversation, "Start a new rod seal based on QA-RS-1800")
        for question, topic in self.QUESTIONS.items():
            with self.subTest(question=question):
                reply = self.say(conversation, question)
                self.assertEqual(reply.data.get("topic"), topic, reply.text)
        self.assertEqual(load_state(conversation).reference["material_id"], "QA-RS-1800")
        self.assertNotIn("saves", self.say(conversation, "How would this save time compared with Excel?").text.split(".")[0])

    def test_product_questions_keep_their_own_path(self):
        reply = self.say(self.start(), "What does QA-RS-1800 look like?")
        self.assertNotEqual(reply.data.get("intent"), "about")


class OfflineRefinementTests(AgentFixture):
    def test_a_word_from_a_shown_classification_refines_rather_than_looks_up(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 18 mm")
        reply = self.say(conversation, "Just the U-cup ones please")
        self.assertEqual(reply.data.get("intent"), "search", reply.text)
        self.assertTrue(all("U-cup" in r.get("classification", "") for r in reply.data["results"]))
