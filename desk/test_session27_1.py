"""Session 27.1: findings from operating every screen and from unfamiliar conversations."""
from decimal import Decimal

from django.urls import reverse

from . import families, profiles
from .ai.engine import load_state
from .catalogue import released_revisions
from .models import ExportProfile, Item
from .test_agent import AgentFixture
from .test_session25 import BearingsFixture
from .test_session26 import plan_facts


class AnswerTests(BearingsFixture):
    def test_what_a_customer_sees(self):
        conversation = self.start()
        reply = self.say(conversation, "what would a customer see for BRG-17-R?")
        self.assertIn("bore 17 mm", reply.text)
        self.assertNotIn("FIC-", reply.text)
        self.say(conversation, "copy BRG-17-R in C3, code BRG-17-R-Z")
        self.assertIn("Nothing until someone else has approved it", self.say(conversation, "what would a customer see?").text)

    def test_a_second_product_gets_its_own_conversation(self):
        conversation = self.start()
        self.say(conversation, "copy BRG-17-R in C3, code BRG-17-R-Z")
        reply = self.say(conversation, "start a pulley as well")
        self.assertEqual(reply.data["intent"], "switch_task")
        self.assertEqual(load_state(conversation).pending_create.value, "BRG-17-R-Z")


class CopyFromListTests(AgentFixture):
    def test_copy_the_first_one_keeps_its_other_sizes(self):
        conversation = self.start()
        first = self.say(conversation, "rod seals around 18 mm").data["results"][0]
        self.say(conversation, "copy the first one but 7 wide, code RS-271001")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual((pending.get("nominal_mm"), pending.get("outer_mm"), pending.get("width_mm")),
                         (first["dimensions"]["nominal_mm"], first["dimensions"]["outer_mm"], "7"))


class OwnerScreenTests(BearingsFixture):
    def test_an_export_layout_is_picked_not_typed(self):
        self.client.force_login(self.owner)
        url = reverse("export_profiles", args=[self.ws.pk])
        page = self.client.get(url, {"family": "bearing"})
        self.assertContains(page, "Heading in the workbook")
        self.assertNotContains(page, "supplier_code")
        self.client.post(url, {"action": "create", "family": "bearing", "audience": "customer", "name": "Distributor list", "heading_material_id": "Part number",
                               "pos_material_id": "2", "use_bore_mm": "1", "heading_bore_mm": "Bore (mm)", "pos_bore_mm": "1", "heading_width_mm": "Width"})
        made = ExportProfile.objects.get(workspace=self.ws)
        self.assertEqual([c["heading"] for c in made.columns], ["Bore (mm)", "Part number"])
        self.assertEqual(made.key, "distributor")
        self.assertContains(self.client.get(url, {"from": made.pk}), "New version of Distributor list")
        self.client.post(url, {"action": "create", "family": "bearing", "audience": "customer", "name": "Bad", "heading_material_id": "Part",
                               "use_supplier_code": "1", "heading_supplier_code": "Supplier"})
        self.assertEqual(ExportProfile.objects.count(), 1)          # a field the audience may not receive is still refused
        self.assertNotEqual(profiles.new_key(self.ws.pk, "Distributor list"), made.key)

    def test_a_family_is_described_without_internal_names(self):
        self.client.force_login(self.owner)
        row = lambda n, **v: {f"fields-{n}-{k}": x for k, x in v.items()}
        self.client.post(reverse("family_new", args=[self.ws.pk]), {
            "label": "Ball valve", "version": "0", "description": "{label} {Bore} mm", "comparisons": "Face to face > Bore",
            "fields-TOTAL_FORMS": "3", "fields-INITIAL_FORMS": "0", "fields-MIN_NUM_FORMS": "1", "fields-MAX_NUM_FORMS": "11",
            **row(0, label="Bore", kind="decimal", unit="mm", access="public", required="on", reuse="on"),
            **row(1, label="Face to face", kind="decimal", unit="mm", access="public", reuse="on", depends_on="Bore"),
            **row(2, label="Body", kind="choice", access="public", choices="Brass, Steel", reuse="on")})
        spec = families.spec("ball_valve")
        self.assertIsNotNone(spec)
        self.assertEqual([f["key"] for f in spec["fields"]], ["bore_mm", "face_to_face_mm", "body"])
        self.assertEqual(spec["description"], "{label} {bore_mm} mm")
        self.assertEqual((spec["rules"][0]["field"], spec["rules"][0]["than"]), ("face_to_face_mm", "bore_mm"))
        self.assertEqual(spec["fields"][1]["depends_on"], ["bore_mm"])

    def test_the_review_queue_and_sales_overview_say_what_each_product_is(self):
        from . import overview
        self.client.force_login(self.owner)
        # Session 28: a named product. `.first()` ordered by a random UUID and sometimes chose a draft without a construction.
        item = Item.objects.get(workspace=self.ws, material_id="BRG-17-M")
        Item.objects.filter(pk=item.pk).update(status="review")
        row = next(r for r in overview.review_queue(self.owner, self.ws.pk) if r["id"] == item.pk)
        self.assertIn("Deep groove", row["details"])
        self.assertIn("bore 17 mm", row["details"])          # numbers say which size they are
        self.assertTrue(released_revisions(self.ws.pk).exists())


