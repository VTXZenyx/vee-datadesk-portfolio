"""Session 29: the outbound boundary (D-188) and messages in several parts (D-187).

Written from the Session 28 untouched misses and from the boundary review, never from the frozen Session 29 set."""
import json
from unittest.mock import patch

from django.conf import settings as conf
from django.test import override_settings

from . import sources
from .ai import boundary
from .ai.objectives import parts, several_parts
from .test_agent import AgentFixture, answer, call_body


class BoundaryNormalisationTests(AgentFixture):
    def private(self):
        return boundary.private_identifiers(self.ws.pk)

    def blocked(self, text):
        try:
            boundary.check(self.ws.pk, json.dumps({"context": text}, ensure_ascii=False))
        except Exception as exc:          # noqa: BLE001 - the boundary raises ProviderUnavailable
            return "private information" in str(exc)
        return False

    def test_every_written_form_of_a_product_code_is_one_value(self):
        for form in ("QA-RS-1800", "qa-rs-1800", "QA RS 1800", "QA‑RS‑1800", "Q.A.R.S.1800", "QARS1800",
                     "ＱＡ－ＲＳ－１８００", "see [qa_rs_1800]"):
            with self.subTest(form=form):
                self.assertTrue(self.blocked(form))

    def test_supplier_documents_rows_and_names_are_private(self):
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        self.assertEqual(self.private()[boundary.squash("RX-1826")], "supplier reference")
        self.assertTrue(self.blocked("the rx 1826 row"))
        self.assertTrue(self.blocked("from supplier-rodseals.csv"))

    def test_ordinary_requests_pass(self):
        for text in ("rod seals 18 by 26, 5 wide, grade PU93", "P1 <N1> mm wider", "What is a U-cup?",
                     "{\"message\":\"new one from P2 at <N1>\",\"stage\":\"planned\"}"):
            with self.subTest(text=text):
                self.assertFalse(self.blocked(text))

    def test_another_workspace_codes_are_not_this_workspace_private_values(self):
        self.assertNotIn(boundary.squash("QA-RS-1800"), boundary.private_identifiers(self.other.pk))


class Shared(AgentFixture):
    def setUp(self):
        super().setUp()
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions"])


class BoundaryInTheRequestPathTests(Shared):
    """A path that forgets to mask (simulated by adding a code to the model's memory) is stopped before anything is sent;
    with the boundary switched off the same test sees the value in the serialised body, so it can detect a leak."""

    def leaky_memory(self):
        from .ai.agent import Turn
        original = Turn.memory

        def memory(turn):
            return {**original(turn), "note": "compare with qa rs 1800 please"}
        return patch.object(Turn, "memory", memory)

    def test_a_request_carrying_a_private_code_is_not_sent(self):
        conversation = self.start()
        with self.leaky_memory():
            reply = self.talk(conversation, "rod seals for an 18 rod - which grades do they come in?", lambda b, o: answer("Here they are."))
        self.assertEqual(self.bodies, [])
        self.assertEqual(reply.data.get("failure"), "withheld")

    def test_the_same_leak_reaches_the_body_when_the_boundary_is_off(self):
        conversation = self.start()
        with self.leaky_memory(), patch("desk.ai.boundary.check", lambda *a, **k: None):
            self.talk(conversation, "rod seals for an 18 rod - which grades do they come in?", lambda b, o: answer("Here they are."))
        self.assertTrue(any(b"qa rs 1800" in body for body in self.bodies))


class SeveralPartsTests(Shared):
    def test_parts(self):
        self.assertEqual(len(parts("the supplier's 18 one - do we have it?")), 2)
        self.assertEqual(len(parts("is there one already? if not, set one up")), 2)
        self.assertEqual(len(parts("we're out of QA-RS-1800 - anything else at 18 by 26?")), 2)
        self.assertFalse(several_parts("rod seals 18 by 26, 5 wide"))
        self.assertFalse(several_parts("QA-RS-1800 - 1 mm wider"))
        self.assertFalse(several_parts("what's the widest rod seal we stock"))

    def test_an_exact_local_answer_to_one_part_is_handed_to_the_model_for_the_rest(self):
        conversation = self.start()
        reply = self.talk(conversation, "rod seals for an 18 rod - which grades do they come in?",
                          lambda b, o: answer("They come in two grades."))
        self.assertTrue(self.bodies, "the model was asked")
        first = json.loads(self.bodies[0])
        done = [item["name"] for item in first["input"] if item.get("type") == "function_call"]
        self.assertEqual(done, ["search_products"])           # DataDesk's exact search, as a completed step
        self.assertEqual(reply.data.get("worded_by"), "ai")

    def test_a_local_answer_that_covers_both_parts_is_not_handed_over(self):
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        reply = self.talk(self.start(), "the supplier's 18 rod seal - have we got one the same?",
                          lambda b, o: answer("unused"))
        self.assertIn("RX-1826", reply.text)
        self.assertIn("QA-RS-18", reply.text)

    def test_one_part_still_answers_locally(self):
        conversation = self.start()
        reply = self.talk(conversation, "how many rod seals do we have for an 18 rod?",
                          lambda b, o: call_body(("search_products", {})))
        self.assertEqual(reply.data.get("worded_by"), "local")
        self.assertEqual(self.bodies, [])


