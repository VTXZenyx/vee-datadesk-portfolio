"""Session 13: locally generated clarifications with choices, natural supplier-document requests for seals
and gaskets, and inline form errors. Offline (provider transport patched where AI is involved)."""
from django.urls import reverse

from . import services
from .test_engine import EngineFixture, answer_body


class ClarificationTests(EngineFixture):
    def test_model_question_is_replaced_by_a_contextual_choice(self):
        conv = self.start()
        self.say(conv, "rod seals around 18 mm")

        def model(context):
            return answer_body({"intent": "unclear", "result_refs": [], "values": [], "question": "Which one do you mean?"})
        reply = self.say(conv, "hmm the blue one i reckon", live=True, model=model)
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertNotIn("Which one do you mean", reply.text)
        self.assertIn("1) ", reply.text)
        self.assertEqual(reply.data["suggestions"][0], "Use the first one")
        self.assertEqual(reply.data["worded_by"], "local")

    def test_bare_number_on_a_draft_offers_the_missing_fields_first(self):
        conv = self.start()
        self.say(conv, "new rod seal like QA-RS-1800, call it TEST-S13-1, nominal 18 mm")
        reply = self.say(conv, "26")
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertIn("Is 26 mm the outer diameter (still missing)?", reply.text)
        self.assertEqual(reply.data["suggestions"][:2], ["Outer diameter 26 mm", "Width 26 mm"])
        self.say(conv, reply.data["suggestions"][0])
        self.assertEqual(self.pending(conv)[("field", "outer_mm")].value, "26")


class SealSupplierTests(EngineFixture):
    def stage(self, name="supplier-gaskets.csv"):
        from django.conf import settings
        from . import sources
        document = sources.stage(self.employee, self.ws.pk, name, (settings.BASE_DIR / "fixtures" / name).read_bytes())
        return sources.confirm(self.employee, self.ws.pk, document.pk)

    def test_fill_missing_from_supplier_sheet_keeps_employee_values(self):
        self.stage()
        conv = self.start()
        self.say(conv, "new purchased gasket, call it TEST-S13-GK, nominal 20 mm")
        reply = self.say(conv, "Check the supplier sheet and fill in whatever information we're missing")
        pending = self.pending(conv)
        self.assertEqual((pending[("field", "pack")].value, pending[("field", "pack")].origin), ("50", "imported"))
        self.assertEqual(pending[("field", "nominal_mm")].origin, "supplied")
        self.assertIn("kept everything you'd already given", reply.text)
        item = self.apply(conv)
        self.assertEqual(item.revisions.get(number=item.number).evidence["pack"]["source"], "supplier document")

    def test_disagreeing_supplier_row_is_reported_not_used(self):
        self.stage()
        conv = self.start()
        self.say(conv, "new purchased gasket, call it TEST-S13-GK2, nominal 20 mm, supplier AX-2002, pack 10")
        reply = self.say(conv, "use the info from the supplier doc but keep my numbers")
        self.assertIn("disagrees", reply.text)
        self.assertEqual(self.pending(conv)[("field", "pack")].value, "10")


class InlineErrorTests(EngineFixture):
    def test_rejected_form_returns_to_the_page_with_the_problem(self):
        item = services.create(self.employee, self.ws.pk, "TEST-S13-ERR", "rod")
        self.client.force_login(self.employee)
        page = reverse("item", args=[self.ws.pk, item.pk])
        response = self.client.post(reverse("submit", args=[self.ws.pk, item.pk]), {"number": item.number},
                                    HTTP_REFERER="http://testserver" + page, follow=True)
        self.assertEqual(response.redirect_chain[-1][0], page)
        self.assertContains(response, "Not saved:")
        self.assertContains(response, 'role="alert"')