class UnfamiliarWordingTests(BearingsFixture):
    def test_yes_after_did_you_mean(self):
        conversation = self.start()
        self.assertIn("BRG-17-M", self.say(conversation, "tell me about BRG-17M").text)
        self.assertIn("Metal shielded", self.say(conversation, "yeah that one").text)

    def test_questions_an_owner_asks(self):
        for text, said in (("can you use our own excel file?", "Business setup"), ("what happens if the AI goes down?", "keep working"),
                           ("what if it gets something wrong?", "someone else approves"), ("can I see who changed what?", "Every product page")):
            with self.subTest(text):
                self.assertIn(said, self.say(self.start(), text).text)

    def test_several_sizes_are_several_products(self):
        conversation = self.start()
        reply = self.say(conversation, "new pulley like PLY-30-5-20 with teeth 32, 34 and 36")
        self.assertIn("one product at a time", reply.text)
        self.say(conversation, "ok first one is PLY-32-5-20")
        self.assertEqual(load_state(conversation).pending_create.value, "PLY-32-5-20")


class ClosestTests(AgentFixture):
    def test_every_stated_size_counts(self):
        conversation = self.start()
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        self.say(conversation, f"rod seals with nominal {facts['nominal_mm']}, outer {facts['outer_mm']}, width 99")
        reply = self.say(conversation, "what's closest?")
        self.assertIn("instead of 99", reply.text)

    def test_copy_means_the_whole_product_and_a_straight_copy_undoes_changes(self):
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000 at 7.5 wide")
        self.say(conversation, "RS-271010")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual((pending.get("outer_mm"), pending.get("width_mm")), (facts["outer_mm"], "7.5"))

    def test_a_situation_then_a_question_starts_nothing(self):
        conversation = self.start()
        self.say(conversation, "customer has an old QA-RS-4000, do we still make it?")
        self.assertIsNone(load_state(conversation).planned)

    def test_the_approval_on_record(self):
        self.assertIn("was approved by", self.say(self.start(), "who approved QA-RS-4000?").text)


class CatalogueImportTests(BearingsFixture):
    def test_a_list_without_a_type_column_can_be_imported(self):
        from . import onboarding
        data = b"Part No,Bore dia,Outside,Wide,Clearance,Closure,Vendor code\n0001,15,35,11,CN,Open,V1\n0002,15,35,11,CN,Purple,V2\n,15,35,11,CN,Open,V3\n"
        batch = onboarding.stage(self.owner, self.ws.pk, "bearings.csv", data)
        self.assertEqual(batch.mapping["every"], "bearing")
        self.assertEqual([r["family"] for r in batch.rows], ["bearing"] * 3)
        self.assertFalse(batch.rows[0]["errors"], batch.rows[0])
        self.assertIn("Purple", " ".join(batch.rows[1]["errors"]))
        self.assertEqual(batch.rows[2]["errors"], ["No product code."])
        columns = batch.mapping["columns"]
        chosen = onboarding.stage(self.owner, self.ws.pk, "bearings.csv", data, {int(k): v for k, v in columns.items()}, every="")
        self.assertIn("Choose above", chosen.rows[0]["errors"][-1])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("onboarding_batch", args=[self.ws.pk, batch.pk])), "Every row is a")
        onboarding.confirm(self.owner, self.ws.pk, batch.pk)
        self.assertEqual(Item.objects.get(workspace=self.ws, material_id="0001").status, "historical")