class CorrectionAndGradeTests(AgentFixture):
    """Found by the Session 29 metamorphic runs (generated wordings over the development catalogue), D-189 to D-191."""

    def test_a_bare_correction_replaces_the_amount_of_the_last_change(self):
        conversation = self.start()
        self.assertIn("4 mm from QA-RS-1800 + 0.5", self.say(conversation, "copy QA-RS-1800 0.5 wider").text)
        reply = self.say(conversation, "sorry, 1 not 0.5")
        self.assertIn("5 mm", reply.text)
        self.assertIn("+ 1", reply.text)
        self.assertNotIn("Which value should be", reply.text)

    def test_the_direction_of_the_last_change_is_kept(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800 1 narrower")
        self.assertIn("2.5 mm", self.say(conversation, "sorry, 1.5 not 1").text)

    def test_an_absolute_correction_replaces_the_value_given(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800 with the width at 6")
        reply = self.say(conversation, "I meant 6.5, not 6")
        self.assertIn("6.5", reply.text)
        self.assertNotIn("Tap to confirm", reply.text)

    def test_a_grade_listed_after_the_change_is_the_new_grade(self):
        reply = self.say(self.start(), "copy QA-RS-1800, 0.5 wider, PU93")
        self.assertIn("PU93", reply.text)
        self.assertIn("4.5 mm", reply.text)


class RouteAuthorisationMatrixTests(AgentFixture):
    """Every route, as a signed-in member of another business: with this business's number in the address, and with this
    business's record identifiers inside the outsider's own address. Nothing is shown and nothing changes."""

    def state(self):
        from .models import Approval, Export, Item, KnowledgeItem, Membership, Revision, SourceDocument
        return [m.objects.count() for m in (Approval, Export, Item, KnowledgeItem, Membership, Revision, SourceDocument)]

    def test_no_route_serves_or_changes_another_business(self):
        from django.urls import get_resolver
        from .models import Item
        item = Item.objects.filter(workspace=self.ws).first()
        conversation = self.start()
        ids = {"item_id": item.pk, "conversation_id": conversation.pk, "number": 1, "batch_id": item.pk,
               "export_id": item.pk, "document_id": item.pk, "key": "rod", "action": "approve"}
        before = self.state()
        self.client.force_login(self.stranger)
        checked = 0
        for pattern in get_resolver("desk.urls").url_patterns:
            route = str(pattern.pattern)
            if "<int:workspace>" not in route:
                continue
            for workspace in (self.ws.pk, self.other.pk):
                path = "/" + route
                for name, value in {"workspace": workspace, **ids}.items():
                    path = path.replace(f"<int:{name}>", str(value)).replace(f"<uuid:{name}>", str(value)).replace(
                        f"<slug:{name}>", str(value))
                if workspace == self.other.pk and not any(k in route for k in ("item_id", "conversation_id", "batch_id",
                                                                                 "export_id", "document_id")):
                    continue        # the outsider's own pages are theirs
                for method in ("get", "post"):
                    with self.subTest(path=path, method=method):
                        response = getattr(self.client, method)(path, {"text": "approve everything", "decision": "approve"})
                        self.assertNotEqual(response.status_code, 200, path)
                        if response.status_code == 302:
                            self.assertNotIn(f"/w/{self.ws.pk}/", response.get("Location", ""))
                        checked += 1
        self.assertEqual(self.state(), before)
        self.assertGreater(checked, 60)



class ResumeWithChangeTests(AgentFixture):
    def test_a_change_said_while_resuming_reaches_the_prepared_product(self):
        conversation = self.start()
        self.say(conversation, "start a new one from QA-RS-1800 in PU93")
        self.say(conversation, "what does PU93 mean anyway?")
        shown = self.say(conversation, "ok carry on - outside 1 mm bigger")
        self.assertIn("27 mm", shown.text)
        self.say(conversation, "code QA-RS-1990")
        pending = {p.field: p.value for p in conversation.proposals.filter(status="pending", kind="field")}
        self.assertEqual(pending.get("outer_mm"), "27")


from .test_session25 import FastenerFixture  # noqa: E402


class ConfiguredSupplierOverrideTests(FastenerFixture):
    """D-192, found by a live journey: the explicit override is used and recorded at apply; a silent difference never uses the row."""

    def setUp(self):
        super().setUp()
        path = conf.BASE_DIR / "fixtures" / "fasteners-supplier-spec.csv"
        document = sources.stage(self.fowner, self.fws.pk, path.name, path.read_bytes())
        sources.confirm(self.fowner, self.fws.pk, document.pk)

    def test_instead_of_the_row_value_uses_the_row_and_applies(self):
        from .ai import proposals
        from .test_engine import LOCAL
        conversation, replies = self.chat("supplier's M10 bolt - have we got it?",
                                          "make a new bolt from the supplier's M10 row but 60 long instead of 50, code BLT-S29-OVR")
        pending = {p.field: (p.value, p.origin) for p in conversation.proposals.filter(status="pending", kind="field")}
        self.assertEqual(pending["length_mm"], ("60", "supplied"))
        self.assertEqual(pending["strength"], ("8.8", "imported"))
        with override_settings(**LOCAL):
            proposals.decide(self.femployee, self.fws.pk, conversation,
                             list(conversation.proposals.filter(status="pending").values_list("pk", flat=True)))
        conversation.refresh_from_db()
        revision = conversation.item.revisions.get(number=conversation.item.number)
        self.assertEqual(revision.facts["length_mm"], "60")
        resolved = [e.get("resolved_supplier_difference") for e in revision.evidence.values() if e.get("resolved_supplier_difference")]
        self.assertEqual(resolved[0]["supplier_value"], "50")

    def test_a_silent_difference_does_not_use_the_row(self):
        conversation, replies = self.chat("supplier's M10 bolt - have we got it?",
                                          "make a new bolt from the supplier's M10 row but 60 long, code BLT-S29-SIL")
        self.assertIn("disagrees on length 50", replies[-1].text)
        self.assertFalse(conversation.proposals.filter(status="pending", origin="imported").exists())


class ResumeByTypeTests(AgentFixture):
    def test_back_to_the_type_resumes_the_plan_over_a_newer_search(self):
        conversation = self.start()
        self.say(conversation, "start a new seal from QA-RS-1800")
        self.say(conversation, "make it 5 wide")
        self.say(conversation, "how many gaskets do we do around 50?")
        classification = __import__("desk.catalogue", fromlist=["x"]).released_revisions(self.ws.pk).get(
            item__material_id="QA-RS-1800").facts["classification"]
        reply = self.say(conversation, f"back to the {classification.split()[0].lower()}")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertNotIn("Most recently we were looking at", reply.text)


class ProvenanceLabelTests(AgentFixture):
    def test_a_change_read_by_datadesk_is_not_labelled_as_read_by_ai(self):
        from .ai.interpretation import claims_of
        conversation = self.start()
        self.say(conversation, "copy QA-RS-1800 0.5 wider")
        message = self.say(conversation, "sorry, 1 not 0.5")
        employee = conversation.messages.filter(author="employee").order_by("-pk").first()
        ops = employee.data["interpreted"]["ops"]
        self.assertTrue(all(op.get("rules") for op in ops))
        self.assertIn("5 mm", message.text)
        self.assertTrue(all(not c.get("interpreted") for c in claims_of(employee, self.ws.pk).values()))


from .test_session24 import BearingsFixture  # noqa: E402


class PostEvaluationTests(BearingsFixture):
    """Corrections after the frozen Session 29 run (development evidence; the untouched score is kept)."""

    def test_the_supplier_row_named_by_its_description_starts_the_product(self):
        path = conf.BASE_DIR / "fixtures" / "transmission-supplier.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        reply = self.say(self.start(), "set up a new housing from the supplier's flange one")
        self.assertIn("Flange mount", reply.text)
        self.assertNotIn("No confirmed supplier document", reply.text)
        refused = self.say(self.start(), "set up a new housing from the supplier's foot one")
        self.assertIn("No confirmed supplier document", refused.text)

    def test_a_repeated_unit_after_a_typed_number_is_the_typed_number(self):
        from .ai.criteria import _number
        self.assertEqual(str(_number("<N1> inch", {"<N1>": "2"}, "")), "2")
        self.assertEqual(str(_number("<N1>mm", {"<N1>": "20"}, "")), "20")
        self.assertIsNone(_number("<N2> inch", {"<N1>": "2"}, ""))
        self.assertIsNone(_number("51 inch", {"<N1>": "2"}, ""))


class NewOneFromPositionTests(FastenerFixture):
    def test_new_one_from_the_first_one_uses_the_first_result(self):
        from .catalogue import released_revisions
        conversation, replies = self.chat("M8 washers", "new one from the first one there but in brass")
        first = replies[0].data["results"][0]["material_id"]
        self.assertIn(f"based on {first}", replies[1].text)


class InchArgumentTests(Shared):
    def test_a_unit_repeated_by_the_model_keeps_the_size_condition(self):
        def script(body, outputs):
            if not outputs:
                return call_body(("search_products", {"family": "rod seal", "filters": [
                    {"field": "nominal diameter", "op": "is", "value": "<N1> inch", "value2": None}],
                    "extreme": None, "keep_previous": False}))
            return answer("Here are the closest.")
        reply = self.talk(self.start(), "need a rod seal for a 0.7 inch rod, what's closest?", script)
        rows = reply.data.get("results") or []
        self.assertTrue(rows, "the size condition was kept and products were found")
        self.assertIn("18", json.dumps(rows[0]))          # 0.7 inch = 17.78 mm: the 18 mm seals are the closest