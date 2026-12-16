"""Session 17: supplier-document versioning and supersession (D-70)."""
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from . import services, sources
from .models import SourceDocument
from .test_engine import EngineFixture

V1 = (settings.BASE_DIR / "fixtures" / "supplier-gaskets.csv").read_bytes()
# Issue 2 of the same fictional list: AX-2002 moves to 21 mm, AX-1902 is withdrawn, AX-3002 is new.
V2 = V1.decode().replace("AX-2002,Flat ring gasket 20 mm (fictional),20,", "AX-2002,Flat ring gasket 21 mm (fictional),21,") \
    .replace("AX-1902,Flat ring gasket 19 mm (fictional),19,50,CNAF-1,0.42\n", "") + \
    "AX-3002,Flat ring gasket 30 mm (fictional),30,25,CNAF-1,0.70\n"


class SupersessionTests(EngineFixture):
    def stage(self, name, data, user=None):
        user = user or self.employee
        document = sources.stage(user, self.ws.pk, name, data if isinstance(data, bytes) else data.encode())
        return sources.confirm(user, self.ws.pk, document.pk)

    def test_newer_version_replaces_older_for_new_work_with_a_change_summary(self):
        old = self.stage("supplier-gaskets v1.csv", V1)
        new = self.stage("supplier-gaskets v2.csv", V2)
        self.assertEqual(sources.likely_predecessor(self.ws.pk, new), old)
        before = {r["values"]["supplier"] for r in sources.find_rows(self.ws.pk, limit=None)}
        self.assertIn("AX-1902", before)
        summary = sources.supersede(self.employee, self.ws.pk, old.pk, new.pk, "Issue 2")
        self.assertIn({"key": "AX-2002", "field": "nominal_mm", "old": "20", "new": "21"}, summary["changed"])
        self.assertEqual(summary["added"], ["AX-3002"])
        self.assertEqual(summary["removed"], ["AX-1902"])
        rows = sources.find_rows(self.ws.pk, limit=None)
        self.assertEqual({r["document"] for r in rows}, {str(new.pk)})
        self.assertNotIn("AX-1902", {r["values"]["supplier"] for r in rows})
        self.assertEqual(sources.find_rows(self.ws.pk, supplier="AX-2002")[0]["values"]["nominal_mm"], "21")
        # Old rows are unchanged and still readable for explaining approved records.
        old.refresh_from_db()
        self.assertEqual(old.superseded_by, new)
        self.assertIsNone(sources.confirmed_row(self.ws.pk, old.pk, 3))
        self.assertEqual(sources.confirmed_row(self.ws.pk, old.pk, 3, historical=True)["values"]["nominal_mm"], "20")
        self.assertIsNone(sources.row_value(self.ws.pk, old.pk, 3, "nominal_mm"))
        self.assertIn("replaced by supplier-gaskets v2.csv", sources.superseded_note(self.ws.pk, old.pk))
        self.assertEqual(sources.lineage(new), [old])

    def test_supersession_rules(self):
        old = self.stage("a.csv", V1)
        new = self.stage("b.csv", V2)
        staged = sources.stage(self.employee, self.ws.pk, "c.csv", (V2 + "AX-9,X,9,1,CNAF-1,1\n").encode())
        cases = {
            "self": (old.pk, old.pk, ValidationError),
            "unconfirmed": (old.pk, staged.pk, ValidationError),
            "unknown": (old.pk, "00000000-0000-0000-0000-000000000000", PermissionDenied),
            "garbage": (old.pk, "not-a-uuid", PermissionDenied),
        }
        for name, (a, b, error) in cases.items():
            with self.subTest(name), self.assertRaises(error):
                sources.supersede(self.employee, self.ws.pk, a, b)
        with self.assertRaises(PermissionDenied):
            sources.supersede(self.stranger, self.other.pk, old.pk, new.pk)
        sources.supersede(self.employee, self.ws.pk, old.pk, new.pk)
        with self.assertRaises(ValidationError):
            sources.supersede(self.employee, self.ws.pk, old.pk, new.pk)
        third = self.stage("d.csv", V2 + "AX-9,X,9,1,CNAF-1,1\n")
        with self.assertRaises(ValidationError):         # the replaced document cannot replace another
            sources.supersede(self.employee, self.ws.pk, third.pk, old.pk)

    def test_approved_evidence_stays_reproducible_and_pending_suggestions_are_refused(self):
        old = self.stage("supplier-gaskets.csv", V1)
        conversation = self.start()
        self.say(conversation, "find supplier part AX-2002 in the supplier list")
        self.say(conversation, "create a new gasket from the first supplier row based on QA-GK-1900, call it TEST-GK-V1")
        item = self.apply(conversation)
        facts_before = services.detail(self.owner, self.ws.pk, item.pk)["facts"]
        # A second conversation prepares a suggestion from the old document, then the list is replaced.
        later = self.start()
        self.say(later, "find supplier part AX-2002 in the supplier list")
        self.say(later, "create a new gasket from the first supplier row based on QA-GK-1900, call it TEST-GK-V1B")
        new = self.stage("supplier-gaskets issue 2.csv", V2)
        sources.supersede(self.owner, self.ws.pk, old.pk, new.pk)
        view = services.detail(self.owner, self.ws.pk, item.pk)
        self.assertEqual(view["facts"], facts_before)
        self.assertIn("since replaced by supplier-gaskets issue 2.csv", view["evidence"]["nominal_mm"])
        with self.assertRaises(ValidationError) as caught:
            self.apply(later)
        self.assertIn("was replaced by supplier-gaskets issue 2.csv", " ".join(caught.exception.messages))
        # Asking again now uses the current document.
        fresh = self.say(self.start(), "find supplier part AX-2002 in the supplier list")
        self.assertEqual(fresh.data["sources"][0]["document"], str(new.pk))

    def test_owner_records_a_new_version_on_the_page(self):
        old = self.stage("supplier-gaskets 2025.csv", V1, self.owner)
        new = self.stage("supplier-gaskets 2026.csv", V2, self.owner)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("source", args=[self.ws.pk, new.pk]))
        self.assertContains(page, "This document replaces")
        self.assertContains(page, f'value="{old.pk}" selected')
        response = self.client.post(reverse("sources", args=[self.ws.pk]),
                                    {"document": new.pk, "replaces": old.pk, "note": "2026 issue"}, follow=True)
        self.assertContains(response, "Recorded as the current version")
        self.assertContains(response, "AX-3002")
        page = self.client.get(reverse("source", args=[self.ws.pk, old.pk]))
        self.assertContains(page, "Replaced by")
        self.assertContains(page, "2026 issue")
        self.assertEqual(SourceDocument.objects.get(pk=old.pk).superseded_by_id, new.pk)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post(reverse("sources", args=[self.ws.pk]),
                                          {"document": new.pk, "replaces": old.pk}).status_code, 403)

    def test_assistant_explains_changed_and_withdrawn_supplier_parts(self):
        old = self.stage("supplier-gaskets v1.csv", V1)
        new = self.stage("supplier-gaskets v2.csv", V2)
        sources.supersede(self.employee, self.ws.pk, old.pk, new.pk)
        changed = self.say(self.start(), "find supplier part AX-2002 in the supplier list")
        self.assertIn("nominal diameter was 20", changed.text)
        self.assertIn("current", changed.text)
        withdrawn = self.say(self.start(), "find supplier part AX-1902 in the supplier list")
        self.assertIn("replaced by supplier-gaskets v2.csv", withdrawn.text)
        self.assertEqual(withdrawn.data["sources"], [])
