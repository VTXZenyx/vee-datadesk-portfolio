"""Session 28: faults found by reading the frozen Session 28 set (session28_final_cases.json) and the offline replay of it.

Each test is the generalised form of an observed miss, written after the untouched run, never a copy of a frozen wording."""
from decimal import Decimal

from django.test import TestCase, override_settings

from .catalogue import latest_approved, released_revisions
from .models import Approval, Item, Revision
from .test_agent import AgentFixture
from .test_engine import LOCAL
from .test_session24 import BearingsFixture
from .test_session25 import FastenerFixture


class FurtherChangeTests(AgentFixture):
    def test_another_amount_adds_to_the_last_change_and_dropping_it_takes_it_back(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-1800")
        self.assertIn("calculated: 26 + 1", self.say(conversation, "outside up by 1").text)
        reply = self.say(conversation, "and another half")
        self.assertIn("27.5 mm (calculated: 26 + 1.5", reply.text)
        reply = self.say(conversation, "no, forget the extra half")
        self.assertIn("27 mm (calculated: 26 + 1", reply.text)

    def test_a_change_said_in_words_is_calculated(self):
        reply = self.say(self.start(), "copy QA-RS-1800 but take half a mil off the width")
        self.assertIn("3.5 mm (calculated from 4 mm from QA-RS-1800 − 0.5 mm)", reply.text)

    def test_a_vague_word_beside_the_size_itself_is_not_asked_about(self):
        reply = self.say(self.start(), "same as QA-RS-1800, just a bit narrower - 3 wide")
        self.assertIn("width 3 mm", reply.text)
        self.assertNotIn("How much narrower", reply.text)

    def test_the_number_after_not_is_the_replaced_amount(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800")
        self.say(conversation, "2 wider")
        reply = self.say(conversation, "sorry, 3 wider not 2")
        self.assertIn("calculated: 4 + 3", reply.text)
        self.assertNotIn("couldn't tell which detail", reply.text)


class ParkAndResumeTests(AgentFixture):
    def test_a_count_mid_plan_is_answered_and_the_named_product_is_resumed(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-1800 at 5 wide")
        counted = self.say(conversation, "park that a sec - how many rod seals do we do for an 18?")
        self.assertRegex(counted.text, r"There (?:is|are) \d+ approved")
        reply = self.say(conversation, "ok back to the seal I was doing, where were we?")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertNotIn("Most recently we were looking at", reply.text)
        self.assertEqual(reply.data["active_task"], "product")

    def test_a_bare_where_were_we_still_prefers_the_newer_search(self):
        conversation = self.start()
        self.say(conversation, "new rod seal based on QA-RS-1800")
        self.say(conversation, "Find me some gaskets around 50 mm.")
        self.assertIn("Most recently we were looking at", self.say(conversation, "Anyway, where were we?").text)


class DescriptionAskedWithTheProductTests(AgentFixture):
    def test_the_description_is_previewed_or_its_missing_value_named(self):
        reply = self.say(self.start(), "copy QA-RS-1800 as S28-DESC-1, what will the description say?")
        self.assertIn("Customer short description", reply.text)
        reply = self.say(self.start(), "set up S28-DESC-2 off QA-RS-1800 and tell me what the description would come out as")
        self.assertIn("before I can write the description", reply.text)


class WholeCopyTests(TestCase):
    def test_copy_the_described_product_keeps_every_size(self):
        from .ai import schema
        reading = schema.understand("copy the 63 PU93 U-cup", schema.for_family("rod"))
        kept = {r["field"] for r in reading.relative if r.get("rest")}
        self.assertEqual(kept, {"nominal_mm", "outer_mm", "width_mm"})
        self.assertFalse(schema.understand("copy the plan", schema.for_family("rod")).relative)

    def test_a_repeated_sentence_is_said_once(self):
        from .ai.engine import _once
        self.assertEqual(_once("I took that as X. I took that as X. Found 5.\n\nNext."), "I took that as X. Found 5.\n\nNext.")


class ChangedCopyShorthandTests(FastenerFixture):
    def bolt(self):
        return next(r for r in released_revisions(self.fws.pk).filter(item__family="bolt") if int(r.facts["length_mm"]) >= 30)

    def test_a_number_and_a_comparative_after_a_code_is_a_change_never_a_limit(self):
        rev = self.bolt()
        length = Decimal(rev.facts["length_mm"])
        _conversation, (reply,) = self.chat(f"{rev.item.material_id} but 5 shorter")
        self.assertIn(f"length {length - 5:f} mm (calculated from {rev.item.material_id}'s {length:f} mm − 5 mm)".replace("Planned: l", "l"),
                      reply.text.replace("Planned: l", "l"))
        self.assertNotIn("up to 5", reply.text)

    def test_a_limit_still_needs_or(self):
        from .ai import query as q
        words = q.lexicon(self.fws.pk)["bolt"]
        limit = q.read("M8 bolts 30 or shorter", words).query.conditions
        self.assertTrue(any(c.field == "length_mm" and c.op == "range" and c.high == 30 for c in limit))
        changed = q.read("M8 bolts 5 shorter", words).query.conditions
        self.assertFalse(any(c.field == "length_mm" and c.op == "range" for c in changed))    # never "up to 5"

    def test_if_not_only_applies_when_nothing_is_found(self):
        rev = self.bolt()
        thread, material = rev.facts["thread"], rev.facts["material"]
        _conversation, (reply,) = self.chat(f"is there an {thread} {material} bolt already? if not, set one up from the supplier's")
        self.assertIn("I haven't started a new one", reply.text)
        self.assertFalse(reply.conversation.proposals.exists())


class SupplierSameSizeTests(BearingsFixture):
    def test_the_same_size_as_one_supplier_row_is_its_own_sizes(self):
        conversation = self.start()
        reply = self.say(conversation, "what's the supplier got for a 20 bore bearing, and have we got anything the same size?")
        self.assertIn("EXT-R47", reply.text)
        shown = {r["material_id"] for r in reply.data.get("results") or []}
        self.assertTrue(shown and all(code.startswith("BRG-20-") for code in shown), shown)


class TurnMemoTests(AgentFixture):
    def test_the_vocabulary_is_kept_within_a_turn_and_rebuilt_after_it(self):
        from .ai import query as q
        with q.turn_memo():
            first = q.lexicon(self.ws.pk)
            self.assertIs(first, q.lexicon(self.ws.pk))
        self.assertIsNot(first, q.lexicon(self.ws.pk))


class NewestApprovalTests(AgentFixture):
    def test_latest_approved_is_the_newest_approved_revision_of_each_product(self):
        expected = set()
        for item in Item.objects.filter(workspace=self.ws):
            approved = Revision.objects.filter(item=item, approval__isnull=False).order_by("-number").first()
            if approved is not None and Approval.objects.filter(revision=approved, schema_version=approved.schema_version).exists():
                expected.add(approved.pk)
        found = set(latest_approved().filter(item__workspace=self.ws).values_list("pk", flat=True))
        self.assertEqual(found, expected)


class CopyAfterAQuestionTests(AgentFixture):
    def test_copy_still_means_every_size_after_the_model_asked_which(self):
        from collections import defaultdict
        groups = defaultdict(list)
        for r in released_revisions(self.ws.pk).filter(item__family="rod"):
            groups[(r.facts.get("nominal_mm"), r.facts.get("grade"), r.facts.get("classification"))].append(r)
        (nominal, grade, kind), revs = next((k, v) for k, v in groups.items() if len(v) >= 2 and all(k))
        conversation = self.start()
        asked = self.say(conversation, f"copy the {nominal} {grade} {kind}")
        # As the live model asks: a question listing the products, with no plan kept by DataDesk.
        asked.data = {"intent": "search", "results": [{"material_id": r.item.material_id, "id": str(r.item_id), "family": "rod",
                                                        "number": r.number} for r in revs], "worded_by": "ai"}
        asked.text = "Which one should I copy?"
        asked.save()
        chosen = revs[0]
        reply = self.say(conversation, f"use {chosen.item.material_id}")
        for key in ("outer_mm", "width_mm"):
            self.assertIn(f"{chosen.facts[key]} mm", reply.text)


class SecondSetFindingsTests(FastenerFixture):
    def test_property_classes_are_compared_from_their_nominal_figures(self):
        _c, (reply,) = self.chat("is a 10.9 stronger than an 8.8?")
        self.assertIn("1000 MPa", reply.text)
        self.assertIn("So 10.9 is the stronger class", reply.text)
        _c, (search,) = self.chat("M8 bolts 8.8 or 10.9")
        self.assertEqual(search.data["intent"], "search")

    def test_a_tie_is_never_called_the_most_used(self):
        from .ai import answers
        from collections import Counter
        counts = Counter(r.facts.get("finish") for r in released_revisions(self.fws.pk).filter(item__family="bolt"))
        _c, (reply,) = self.chat("which finish do we use most for bolts?")
        top = counts.most_common(2)
        if top[0][1] == top[1][1]:
            self.assertIn("no single", reply.text)
        else:
            self.assertIn(f"the most used surface finish is {top[0][0]}", reply.text)


class SupplierRowDescribedTests(BearingsFixture):
    def test_one_family_one_number_one_row_is_that_row(self):
        from .ai.requests import named_row
        row = named_row(self.ws.pk, "the supplier's 62 housing")
        self.assertIsNotNone(row)
        self.assertEqual(row["values"]["seat_mm"], "62")
        self.assertIsNone(named_row(self.ws.pk, "the supplier's 62 or 47 housing"))
        self.assertIsNone(named_row(self.ws.pk, "our 62 housing"))


class JourneyFindingsTests(AgentFixture):
    def stage(self):
        from django.conf import settings
        from . import sources
        data = (settings.BASE_DIR / "fixtures" / "supplier-gaskets.csv").read_bytes()
        document = sources.stage(self.employee, self.ws.pk, "supplier-gaskets.csv", data)
        return sources.confirm(self.employee, self.ws.pk, document.pk)

    def test_a_further_change_applies_with_its_evidence(self):
        conversation = self.start()
        for text in ("copy QA-RS-1800 but 1 wider", "and another half", "hmm, scrap the extra half", "and another half", "code S28-FURTHER"):
            self.say(conversation, text)
        item = self.apply(conversation)
        self.assertEqual(item.revisions.get(number=item.number).facts["width_mm"], "5.5")

    def test_a_supplier_row_chosen_by_number_with_our_own_pack_applies(self):
        self.stage()
        conversation = self.start()
        listed = self.say(conversation, "what CNAF-1 gaskets has the supplier got around 20?")
        self.assertNotIn("couldn't find supplier part", listed.text)
        self.say(conversation, "use the 20 one but a pack of 25, not their 50")
        reply = self.say(conversation, "it's a ring gasket, grade CNAF-1")
        self.assertIn("Classification is now Ring gasket", reply.text)
        self.say(conversation, "S28-GK-25")
        item = self.apply(conversation)
        revision = item.revisions.get(number=item.number)
        self.assertEqual((revision.facts["pack"], revision.facts["nominal_mm"]), ("25", "20"))
        self.assertEqual(revision.evidence["pack"]["resolved_supplier_difference"]["supplier_value"], "50")
        self.assertFalse(revision.verified)

    def test_a_silent_disagreement_with_the_row_still_blocks(self):
        from django.core.exceptions import ValidationError
        self.stage()
        conversation = self.start()
        self.say(conversation, "what CNAF-1 gaskets has the supplier got around 20?")
        self.say(conversation, "use the 20 one, pack of 25")
        self.say(conversation, "ring gasket, grade CNAF-1")
        self.say(conversation, "S28-GK-26")
        with self.assertRaisesMessage(ValidationError, "supplier row disagrees"):
            self.apply(conversation)


class ThirdSetFindingsTests(AgentFixture):
    def test_a_mil_is_one_millimetre(self):
        reply = self.say(self.start(), "copy QA-RS-1800 but a mm narrower")
        self.assertIn("3 mm (calculated from 4 mm from QA-RS-1800 − 1 mm)", reply.text)

    def test_eligible_exports_are_the_exports_of_eligible_revisions(self):
        from . import services
        from .models import Export
        old = set(Export.objects.filter(approval__revision__in=services.eligible_revisions().filter(item__workspace_id=self.ws.pk))
                  .values_list("pk", flat=True))
        self.assertEqual(set(services.eligible_exports(self.ws.pk).values_list("pk", flat=True)), old)


class SupplierHaveItTests(FastenerFixture):
    def test_do_we_have_it_compares_every_value_of_the_row(self):
        from django.conf import settings
        from . import sources
        path = settings.BASE_DIR / "fixtures" / "fasteners-supplier-spec.csv"
        if not path.exists():
            self.skipTest("no fastener supplier fixture")
        document = sources.stage(self.fowner, self.fws.pk, path.name, path.read_bytes())
        sources.confirm(self.fowner, self.fws.pk, document.pk)
        _c, (reply,) = self.chat("the supplier's M8 washer - do we have it?")
        self.assertIn("approved washers", reply.text)


class DrawingRevisionDisclosureTests(AgentFixture):
    def test_a_comparison_never_sends_the_drawing_revision(self):
        import json
        from .test_agent import answer
        from . import services
        base = next(r for r in released_revisions(self.ws.pk).filter(item__family="rod"))
        pair = []
        for code, rev in (("S28-DR-1", "Q"), ("S28-DR-2", "R")):
            facts = {k: v for k, v in base.facts.items() if k not in ("cost", "notes")}
            facts.update(drawing=f"DRW-{code}", drawing_rev=rev)
            item = services.create(self.employee, self.ws.pk, code, "rod")
            revision = services.save(self.employee, self.ws.pk, item.pk, item.number, facts, True)
            services.submit(self.employee, self.ws.pk, item.pk, revision.number, _existing_catalogue=True)
            services.review(self.owner, self.ws.pk, item.pk, revision.number, approve=True)
            pair.append(released_revisions(self.ws.pk).get(item=item))
        conversation = self.start()
        self.talk(conversation, f"compare {pair[0].item.material_id} and {pair[1].item.material_id}", lambda body, outputs: answer("Here they are."),
                  DATADESK_AI_EVERY_TURN=True)
        sent = " ".join(json.dumps(json.loads(b)["input"], ensure_ascii=False) for b in self.bodies)
        self.assertTrue(self.bodies)
        self.assertNotIn("drawing revision", sent.lower())
        self.assertNotIn("drawing_rev", sent)

    def test_a_typed_drawing_revision_stays_inside(self):
        import json
        from .test_agent import answer
        conversation = self.start()
        self.talk(conversation, "new rod seal like QA-RS-1800, drawing DRW-T28 rev B", lambda body, outputs: answer("Noted."),
                  DATADESK_AI_EVERY_TURN=True)
        self.talk(conversation, "what have we got so far?", lambda body, outputs: answer("Here it is."), DATADESK_AI_EVERY_TURN=True)
        sent = " ".join(json.dumps(json.loads(b)["input"], ensure_ascii=False) for b in self.bodies)
        self.assertTrue(self.bodies)
        import re
        self.assertIsNone(re.search(r"\brev(?:ision)?\.?\s*[:=]?\s*\(?b\b", sent, re.I), sent[:0])
        self.assertNotIn("DRW-T28", sent)
