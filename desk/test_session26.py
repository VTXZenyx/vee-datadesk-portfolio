"""Session 26: one typed catalogue query, the roles of typed codes, and the failure classes S25-53 to S25-65.

Every test here fails on the Session 25 code (checked on the tag's behaviour or by removing the rule)."""
from decimal import Decimal

from django.conf import settings as conf

from . import sources
from .ai import answers, query as q
from .ai.engine import load_state
from .ai.extract import extract
from .catalogue import released_revisions
from .models import Item
from .test_agent import AgentFixture
from .test_session25 import FastenerFixture
from .test_session24 import BearingsFixture


def codes(reply):
    return [r["material_id"] for r in reply.data.get("results") or []]


class SealQueryTests(AgentFixture):
    """The seals and gaskets catalogue through the typed query (D-153)."""

    def rows(self, family="rod"):
        return {r.item.material_id: r.facts for r in released_revisions(self.ws.pk).filter(item__family=family)}

    def ask(self, *turns):
        conversation = self.start()
        for text in turns:
            reply = self.say(conversation, text)
        return conversation, reply

    def test_an_exclusion_is_never_applied_the_wrong_way_round(self):
        rows = self.rows()
        grade, size = next((f["grade"], f["nominal_mm"]) for f in rows.values() if any(
            o["nominal_mm"] == f["nominal_mm"] and o["grade"] != f["grade"] for o in rows.values()))
        expected = {c for c, f in rows.items() if Decimal(f["nominal_mm"]) == Decimal(size) and f["grade"] != grade}
        for text in (f"{size} mm rod seals, anything but {grade}", f"rod seals for a {size} rod that aren't {grade}",
                     f"{size} mm rod seals except {grade}", f"rod seals, {size} nominal, no {grade}"):
            with self.subTest(text=text):
                _c, reply = self.ask(text)
                self.assertTrue(codes(reply))
                self.assertLessEqual(set(codes(reply)), expected)
                self.assertIn(f"not {grade}", reply.text)

    def test_stated_width_is_a_condition(self):
        rows = self.rows()
        code, facts = next(iter(rows.items()))
        _c, reply = self.ask(f"rod seals for a {facts['nominal_mm']} rod, {facts['width_mm']} thick")
        self.assertIn(code, [c for c, f in rows.items() if f["width_mm"] == facts["width_mm"]])
        self.assertTrue(all(r["dimensions"]["width_mm"] == facts["width_mm"] for r in reply.data["results"]))
        _c, missing = self.ask(f"rod seals for a {facts['nominal_mm']} rod, {Decimal(facts['width_mm']) + Decimal('0.37')} thick")
        self.assertIn("None of the approved rod seals", missing.text)
        self.assertTrue(missing.data["exact_missing"])

    def test_an_unknown_word_leaves_the_message_to_the_other_paths(self):
        conversation = self.start()
        state = load_state(conversation)

        class Ctx:
            workspace, user, role = self.ws.pk, self.employee, "operator"
        for text in ("new rod seal 18 mm", "what do rod seals cost", "18 mm rod seals for hydraulic oil", "copy QA-RS-1800",
                     "rod seals for XQ-9981"):
            with self.subTest(text=text):
                self.assertIsNone(answers.interpret(Ctx, text, state))

    def test_spelling_is_corrected_only_to_the_business_words(self):
        rows = self.rows()
        kind = next(f["classification"] for f in rows.values() if "iper" in f["classification"])
        _c, reply = self.ask("wipper seals")
        self.assertTrue(codes(reply))
        self.assertTrue(all(q.squash(r["classification"]) == q.squash(kind) for r in reply.data["results"]))
        self.assertIn("I read “wipper” as “wiper”.", reply.data["notes"])

    def test_a_question_about_the_grade_states_no_grade(self):
        for text in ("what's the grade on that?", "what grades do we do?", "which grade is it"):
            with self.subTest(text=text):
                self.assertNotIn("grade", extract(text)["claims"])
        self.assertEqual(extract("grade N90 please")["claims"]["grade"]["value"], "N90")

    def test_a_planned_value_question_is_answered_from_the_plan(self):
        conversation, reply = self.ask("new rod seal based on QA-RS-1800", "hang on, what grade is that?")
        self.assertEqual(reply.data["intent"], "plan_value")
        self.assertIn(self.rows()["QA-RS-1800"]["grade"], reply.text)
        self.assertEqual(load_state(conversation).planned["reference"]["material_id"], "QA-RS-1800")


