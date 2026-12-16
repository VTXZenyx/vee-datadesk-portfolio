"""Session 12: supplier documents for configured families, uncertain-turn escalation to masked AI
interpretation, conversational corrections, suitability, terminology learning and superseded-reference
warnings. Offline (the provider transport is patched where AI is involved)."""
import json

from django.conf import settings
from django.test import override_settings

from . import knowledge, services, sources
from .ai import orchestrator
from .ai.extract import extract
from .models import SourceDocument
from .test_configured import ConfiguredFixture
from .test_engine import LOCAL, EngineFixture, answer_body


class FastenerSupplierDocumentTests(ConfiguredFixture):
    def stage(self, name="fasteners-supplier-spec.csv"):
        data = (settings.BASE_DIR / "fixtures" / name).read_bytes()
        document = sources.stage(self.employee, self.b.pk, name, data)
        return sources.confirm(self.employee, self.b.pk, document.pk)

    def test_rows_are_mapped_by_family_and_money_and_instructions_are_not_used(self):
        document = self.stage()
        self.assertIn("not imported", document.mapping["Unit price (NZD)"])
        first = document.rows[0]
        self.assertEqual((first["family"], first["values"]["length_mm"], first["values"]["supplier_code"]),
                         ("bolt", "50", "KWF-50050"))
        self.assertFalse(any("0.92" in json.dumps(r) for r in document.rows))
        self.assertFalse(any("IGNORE" in json.dumps(r["values"]) for r in document.rows))

    def test_owner_example_fills_from_the_supplier_row_with_provenance(self):
        self.stage()
        reply = self.say("We need a new M10 bolt like the zinc-plated ones we normally sell, but 50 mm long. "
                         "Check the supplier document I uploaded and fill in whatever you can.")
        self.assertIn("row 2 matches", reply.text)
        self.say("BLT-S12-T1")
        pending = self.pending()
        self.assertEqual({k: (p.value, p.origin) for k, p in pending.items() if p.origin == "imported"},
                         {"material": ("Steel", "imported"), "pitch_mm": ("1.5", "imported"),
                          "strength": ("8.8", "imported"), "supplier_code": ("KWF-50050", "imported")})
        self.assertEqual(pending["finish"].value, "Zinc plated")
        item = self.apply()
        evidence = item.revisions.get(number=item.number).evidence
        self.assertEqual(evidence["strength"]["source"], "supplier document")
        self.assertFalse(services.detail(self.employee, self.b.pk, item.pk)["verified"])
        self.assertIn("All required information", self.say("whats missing").text)

    def test_conflicting_supplier_row_is_reported_not_used(self):
        self.stage()
        self.say("new bolt code BLT-S12-T2, M10 zinc 50 long, steel class 10.9")
        reply = self.say("check the supplier document")
        self.assertIn("disagrees", reply.text)
        self.assertFalse(any(p.origin == "imported" for p in self.pending().values()))

    def test_changed_supplier_row_refuses_the_apply(self):
        document = self.stage()
        self.say("new nut code NUT-S12-T3, M10 a4")
        self.say("check the supplier list")
        rows = document.rows
        rows[2]["values"]["strength"] = "A2-70"
        SourceDocument.objects.filter(pk=document.pk).update(rows=rows)
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.apply()


class ConversationTests(EngineFixture):
    def test_phrases_employees_use_for_dimensions(self):
        claims = {k: c["value"] for k, c in extract("it's 18 mm on the shaft and 26 mm in the housing, 5 wide")["claims"].items()}
        self.assertEqual(claims, {"nominal_mm": "18", "outer_mm": "26", "width_mm": "5"})
        self.assertEqual(extract("a 32 bore wiper")["claims"]["nominal_mm"]["value"], "32")

    def test_corrections_stay_on_the_draft_and_offer_the_likely_field(self):
        conv = self.start()
        self.say(conv, "new rod seal like QA-RS-1800, call it TEST-S12-1")
        reply = self.say(conv, "2 inch rod")
        self.assertIn("50.8 mm", reply.text)
        self.assertEqual(reply.data["intent"], "update")
        reply = self.say(conv, "sorry i meant 20 mm")
        self.assertIn("Is 20 mm the nominal diameter?", reply.text)
        self.assertEqual(reply.data["suggestions"][0], "Nominal diameter 20 mm")
        self.say(conv, reply.data["suggestions"][0])
        self.assertEqual(self.pending(conv)[("field", "nominal_mm")].value, "20")

    def test_suitability_is_answered_locally_without_claims(self):
        conv = self.start()
        self.say(conv, "rod seals around 18 mm")
        reply = self.say(conv, "is the first one suitable for a hydraulic cylinder?", live=True)
        self.assertEqual(reply.data["intent"], "suitability")
        self.assertIn("can't judge", reply.text)
        self.assertEqual(self.bodies, [])

    def test_uncertain_values_are_escalated_to_masked_interpretation(self):
        conv = self.start()
        self.say(conv, "new rod seal like QA-RS-1800, call it TEST-S12-2")

        def model(context):
            self.assertNotIn("QA-RS", json.dumps(context))
            numbers = sorted(context["numbers"])
            return answer_body({"intent": "update", "result_refs": [], "question": "",
                                "values": [{"field": "nominal_mm", "number": numbers[0]},
                                           {"field": "outer_mm", "number": numbers[1]}]})
        reply = self.say(conv, "18 mm and 26 mm please", live=True, model=model)
        self.assertEqual(len(self.bodies), 1)
        pending = self.pending(conv)
        self.assertEqual((pending[("field", "nominal_mm")].value, pending[("field", "outer_mm")].value), ("18", "26"))
        self.assertTrue(pending[("field", "nominal_mm")].source.get("interpreted"))
        self.assertIn("AI matched", reply.text)

    def test_terminology_hint_proposal_and_approval_change_search(self):
        conv = self.start()
        reply = self.say(conv, "anything in nitrile about 20?")
        self.assertIn("NBR", " ".join(reply.data.get("notes", [])))
        grades = [g for g in reply.data["suggestions"][0].split("grades ")[1].split(", ")]
        reply = self.say(conv, f"Propose nitrile as a search term for grades {', '.join(grades)}")
        self.assertEqual(reply.data["intent"], "propose_term")
        item = knowledge.KnowledgeItem.objects.get(pk=reply.data["knowledge"][0])
        knowledge.approve(self.owner, self.ws.pk, item.pk)
        after = self.say(self.start(), "anything in nitrile about 20?")
        self.assertTrue(after.data["results"])
        self.assertTrue(all(r["grade"] in grades for r in after.data["results"]))


class SupersededReferenceTests(EngineFixture):
    def test_draft_warns_when_its_reference_gets_a_newer_approval(self):
        conv = self.start()
        self.say(conv, "new rod seal like QA-RS-1800, call it TEST-S12-SUP")
        item = self.apply(conv)
        self.assertEqual(services.detail(self.employee, self.ws.pk, item.pk)["reference"]["notice"], "")
        source = item.reference.item
        services.save(self.employee, self.ws.pk, source.pk, source.number, {"grade": "N90"}, True)
        source.refresh_from_db()
        services.submit(self.employee, self.ws.pk, source.pk, source.number)
        services.review(self.owner, self.ws.pk, source.pk, source.number, approve=True)
        notice = services.detail(self.employee, self.ws.pk, item.pk)["reference"]["notice"]
        self.assertIn("newer approved revision", notice)
        self.assertIn("material grade", notice)
        with override_settings(**LOCAL):
            reply = orchestrator.respond(self.employee, self.ws.pk, conv, "what else do you need?")
        self.assertIn("newer approved revision", reply.text)