class ChangeOrTotalTests(AgentFixture):
    """"OD 1.5 less" had planned an outer diameter of 1.5 mm."""

    def test_the_size_of_a_change_is_never_the_new_size(self):
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        outer = Decimal(facts["outer_mm"])
        for text in ("OD 1.5 less", "drop the OD 1.5", "1.5 off the OD", "OD reduced by 1.5", "outside 1.5 under", "take the OD down 1.5"):
            with self.subTest(text):
                conversation = self.start()
                self.say(conversation, f"copy QA-RS-4000 with the {text}")
                self.assertEqual(Decimal(plan_facts(self, conversation)["outer_mm"]), outer - Decimal("1.5"))
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000")
        self.say(conversation, "and the width 1 up")
        self.assertEqual(Decimal(plan_facts(self, conversation)["width_mm"]), Decimal(facts["width_mm"]) + 1)
        self.say(conversation, f"drop the OD to {outer - 3}")
        self.assertEqual(Decimal(plan_facts(self, conversation)["outer_mm"]), outer - 3)

    def test_a_size_far_from_the_reference_is_questioned(self):
        reply = self.say(self.start(), "copy QA-RS-4000 with outer diameter 3")
        self.assertIn("is far from QA-RS-4000's", reply.text)
        self.assertNotIn("far from", self.say(self.start(), "copy QA-RS-4000 with width 7").text)

    def test_words_about_a_classification_are_not_a_classification(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000")
        self.say(conversation, "the classification's wrong on mine, should be wiper")
        self.assertNotIn("wrong", str(plan_facts(self, conversation)))


class WithheldValueTests(BearingsFixture):
    def test_why_a_dependent_value_is_empty(self):
        conversation = self.start()
        self.say(conversation, "copy PLY-30-5-20 with 34 teeth")
        self.assertIn("isn't copied", self.say(conversation, "why's the outside diameter empty?").text)

    def test_ordinary_words_with_an_s_stay_readable_and_names_do_not(self):
        from .ai.projection import Mask, masked_words
        words, _numbers = masked_words("shaft's 15, Harrison's 35, what goes between?", Mask(self.ws.pk))
        self.assertIn("shaft's", words)
        self.assertIn("goes", words)
        self.assertNotIn("arrison", words)

    def test_removing_a_filter_that_is_not_there(self):
        self.assertIn("no filter", self.say(self.start(), "remove the open filter").text)


class FinalSetFindingsTests(BearingsFixture):
    """Causes behind the misses of the untouched Session 27.1 run (measured first, then corrected)."""

    def test_any_value_takes_the_condition_away(self):
        conversation = self.start()
        self.say(conversation, "17 bore bearings")
        self.assertEqual(len(self.say(conversation, "the open ones").data["results"]), 1)
        self.assertEqual(len(self.say(conversation, "actually any closure").data["results"]), 3)

    def test_what_are_you_waiting_for_is_about_the_product_in_progress(self):
        conversation = self.start()
        self.say(conversation, "copy BRG-17-M in C3, code BRG-17-M-W")
        self.assertIn("supplier reference", self.say(conversation, "what are you still waiting on me for?").text)

    def test_why_a_value_does_not_carry_over(self):
        self.assertIn("depends on its tooth count", self.say(self.start(), "why doesn't the outside diameter carry over when I change the tooth count?").text)

    def test_initials_and_business_spelling(self):
        from .ai import query
        words = query.lexicon(self.ws.pk)["bearing"]
        self.assertEqual([c.values for c in query.read("17 bore ms", words).query.conditions if c.field == "seal_type"], [("Metal shielded",)])


class SecondSetFindingsTests(AgentFixture):
    def test_a_corrected_code_replaces_the_code(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000 as RS-272001")
        self.say(conversation, "sorry, that should be RS-272002")
        self.assertEqual(load_state(conversation).pending_create.value, "RS-272002")
        self.assertTrue({"nominal_mm", "outer_mm", "width_mm"} <= {k[1] for k in self.pending(conversation)})

    def test_undo_that_last_one(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000")
        before = dict(plan_facts(self, conversation))
        self.say(conversation, "width 7")
        reply = self.say(conversation, "undo that last one")
        self.assertNotIn("at that position", reply.text)
        self.assertEqual(plan_facts(self, conversation)["width_mm"], before["width_mm"])

    def test_same_in_every_way_except(self):
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        conversation = self.start()
        self.say(conversation, "Set up RS-272003. Same as QA-RS-4000 in every way except a 7 wide")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual((pending.get("outer_mm"), pending.get("width_mm")), (facts["outer_mm"], "7"))

    def test_how_a_value_can_be_trusted(self):
        self.assertIn("was approved by", self.say(self.start(), "how do I know the width on QA-RS-4000 is right?").text)


class OwnerQuestionTests(BearingsFixture):
    def test_more_questions_an_owner_asks(self):
        for text, said in (("Can it detect duplicates?", "differ in one value"), ("Can it tell us when information is missing?", "still needs"),
                           ("How does it know where a technical value came from?", "supplier document and row"), ("Is our data used to train the AI?", "doesn't train")):
            with self.subTest(text):
                self.assertIn(said, self.say(self.start(), text).text)

    def test_same_bearing_but_is_a_new_product(self):
        conversation = self.start()
        self.say(conversation, "tell me about BRG-17-R")
        self.say(conversation, "ok same bearing but C3")
        self.assertEqual(plan_facts(self, conversation)["clearance"], "C3")


class FamilyEditorWordsTests(BearingsFixture):
    def test_an_existing_family_is_shown_in_words_and_saves_unchanged(self):
        from .family_forms import FamilyFieldForm, FamilyForm
        spec = families.spec("bearing")
        shown = FamilyForm.initial_for(spec)
        self.assertNotIn("_mm", shown["description"] + shown["comparisons"])
        keys = {f["key"]: f["label"] for f in spec["fields"]}
        self.assertEqual(FamilyForm.template(shown["description"], keys), spec["description"])
        self.assertEqual([(r["field"], r["than"]) for r in FamilyForm.rules(shown["comparisons"], keys)], [(r["field"], r["than"]) for r in spec.get("rules", [])])
        self.assertNotIn("_mm", " ".join(FamilyFieldForm.initial_for(f, spec)["depends_on"] for f in spec["fields"]))

    def test_a_reply_that_quotes_a_product_is_labelled_as_such(self):
        from .templatetags.desk_extras import names_product
        self.assertTrue(names_product("00002182 has a 29 mm outside diameter"))
        self.assertTrue(names_product("BRG-17-R is sealed"))
        self.assertFalse(names_product("Generally, a buffer seal protects the main seal from pressure peaks."))