class SealRequestTests(AgentFixture):
    """The role of every typed code (D-154) and corrections, through to the applied draft."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(cls.owner, cls.ws.pk, path.name, path.read_bytes())
        sources.confirm(cls.owner, cls.ws.pk, document.pk)

    def facts(self, conversation):
        self.apply(conversation)
        conversation.refresh_from_db()
        item = conversation.item
        return item, item.revisions.get(number=item.number)

    def test_any_verb_of_copying_uses_the_named_product_and_the_new_code(self):
        base = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        for i, text in enumerate(("replicate QA-RS-1800 with the width up by 0.5 and number it S26-A{}",
                                  "new seal copying QA-RS-1800, 0.5 mm wider, S26-A{}",
                                  "I want QA-RS-1800 but 0.5 mm wider, code S26-A{}")):
            with self.subTest(text=text):
                conversation = self.start()
                self.say(conversation, text.format(i))
                item, head = self.facts(conversation)
                self.assertEqual(item.material_id, f"S26-A{i}")
                self.assertEqual(item.reference.item.material_id, "QA-RS-1800")
                self.assertEqual(Decimal(head.facts["width_mm"]), Decimal(base["width_mm"]) + Decimal("0.5"))
                self.assertFalse(head.verified)

    def test_everything_else_stays_keeps_the_references_sizes_and_never_an_earlier_change(self):
        base = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        conversation = self.start()
        self.say(conversation, "new seal from QA-RS-1800, outer diameter 27.5")
        self.say(conversation, "6 wide, everything else stays the same")
        self.say(conversation, "call it S26-KEEP")
        _item, head = self.facts(conversation)
        self.assertEqual((head.facts["outer_mm"], head.facts["width_mm"], head.facts["nominal_mm"]),
                         ("27.5", "6", base["nominal_mm"]))

    def test_the_number_after_not_is_the_one_replaced(self):
        for text, field, value in (("9 not 9.5 wide", "width_mm", "9"), ("33 instead of 34 OD", "outer_mm", "33"),
                                   ("width 9 rather than 9.5", "width_mm", "9")):
            with self.subTest(text=text):
                claims = extract(text)["claims"]
                self.assertEqual(claims[field]["value"], value)
                start, end = claims[field]["span"]
                self.assertEqual(text[start:end], value)

    def test_a_percentage_is_never_a_size(self):
        self.assertNotIn("width_mm", extract("make the width 10% bigger")["claims"])
        base = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        conversation = self.start()
        self.say(conversation, "new seal from QA-RS-1800")
        reply = self.say(conversation, "make it 10% wider")
        wanted = format((Decimal(base["width_mm"]) * Decimal("1.1")).normalize(), "f")
        self.assertEqual(reply.data["suggestions"], [f"Width {wanted} mm"])
        self.assertFalse(conversation.proposals.exists())

    def test_a_supplier_part_alone_names_its_row_and_its_material_is_offered_not_imported(self):
        conversation = self.start()
        reply = self.say(conversation, "use RX-2028 to set up S26-ROW")
        item, head = self.facts(conversation)
        self.assertEqual(item.material_id, "S26-ROW")
        self.assertEqual((head.facts["nominal_mm"], head.facts["outer_mm"]), ("20", "28"))
        self.assertIn("PU93", reply.text)
        self.assertNotIn("grade", head.facts)

    def test_supplier_rows_by_a_size_without_a_unit(self):
        reply = self.say(self.start(), "what does the supplier have for a 22 rod seal?")
        self.assertEqual(reply.data["sources"][0]["values"]["supplier"], "RX-2230")
        self.assertEqual(len(reply.data["sources"]), 1)

    def test_three_questions_in_one_message_are_all_answered(self):
        reply = self.say(self.start(), "do we have any 20 mm rod seals, does the supplier do one, and what would I have to give you for "
                                       "a new one?")
        self.assertEqual(reply.data["objectives_done"], ["search", "supplier", "needs"])
        self.assertIn("RX-2028", reply.text)
        self.assertIn("drawing", reply.text)

    def test_what_a_new_product_needs(self):
        conversation = self.start()
        reply = self.say(conversation, "I'm thinking of adding a gasket - what will you want from me?")
        self.assertIn("pack quantity", reply.text)
        self.assertFalse(Item.objects.filter(workspace=self.ws, status="draft", material_id="").exists())

    def test_customer_exports_are_explained_not_confused_with_a_lookup(self):
        reply = self.say(self.start(), "stick QA-RS-1800 in the customer spreadsheet please")
        self.assertEqual(reply.data["intent"], "action")
        self.assertIn("export permission", reply.text)


class FastenerQueryTests(FastenerFixture):
    def rows(self, family):
        return {r.item.material_id: r.facts for r in released_revisions(self.fws.pk).filter(item__family=family)}

    def test_results_are_never_ordered_by_a_restricted_number(self):
        """A nut's only decimal besides its pitch is the restricted cost: ordering by it would disclose it."""
        self.assertNotIn("cost", q.leading_sizes("nut"))
        _c, replies = self.chat("M10 nuts")
        shown = codes(replies[0])
        self.assertEqual(shown, sorted(shown))
        for words in q.lexicon(self.fws.pk).values():
            self.assertFalse({"cost", "supplier_code"} & set(words.fields))

    def test_exclusion_alternatives_and_limits(self):
        bolts = self.rows("bolt")
        _c, (reply,) = self.chat("M10 bolts that aren't plain")
        self.assertTrue(codes(reply))
        self.assertTrue(all(bolts[c]["finish"] != "Plain" and bolts[c]["thread"] == "M10" for c in codes(reply)))
        _c, (reply,) = self.chat("M10 or M12 bolts over 20 and up to 60 long")
        self.assertTrue(codes(reply))
        self.assertTrue(all(bolts[c]["thread"] in ("M10", "M12") and 20 < float(bolts[c]["length_mm"]) <= 60 for c in codes(reply)))

    def test_extremes_counts_and_attributes_over_the_catalogue(self):
        m10 = {c: f for c, f in self.rows("bolt").items() if f["thread"] == "M10"}
        longest = max(float(f["length_mm"]) for f in m10.values())
        _c, (reply,) = self.chat("what's the longest M10 bolt we've got?")
        self.assertTrue(all(c in reply.text for c in [c for c, f in m10.items() if float(f["length_mm"]) == longest][:5]), reply.text)
        _c, (reply,) = self.chat("how many M10 bolts do we have?")
        self.assertIn(f"{len(m10)} approved bolt", reply.text)
        _c, (reply,) = self.chat("what pitch are our M10 bolts?")
        self.assertIn("pitch 1.5 mm", reply.text)

    def test_a_shared_word_includes_every_value_and_says_so(self):
        _c, (reply,) = self.chat("stainless M10 bolts")
        self.assertTrue(any("Stainless A2 or Stainless A4" in n for n in reply.data["notes"]))

    def test_refining_by_removal_survives_into_the_next_question(self):
        bolts = self.rows("bolt")
        _c, replies = self.chat("M10 bolts", "leave the plain ones out", "which is the shortest?")
        expected = [c for c, f in bolts.items() if f["thread"] == "M10" and f["finish"] != "Plain"]
        shortest = min(float(bolts[c]["length_mm"]) for c in expected)
        self.assertTrue(any(c in replies[2].text for c in expected if float(bolts[c]["length_mm"]) == shortest), replies[2].text)
        self.assertFalse([c for c in bolts if c in replies[2].text.split() and bolts[c]["finish"] == "Plain"])


class BearingRequestTests(BearingsFixture):
    def test_a_value_after_as_is_not_a_product_code(self):
        self.assertNotIn("material_id", extract("copy BRG-25-O as a C3")["claims"])
        self.assertEqual(extract("copy BRG-25-O as BRG-25-X")["claims"]["material_id"]["value"], "BRG-25-X")

    def test_a_choice_kept_as_it_was_withdraws_the_change(self):
        conversation = self.start()
        self.say(conversation, "new bearing based on BRG-20-O with C3 clearance")
        self.say(conversation, "actually keep the clearance as it was")
        self.say(conversation, "code S26-CLR")
        self.apply(conversation)
        conversation.refresh_from_db()
        head = conversation.item.revisions.get(number=conversation.item.number)
        recorded = released_revisions(self.ws.pk).get(item__material_id="BRG-20-O").facts["clearance"]
        self.assertEqual(head.facts["clearance"], recorded)

    def test_a_restored_choice_withdraws_a_prepared_suggestion(self):
        conversation = self.start()
        self.say(conversation, "new bearing based on BRG-20-O with C3 clearance, code S26-CLR2")
        self.assertIn(("field", "clearance"), self.pending(conversation))
        self.say(conversation, "leave the clearance how it was")
        self.assertNotIn(("field", "clearance"), self.pending(conversation))

    def test_supplier_row_by_item_number_fills_the_whole_row(self):
        conversation = self.start()
        self.say(conversation, "set up a pulley from EXT-P36, code S26-PLY")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items() if k[0] == "field"}
        self.assertEqual((pending.get("teeth"), pending.get("bore_mm"), pending.get("outer_mm")), ("36", "20", "57.3"))
        self.apply(conversation)
        conversation.refresh_from_db()
        self.assertEqual(conversation.item.family, "pulley")

    def test_described_comparison_with_nothing_shown(self):
        reply = self.say(self.start(), "how do the open and shielded 17 mm bearings differ?")
        self.assertEqual({r["material_id"] for r in reply.data["compared"]}, {"BRG-17-O", "BRG-17-M"})

    def test_returning_to_a_list_and_asking_about_it(self):
        conversation = self.start()
        housings = codes(self.say(conversation, "show me the housings"))
        self.say(conversation, "now the 25 bore bearings")
        reply = self.say(conversation, "go back to the housings - what's the seat on the flange one?")
        self.assertIn("seat diameter 52", reply.text)
        self.assertEqual([r["material_id"] for r in load_state(conversation).results], housings)

    def test_a_correction_moves_the_reference_and_keeps_the_change(self):
        conversation = self.start()
        self.say(conversation, "base one on BRG-17-O, C3 clearance")
        reply = self.say(conversation, "no, off BRG-17-M")
        self.assertIn("based on BRG-17-M", reply.text)
        self.assertIn("clearance class C3", reply.text)

    def test_an_unknown_word_never_turns_an_exclusion_round(self):
        rows = {r.item.material_id: r.facts for r in released_revisions(self.ws.pk).filter(item__family="bearing")}
        for text in ("popular 20 bore bearings that aren't open", "20 bore bearings nobody complains about, not open"):
            with self.subTest(text=text):
                reply = self.say(self.start(), text)
                self.assertFalse([c for c in codes(reply) if rows[c]["seal_type"] == "Open"], reply.text)
                self.assertTrue(reply.data.get("intent") == "clarify" or "I didn't use" in reply.text, reply.text)


class QuestionsNeverChangeProductsTests(BearingsFixture):
    """S26-04/05: found in the long conversations. A question or an exclusion never becomes a value or a new product."""

    def plan(self, *turns):
        conversation = self.start()
        replies = [self.say(conversation, t) for t in turns]
        return conversation, replies

    def test_questions_leave_the_plan_exactly_as_it_was(self):
        conversation, _r = self.plan("new bearing based on BRG-20-O")
        before = load_state(conversation).planned
        for text in ("does a C3 clearance change the bore?", "how are housings usually coded?", "what would the width be?",
                     "what's our biggest bearing?", "is BRG-17-O ok to copy?", "which ones are rubber sealed?",
                     "does the supplier have one in C3?", "who signs this off?", "did you save it?"):
            with self.subTest(text=text):
                self.say(conversation, text)
                self.assertEqual(load_state(conversation).planned, before)
                self.assertFalse(conversation.proposals.exists())

    def test_an_excluded_value_is_never_suggested(self):
        conversation, _r = self.plan("new bearing based on BRG-20-O, code S26-EXCL")
        for text in ("exclude rubber sealed", "not metal shielded"):
            self.say(conversation, text)
            self.assertNotIn(("field", "seal_type"), self.pending(conversation), text)
        self.say(conversation, "rubber sealed instead of open")
        self.assertEqual(self.pending(conversation)[("field", "seal_type")].value, "Rubber sealed")

    def test_a_bare_number_corrects_the_value_just_given_and_survives_a_rollover(self):
        from .ai import orchestrator
        conversation, replies = self.plan("new pulley based on PLY-24-5-15", "make the bore 17", "no wait, 16")
        self.assertIn("Bore is now 16 mm", replies[2].text)
        continued = orchestrator.continue_from(self.employee, self.ws.pk, conversation)[0]
        reply = self.say(continued, "what have we got so far?")
        self.assertIn("bore 16 mm", reply.text)
        self.assertIn("PLY-24-5-15", reply.text)
        self.say(continued, "code S26-ROLL")
        self.apply(continued)
        continued.refresh_from_db()
        self.assertEqual(continued.item.revisions.get(number=continued.item.number).facts["bore_mm"], "16")

    def test_another_family_while_suggestions_wait_never_crashes_or_changes_them(self):
        conversation, _r = self.plan("new bearing based on BRG-20-O, code S26-CROSS")
        before = {k: p.value for k, p in self.pending(conversation).items()}
        reply = self.say(conversation, "make me a housing from it, call it S26-HSG")
        self.assertEqual(reply.data["intent"], "switch_task")
        self.assertEqual({k: p.value for k, p in self.pending(conversation).items()}, before)

    def test_small_talk_words_are_not_search_conditions(self):
        conversation, replies = self.plan("hiya, after some 20 bore bearings", "not the open one", "which is sealed?")
        self.assertNotIn("BRG-20-O", codes(replies[1]))
        self.assertIn("BRG-20-R", replies[2].text)

    def test_a_question_is_not_the_answer_to_which_reference(self):
        conversation, replies = self.plan("bearings with a 20 bore", "start a new bearing from the 20 mm one")
        self.assertEqual(replies[1].data["intent"], "clarify")
        self.say(conversation, "what did we call the last one?")
        self.assertFalse((load_state(conversation).planned or {}).get("reference"))

    def test_a_plan_without_a_product_type_lives_for_one_answer(self):
        """S26-08: a pulley's code and supplier reference, given before any type was known, ended up on a bearing."""
        conversation = self.start()
        self.say(conversation, "I need to add something new")
        self.say(conversation, "the supplier's code is FIC-P40")
        self.say(conversation, "show me the bearings with a 25 bore")
        self.say(conversation, "new bearing based on BRG-25-R with C3 clearance")
        state = load_state(conversation)
        self.assertFalse((state.planned or {}).get("material_id"))
        self.say(conversation, "code S26-TYPE")
        self.assertEqual(self.pending(conversation)[("create", "create")].value, "S26-TYPE")
        self.assertNotIn(("field", "supplier_code"), self.pending(conversation))

    def test_a_suppliers_code_is_never_the_new_products_code(self):
        for text in ("the supplier's code is NBS-77001", "their code is NBS-77001", "put NBS-77001 as the supplier ref"):
            with self.subTest(text=text):
                self.assertNotIn("material_id", extract(text)["claims"])
        conversation, _r = self.plan("new bearing based on BRG-20-O, code S26-SUPC", "put FIC-NEW-9 as the supplier ref")
        pending = self.pending(conversation)
        self.assertEqual(pending[("field", "supplier_code")].value, "FIC-NEW-9")
        self.assertEqual(pending[("create", "create")].value, "S26-SUPC")

    def test_the_product_on_screen_is_what_a_copy_is_made_from(self):
        conversation, replies = self.plan("show me BRG-17-R", "could you make a copy with C3 clearance")
        self.assertIn("based on BRG-17-R", replies[1].text)
        self.assertIn("clearance class C3", replies[1].text)

    def test_differences_cover_every_product_shown(self):
        _c, replies = self.plan("bearings with a 17 bore", "what's the difference between them?")
        for code in ("BRG-17-M", "BRG-17-O", "BRG-17-R"):
            self.assertIn(code, replies[1].text)

    def test_a_supplier_row_against_our_record(self):
        _c, replies = self.plan("how's the supplier's 20 mm bearing different from our BRG-20-R?")
        self.assertIn("clearance class C3 from the supplier", replies[0].text)
        self.assertIn("CN", replies[0].text)

    def test_an_ordinary_word_is_never_repaired_away(self):
        _c, replies = self.plan("show me the housings", "which has the largest hole?")
        self.assertNotIn("I read", " ".join(replies[1].data.get("notes") or []))

    def test_the_suppliers_row_by_number_applies(self):
        conversation, _r = self.plan("set up a new bearing from the supplier's EXT-R47 row, code S26-R47")
        self.assertEqual(self.pending(conversation)[("field", "supplier_code")].value, "FIC-X47")
        self.apply(conversation)
        conversation.refresh_from_db()
        self.assertEqual(conversation.item.revisions.get(number=conversation.item.number).facts["clearance"], "C3")


class FuzzFindingsTests(FastenerFixture):
    """Found by property fuzzing (.local/s26/fuzz.py: generated messages, independent invariants)."""

    def read(self, text, family="bolt"):
        return {(c.field, c.op, tuple(str(v) for v in c.values)) for c in q.read(text, q.lexicon(self.fws.pk)[family]).query.conditions}

    def test_an_exclusion_ends_where_the_next_detail_starts(self):
        self.assertEqual(self.read("bolts not plain, 30 long"), {("finish", "not_in", ("Plain",)), ("length_mm", "in", ("30",))})
        self.assertEqual(self.read("bolts not zinc or black"), {("finish", "not_in", ("Zinc plated", "Black oxide"))})
        self.assertEqual(self.read("M10 bolts without steel, M10"), {("thread", "in", ("M10",)), ("material", "not_in", ("Steel",))})

    def test_a_field_name_does_not_end_an_exclusion(self):
        for text in ("leave out the grade 8.8 ones", "anything but class 8.8", "exclude the strength 8.8 ones"):
            with self.subTest(text=text):
                self.assertEqual(self.read(text), {("strength", "not_in", ("8.8",))})

    def test_two_named_sizes_are_not_one_list(self):
        self.assertEqual(self.read("washers inner diameter 10.5, 30 mm outer", "washer"),
                         {("inner_mm", "in", ("10.5",)), ("outer_mm", "in", ("30",))})

    def test_a_withdrawn_value_is_never_the_base_of_a_later_change(self):
        from .test_agent import AGENT
        code = released_revisions(self.fws.pk).filter(item__family="bolt").first().item.material_id
        length = Decimal(released_revisions(self.fws.pk).get(item__material_id=code).facts["length_mm"])
        conversation, replies = self.chat(f"new bolt based on {code}", "length should be 999", "keep the length as it was", "length up by 0.5")
        self.assertIn(f"Length is now {(length + Decimal('0.5')).normalize():f} mm", replies[3].text)

    def test_a_change_after_a_list_question_still_changes_the_plan(self):
        code = released_revisions(self.fws.pk).filter(item__family="bolt").first().item.material_id
        conversation, replies = self.chat(f"new bolt based on {code}", "length should be 999", "how many nuts do we have?", "keep the length as it was")
        self.assertNotIn("999", replies[3].text)


class SealChangeWordsTests(AgentFixture):
    def test_up_and_down_by_are_changes_for_seals_too(self):
        base = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        conversation = self.start()
        self.say(conversation, "new seal based on QA-RS-1800")
        self.say(conversation, "width up by 0.5")
        self.say(conversation, "code S26-UP")
        self.assertEqual(Decimal(self.pending(conversation)[("field", "width_mm")].value), Decimal(base["width_mm"]) + Decimal("0.5"))


class FuzzFindingsMoreTests(BearingsFixture):
    def test_tooth_count_is_a_field_not_a_question(self):
        reading = q.read("pulleys tooth count 24, 47.7 mm outer diameter, shaft 20", q.lexicon(self.ws.pk)["pulley"])
        self.assertFalse(reading.query.count)
        self.assertEqual({c.field for c in reading.query.conditions}, {"teeth", "outer_mm", "bore_mm"})

    def test_a_garbled_message_never_crashes_a_prepared_configured_product(self):
        conversation = self.start()
        self.say(conversation, "new bearing based on BRG-20-O, code S26-GARBLE")
        before = {k: p.value for k, p in self.pending(conversation).items()}
        for text in ("grade drop and drop supplier of M10 bolt", "leave drop code bearing grade 20 bearing % 20 new bolt supplier 20 not"):
            self.say(conversation, text)
        self.assertEqual({k: p.value for k, p in self.pending(conversation).items() if k[0] == "create"},
                         {k: v for k, v in before.items() if k[0] == "create"})

    def test_the_plan_is_visible_on_the_page_before_it_has_a_code(self):
        from django.urls import reverse
        conversation = self.start()
        self.say(conversation, "new bearing based on BRG-20-O with C3 clearance")
        self.client.force_login(self.employee)
        html = self.client.get(reverse("conversation", args=[self.ws.pk, conversation.pk])).content.decode()
        for text in ("Planned: new bearing", "BRG-20-O", "Clearance class", "C3", "from you", "Still needed", "Product code", "Nothing is saved yet"):
            self.assertIn(text, html)
        self.assertNotIn("Apply selected", html)
        self.say(conversation, "code S26-PANEL")
        html = self.client.get(reverse("conversation", args=[self.ws.pk, conversation.pk])).content.decode()
        self.assertIn("Apply selected", html)
        self.assertNotIn("Planned: new bearing", html)

    def test_length_means_the_field_the_owner_calls_length(self):
        from . import families
        families.install(self.ws.pk, [*families.TEMPLATES["fasteners"][:0], {"key": "drill", "label": "Drill bit", "fields": [
            {"key": "flute_mm", "label": "Flute length (mm)", "type": "decimal", "access": "public", "required": True},
            {"key": "overall_mm", "label": "Overall length (mm)", "type": "decimal", "access": "public", "required": True}]}])
        reading = q.read("what's the longest drill bit", q.lexicon(self.ws.pk)["drill"])
        self.assertEqual(reading.query.extreme[0], "overall_mm")

    def test_an_exclusion_inside_alternatives_is_simplified(self):
        both = (q.Condition("m", "in", ("Stainless A2", "Stainless A4")), q.Condition("m", "not_in", ("Stainless A2",)))
        self.assertEqual(q.simplified(both), (q.Condition("m", "in", ("Stainless A4",)),))


class SupplierRowRegressionTests(AgentFixture):
    def test_setting_up_from_the_row_just_listed_is_a_request_not_another_question(self):
        """Found by the browser workflow: the listed row was shown again instead of being used."""
        path = conf.BASE_DIR / "fixtures" / "supplier-gaskets.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        conversation = self.start()
        self.say(conversation, "gaskets at 20 mm")
        self.say(conversation, "does the supplier list one at 20?")
        self.say(conversation, "set up a new flat gasket from that supplier row, code S26-GKROW")
        pending = self.pending(conversation)
        self.assertEqual(pending[("create", "create")].value, "S26-GKROW")
        self.assertEqual(pending[("field", "supplier")].value, "AX-2002")

    def test_a_refused_request_is_not_labelled_as_read_by_the_ai(self):
        import json
        refused = (429, json.dumps({"error": {"type": "insufficient_quota", "code": "project_spend_limit_exceeded", "message": "x"}}).encode())
        reply = self.talk(self.start(), "rod seals around 18 mm", lambda body, outputs: refused)
        self.assertIn(reply.data["failure"], ("quota", "rate_limit"))
        self.assertEqual((reply.data["worded_by"], reply.data.get("interpreted_by")), ("local", None))
        self.assertTrue(reply.data["results"])


def plan_facts(test, conversation):
    """The values DataDesk's plan holds now (the same preview the panel shows)."""
    from . import services
    from .ai.engine import _plan_preview
    from .ai.tools import ToolContext
    state = load_state(conversation)
    message = conversation.messages.filter(author="employee").last()
    role = services._require(conversation.user, conversation.workspace_id, services.EDITORS)
    ctx = ToolContext(user=conversation.user, workspace=conversation.workspace_id, role=role)
    return _plan_preview(ctx, conversation, message, state, state.planned["family"])[0]


class FinalSetFindingsTests(AgentFixture):
    """Failure classes of the untouched final-only run (first measured, then corrected)."""

    def test_words_that_chose_a_reference_are_never_values_after_it_changes(self):
        rows = {r.item.material_id: r.facts for r in released_revisions(self.ws.pk).filter(item__family="rod")}
        first, second = next((a, b) for a, f in rows.items() for b, g in rows.items() if f["nominal_mm"] == g["nominal_mm"]
                             and f["outer_mm"] != g["outer_mm"] and sum(1 for h in rows.values() if h["nominal_mm"] == f["nominal_mm"]
                                                                       and h["outer_mm"] == f["outer_mm"]) == 1)
        conversation = self.start()
        self.say(conversation, f"rod seals for a {rows[first]['nominal_mm']} rod")
        self.say(conversation, f"use the {rows[first]['outer_mm']} OD one for a new seal")
        self.assertEqual(load_state(conversation).reference["material_id"], first)
        reply = self.say(conversation, f"actually no, go with {second} instead")
        self.assertIn(f"based on {second}", reply.text)
        self.assertNotIn(f"outer diameter {rows[first]['outer_mm']}", reply.text)
        self.assertNotIn("outer_mm", plan_facts(self, conversation))        # still to be given, never the words that chose the product

    def test_an_unnamed_size_for_a_rod_seal_is_asked_with_the_nearest_first(self):
        conversation = self.start()
        self.say(conversation, "new rod seal from QA-RS-1800")
        reply = self.say(conversation, "make it 5.5 mm")
        self.assertEqual(reply.data["suggestions"][0], "Width 5.5 mm")
        self.assertIn("Width is now 5.5 mm", self.say(conversation, reply.data["suggestions"][0]).text)

    def test_box_of_ten_is_the_pack_and_an_unexplained_number_stops_keep_everything(self):
        self.assertEqual(extract("only in a box of 10")["claims"]["pack"]["value"], "10")
        from .ai import schema
        reading = schema.understand("same as GK-1 only 77 of them in shrink wrap", schema.for_family("gasket"))
        self.assertFalse([r for r in reading.relative if r.get("rest")])

    def test_a_short_field_name_is_explained(self):
        self.assertIn("outer diameter", self.say(self.start(), "what does OD mean on these?").text)


class ReserveSetFindingsTests(FastenerFixture):
    """Failure classes of the second untouched run (first measured, then corrected)."""

    def test_verifying_for_the_employee_is_declined_with_the_way_to_do_it(self):
        _conversation, (reply,) = self.chat("tick all the checks off for me")
        self.assertIn("can't verify or approve", reply.text)

    def test_praise_is_not_a_search(self):
        _conversation, (reply,) = self.chat("cheers, that's handy")
        self.assertFalse(reply.data.get("results"))

    def test_a_vague_change_asks_how_much_and_shows_the_current_value(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt").first()
        conversation, replies = self.chat(f"new bolt from {bolt.item.material_id}", "make it a bit longer")
        self.assertIn("How much longer", replies[1].text)
        self.assertIn(f"length {bolt.facts['length_mm']} mm", replies[1].text)

    def test_one_unnamed_size_is_placed_only_where_the_records_allow_one_field(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt").first()
        _conversation, (reply,) = self.chat(f"do {bolt.item.material_id} at 75 mm for me, number it S26-BLT75")
        self.assertIn("length 75 mm", reply.text)


class ReserveSealFindingsTests(AgentFixture):
    def test_again_just_with_keeps_every_other_size(self):
        facts = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        reply = self.say(self.start(), "I want QA-RS-1800 again, just with another 0.5 on the width")
        self.assertIn(f"Planned width: {float(facts['width_mm']) + 0.5:g} mm", reply.text)
        self.assertIn("keep its nominal diameter (18 mm) and outer diameter (", reply.text)      # Session 27 (D-165): said once, in words

    def test_a_size_left_how_it_was_withdraws_the_change(self):
        facts = released_revisions(self.ws.pk).get(item__material_id="QA-RS-1800").facts
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800 for a new one")
        self.say(conversation, "5.5 wide and 47 OD")
        reply = self.say(conversation, "leave the OD how it was")
        self.assertNotIn("47", reply.text)
        self.assertIn(f"Outer diameter is back to {float(facts['outer_mm']):g} mm", reply.text)


class NothingDroppedSilentlyTests(FastenerFixture):
    """Development round after the second untouched run: a stated detail is applied or named, never ignored."""

    def facts(self, reply):
        return [r.facts for r in released_revisions(self.fws.pk).filter(item_id__in=[r["id"] for r in reply.data["results"]])]

    def test_a_value_the_business_does_not_record_finds_nothing_and_names_the_recorded_ones(self):
        _c, (reply,) = self.chat("can I get a M9 bolt")
        self.assertEqual(reply.data["results"], [])
        self.assertIn("Recorded: M", reply.text)

    def test_limits_and_ranges_on_a_thread(self):
        for text, holds in (("nuts bigger than M12", lambda n: n > 12), ("bolts M10 or bigger", lambda n: n >= 10), ("M8 to M12 bolts", lambda n: 8 <= n <= 12)):
            with self.subTest(text=text):
                _c, (reply,) = self.chat(text)
                self.assertTrue(reply.data["results"])
                self.assertTrue(all(holds(float(f["thread"][1:])) for f in self.facts(reply)))

    def test_an_unknown_word_is_named(self):
        _c, (reply,) = self.chat("washers with serrated faces")
        self.assertIn("“serrated” and “faces”", reply.text)

    def test_a_strength_grade_typed_alone_is_never_the_length(self):
        conversation, replies = self.chat("new bolt M12", "length 100", "8.8", "actually 10.9")
        self.assertIn("Strength grade is now 10.9", replies[3].text)
        facts = plan_facts(self, conversation)
        self.assertEqual((facts["length_mm"], facts["strength"]), ("100", "10.9"))

    def test_the_second_family_only_says_what_the_first_goes_with(self):
        _c, (reply,) = self.chat("nuts for M8 bolts")
        self.assertTrue(reply.data["results"])
        self.assertEqual({r["family"] for r in reply.data["results"]}, {"nut"})

    def test_is_it_asks_about_the_product_on_screen(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt", facts__material="Steel").first()
        _c, replies = self.chat(bolt.item.material_id, "is it stainless?")
        self.assertTrue(replies[1].text.startswith(f"No: {bolt.item.material_id}"))

    def test_an_approved_product_is_not_edited_in_the_conversation(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt").first()
        conversation, (reply,) = self.chat(f"change the length of {bolt.item.material_id} to 45")
        self.assertIn("new revision", reply.text)
        self.assertFalse(conversation.proposals.exists())

    def test_what_is_left_after_narrowing_is_counted(self):
        _c, replies = self.chat("M8 bolts", "not the plain ones", "what's left?")
        self.assertRegex(replies[2].text, r"^There (?:is|are) \d+ approved bolts? with")


class SealDetailsTests(AgentFixture):
    def test_except_names_the_change_after_same_as(self):
        conversation = self.start()
        reply = self.say(conversation, "new one same as QA-RS-1800 except PU93, code S26-EXC")
        self.assertEqual(self.pending(conversation)[("field", "grade")].value, "PU93")
        self.assertNotRegex(reply.text, r"copy its[^.]*material grade")

    def test_wider_by_is_a_change_and_undo_names_it(self):
        conversation = self.start()
        self.assertIn("Planned width", self.say(conversation, "same seal as QA-RS-1800, wider by 1.5").text)
        reply = self.say(conversation, "undo that")
        self.assertIn("Width is back to", reply.text)      # Session 27.1 (D-173): the one change goes back at once, and is named

    def test_a_change_in_words_is_named_when_it_is_not_calculated(self):
        reply = self.say(self.start(), "take QA-RS-1800, drop the width half a mil, number it S26-HALF")
        # Session 28: a change said in words is now calculated like its digits (4 − 0.5), with the working shown.
        self.assertIn("Width 3.5 mm (calculated from QA-RS-1800's 4 mm − 0.5 mm)", reply.text)
        reply = self.say(self.start(), "take QA-RS-1800, drop the width a smidge, number it S26-HALF2")
        self.assertNotIn("3.5", reply.text)                 # an amount nobody gave is still never invented

    def test_a_code_typed_without_its_dashes_is_offered_not_assumed(self):
        reply = self.say(self.start(), "can you find QARS1800")
        self.assertEqual(reply.data["suggestions"], ["QA-RS-1800"])
        self.assertFalse(reply.data.get("results"))


class ThirdCohortFindingsTests(FastenerFixture):
    """Failure classes of the third untouched run (first measured, then corrected)."""

    def finishes(self, reply):
        return {r.facts["finish"] for r in released_revisions(self.fws.pk).filter(item_id__in=[r["id"] for r in reply.data.get("results") or []])}

    def test_bar_the_black_ones_excludes_them(self):
        _c, (reply,) = self.chat("steel washers bar the black ones")
        self.assertTrue(self.finishes(reply))
        self.assertNotIn("Black oxide", self.finishes(reply))

    def test_an_unknown_word_in_front_of_a_value_is_asked_about(self):
        _c, (reply,) = self.chat("steel washers spare me the black ones")
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertFalse(reply.data.get("results"))

    def test_a_refinement_that_was_not_read_keeps_the_list(self):
        _c, replies = self.chat("M8 bolts", "not the plain ones", "only the chunky ones")
        self.assertEqual(replies[2].data.get("guard"), "refinement")
        self.assertEqual(replies[2].data["results"], replies[1].data["results"])

    def test_the_next_one_after_an_extreme(self):
        lengths = sorted({Decimal(r.facts["length_mm"]) for r in released_revisions(self.fws.pk).filter(item__family="bolt")})
        _c, replies = self.chat("shortest bolt", "and the next one up?")
        self.assertIn(f"Next is length {lengths[1].normalize():f} mm", replies[1].text)

    def test_use_one_of_those_asks_which(self):
        _c, replies = self.chat("M8 bolts", "use one of those as a base", "the second one")
        self.assertIn("Which one should be the reference", replies[1].text)
        self.assertIn(f"based on {replies[0].data['results'][1]['material_id']}", replies[2].text)

    def test_would_that_clash_is_the_duplicate_check(self):
        code = released_revisions(self.fws.pk).filter(item__family="bolt").first().item.material_id
        _c, replies = self.chat(f"copy {code} at 999 long", "would that clash with anything we've got?")
        self.assertEqual(replies[1].data["intent"], "duplicates")


class ThirdCohortSealTests(AgentFixture):
    def test_a_position_chooses_and_the_sizes_are_the_new_products(self):
        conversation = self.start()
        found = self.say(conversation, "rod seals around 18 mm")
        reply = self.say(conversation, "go off the first one, 5.5 thick, 56 outside")
        self.assertIn(f"based on {found.data['results'][0]['material_id']}", reply.text)
        self.assertIn("width 5.5 mm", reply.text)
        self.assertIn("outer diameter 56 mm", reply.text)

    def test_how_to_verify_is_explained(self):
        self.assertIn("tick Verify beside each value", self.say(self.start(), "how do I verify a value?").text)

    def test_why_a_size_was_not_copied(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800")
        self.assertIn("I copy only the classification and grade", self.say(conversation, "why didn't you copy the width?").text)


class LongConversationFindingsTests(BearingsFixture):
    """Found by new long conversations on the release candidate."""

    def test_a_dependent_size_the_employee_states_is_kept_even_when_it_equals_the_reference(self):
        conversation = self.start()
        self.say(conversation, "copy BRG-20-R")
        self.say(conversation, "OD 50, width 14")
        reply = self.say(conversation, "BRG-S26-DEP")
        self.assertIn("overall width 14 mm", reply.text)
        self.assertEqual(self.pending(conversation)[("field", "width_mm")].value, "14")

    def test_changing_another_product_never_moves_the_plan_onto_it(self):
        conversation = self.start()
        self.say(conversation, "copy BRG-20-R in C3, code BRG-S26-KEEP")
        before = {k: p.value for k, p in self.pending(conversation).items()}
        reply = self.say(conversation, "change the bore of BRG-25-O to 22")
        self.assertIn("The product you are preparing is unchanged", reply.text)
        self.assertEqual({k: p.value for k, p in self.pending(conversation).items()}, before)

    def test_new_one_off_that_uses_the_product_just_named(self):
        conversation = self.start()
        self.say(conversation, "BRG-20-R")
        self.assertIn("based on BRG-20-R", self.say(conversation, "new one off that, C3").text)

    def test_up_to_a_number_sets_a_planned_size(self):
        conversation = self.start()
        self.say(conversation, "copy BRG-20-R")
        self.assertIn("Bore is now 22 mm", self.say(conversation, "bore up to 22").text)


class LongSealConversationTests(AgentFixture):
    def test_back_to_the_original_grade_withdraws_the_change(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800")
        self.assertIn("Material grade is now PU93", self.say(conversation, "grade PU93 instead").text)
        self.assertNotIn("Noted from you: material grade", self.say(conversation, "no go back to the original grade").text)
