"""Session 02: retrieval, comparison, historical reuse, timelines and role-aware summaries."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from . import catalogue, overview, services as svc
from .catalogue import CatalogueQuery as Q
from .test_access import COST, NOTES, CanaryWorkspace
from .test_services import GASKET, ROD, DomainSetup


class SearchTests(DomainSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.rod, self.rod_rev = self.release()
        self.gasket = svc.create(self.operator, self.w, "000099", "gasket")
        svc.save(self.operator, self.w, self.gasket.pk, 1, GASKET, True)

    def ids(self, user, **query):
        return [r["material_id"] for r in catalogue.search(user, self.w, Q(**query))["results"]]

    def test_exact_identifier_ranks_first_and_keeps_leading_zeros(self):
        found = catalogue.search(self.operator, self.w, Q(q="000073"))
        self.assertEqual(found["results"][0]["material_id"], "000073")
        self.assertIn("Exact product code", found["results"][0]["matched"])
        self.assertEqual(self.ids(self.operator, q="73"), ["000073"])

    def test_filters_combine_and_count_is_scoped(self):
        self.assertEqual(self.ids(self.operator, family="gasket"), ["000099"])
        self.assertEqual(self.ids(self.operator, grade="Q"), ["000073"])
        self.assertEqual(self.ids(self.operator, nominal_min="5", nominal_max="5"), ["000099"])
        self.assertEqual(self.ids(self.operator, status="draft"), ["000099"])
        self.assertEqual(catalogue.search(self.operator, self.w, Q(classification="Gasket"))["count"], 1)
        # Publishers only ever count released revisions.
        self.assertEqual(catalogue.search(self.publisher, self.w, Q())["count"], 1)

    def test_invalid_filters_are_rejected(self):
        for query in (Q(nominal_min="abc"), Q(nominal_min="9", nominal_max="1"), Q(sort="cost"),
                      Q(status="secret"), Q(q="x" * 97)):
            with self.subTest(query=query), self.assertRaises(ValidationError):
                catalogue.search(self.operator, self.w, query)
        with self.assertRaises(ValidationError):
            catalogue.search(self.publisher, self.w, Q(status="draft"))

    def test_pagination_is_bounded(self):
        for n in range(30):
            svc.create(self.operator, self.w, f"PAGE-{n:02d}", "rod")
        first = catalogue.search(self.operator, self.w, Q(q="PAGE"))
        self.assertEqual((first["count"], len(first["results"])), (30, catalogue.PAGE_SIZE))
        second = catalogue.search(self.operator, self.w, Q(q="PAGE", page=2))
        self.assertEqual(len(second["results"]), 5)

    def test_publisher_text_search_ignores_editor_only_fields(self):
        # ROD carries drawing DEMO-PRIVATE; editors may match it, publishers may not.
        self.assertEqual(self.ids(self.operator, q="DEMO-PRIVATE"), ["000073"])
        self.assertEqual(self.ids(self.publisher, q="DEMO-PRIVATE"), [])
        self.assertEqual(self.ids(self.publisher, q="SECRET-ALBATROSS"), [])
        self.assertEqual(self.ids(self.operator, q="SECRET-ALBATROSS"), [])

    def test_publisher_sees_last_release_while_a_draft_is_pending(self):
        svc.save(self.operator, self.w, self.rod.pk, self.rod_rev.number, {"grade": "NEWGRADE"}, True)
        self.assertEqual(self.ids(self.publisher, grade="Q"), ["000073"])
        self.assertEqual(self.ids(self.publisher, q="NEWGRADE"), [])
        facets = catalogue.search(self.publisher, self.w, Q())["facets"]
        self.assertNotIn("NEWGRADE", facets["grade"])


class SimilarityAndComparisonTests(DomainSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.a, self.a_rev = self.release()
        twin = svc.create(self.operator, self.w, "TWIN", "rod")
        rev = svc.save(self.operator, self.w, twin.pk, 1, ROD, True)
        svc.submit(self.operator, self.w, twin.pk, rev.number, _existing_catalogue=True)
        svc.review(self.reviewer, self.w, twin.pk, rev.number, True)
        self.twin = twin
        near = svc.create(self.operator, self.w, "NEAR", "rod")
        rev = svc.save(self.operator, self.w, near.pk, 1, {**ROD, "nominal_mm": "11", "grade": "Z"}, True)
        svc.submit(self.operator, self.w, near.pk, rev.number)
        svc.review(self.reviewer, self.w, near.pk, rev.number, True)
        self.near = near

    def test_identical_technical_facts_are_flagged_as_possible_duplicates_not_equivalents(self):
        ranked = catalogue.similar(self.operator, self.w, "rod", ROD, exclude=self.a.pk)
        self.assertEqual(ranked[0]["material_id"], "TWIN")
        self.assertTrue(ranked[0]["duplicate"])
        self.assertFalse(ranked[1]["duplicate"])
        self.assertIn("grade", ranked[1]["differences"])
        self.assertEqual(ranked[0]["reusable"], ["classification", "grade"])
        dupes = catalogue.possible_duplicates(self.operator, self.w, self.a.pk)
        self.assertEqual([d["material_id"] for d in dupes], ["TWIN"])

    def test_similarity_for_publishers_compares_only_public_fields(self):
        ranked = catalogue.similar(self.publisher, self.w, "rod", ROD)
        compared = set().union(*[set(r["matches"]) | set(r["differences"]) | set(r["unknown"]) for r in ranked])
        self.assertLessEqual(compared, {"classification", "grade", "nominal_mm"})

    def test_missing_target_facts_are_unknown_not_matches(self):
        ranked = catalogue.similar(self.operator, self.w, "rod", {"grade": "Q"})
        self.assertIn("outer_mm", ranked[0]["unknown"])
        self.assertFalse(ranked[0]["duplicate"])

    def test_comparison_verdicts_and_bounds(self):
        result = catalogue.compare(self.operator, self.w, [self.a.pk, self.twin.pk, self.near.pk])
        verdicts = {r["field"]: r["verdict"] for r in result["rows"]}
        self.assertEqual(verdicts["classification"], "match")
        self.assertEqual(verdicts["grade"], "differs")
        self.assertNotIn("cost", verdicts)
        with self.assertRaises(ValidationError):
            catalogue.compare(self.operator, self.w, [self.a.pk])
        with self.assertRaises(PermissionDenied):
            catalogue.compare(self.operator, self.other, [self.a.pk, self.twin.pk])


class HistoricalReuseTests(DomainSetup, TestCase):
    def test_last_release_stays_reusable_while_a_newer_draft_is_pending(self):
        item, rev = self.release()
        svc.save(self.operator, self.w, item.pk, rev.number, {"grade": "PENDING"}, True)
        variant = svc.create(self.operator, self.w, "VAR", "rod", reference_id=item.pk, reference_number=rev.number)
        head = variant.revisions.get()
        self.assertEqual(head.facts["grade"], "Q")  # from the approval, never from the pending draft
        self.assertEqual(head.evidence["grade"]["revision"], rev.number)
        with self.assertRaises(ValidationError):  # a draft number is never an acceptable reference
            svc.create(self.operator, self.w, "VAR2", "rod", reference_id=item.pk, reference_number=rev.number + 1)
        with self.assertRaises(ValidationError):  # new exports still wait for the pending revision
            svc.publish(self.publisher, self.w, item.pk, rev.number)

    def test_timeline_labels_authoritative_and_superseded_revisions(self):
        item, first = self.release()
        second = svc.save(self.operator, self.w, item.pk, first.number, {"grade": "M"}, True)
        svc.submit(self.operator, self.w, item.pk, second.number)
        svc.review(self.reviewer, self.w, item.pk, second.number, True)
        svc.save(self.operator, self.w, item.pk, second.number, {"grade": "N"}, True)
        labels = {r["number"]: r["label"] for r in svc.detail(self.operator, self.w, item.pk)["timeline"]}
        self.assertEqual(labels[first.number], "Superseded approval")
        self.assertEqual(labels[second.number], "Current approval")
        self.assertEqual(labels[second.number + 1], "Pending draft")
        self.assertEqual(labels[1], "Superseded draft")
        publisher = svc.detail(self.publisher, self.w, item.pk)["timeline"]
        self.assertEqual([r["number"] for r in publisher], [second.number, first.number])

    def test_structured_assessment_distinguishes_states(self):
        item = svc.create(self.operator, self.w, "STATES", "rod")
        svc.save(self.operator, self.w, item.pk, 1, {"grade": "?", "drawing_rev": "N/A", "nominal_mm": "9",
                                                   "outer_mm": "8"}, False)
        kinds = {(a["kind"], a["field"]) for a in svc.detail(self.operator, self.w, item.pk)["assessment"]}
        self.assertTrue({("unknown", "grade"), ("not_applicable", "drawing_rev"), ("missing", "width_mm"),
                         ("conflict", "outer_mm"), ("unverified", None)} <= kinds)


class OverviewConfidentialityTests(CanaryWorkspace):
    def test_counts_queue_and_activity_respect_roles(self):
        op = overview.summary(self.users["operator"], self.ws.pk)
        self.assertEqual(op["counts"]["approved"], 2)
        pub = overview.summary(self.users["publisher"], self.ws.pk)
        self.assertEqual(pub["counts"], {"historical": 0, "draft": 0, "review": 0, "returned": 0, "approved": 2})
        kinds = {e["kind"] for e in pub["recent"]}
        self.assertLessEqual(kinds, set(overview.PUBLISHER_EVENTS))
        self.assertNotIn("returned", kinds)
        for role in ("operator", "reviewer", "publisher", "steward"):
            text = str(overview.summary(self.users[role], self.ws.pk)) + str(overview.activity(self.users[role], self.ws.pk))
            self.assertNotIn(COST, text)
            self.assertNotIn(NOTES, text)

    def test_review_queue_marks_contributors_ineligible(self):
        op, rv = self.users["operator"], self.users["reviewer"]
        item = svc.create(op, self.ws.pk, "QUEUE-1", "gasket")
        rev = svc.save(op, self.ws.pk, item.pk, 1, GASKET, True)
        svc.submit(op, self.ws.pk, item.pk, rev.number)
        queue = overview.review_queue(rv, self.ws.pk)
        self.assertEqual([(q["material_id"], q["can_decide"]) for q in queue], [("QUEUE-1", True)])
        self.assertEqual(overview.review_queue(self.users["publisher"], self.ws.pk), [])
        self.assertEqual(overview.pending_exports(self.users["publisher"], self.ws.pk), [])
        self.assertEqual(len(overview.pending_exports(self.users["steward"], self.ws.pk)), 1)

    def test_comparison_never_exposes_restricted_values(self):
        result = catalogue.compare(self.users["publisher"], self.ws.pk, [self.rod.pk, self.gasket.pk])
        self.assertNotIn(COST, str(result))
        self.assertNotIn(NOTES, str(result))
        self.assertLessEqual({r["field"] for r in result["rows"]},
                             {"material_id", "family", "classification", "grade", "nominal_mm"})
        operator = catalogue.compare(self.users["operator"], self.ws.pk, [self.rod.pk, self.gasket.pk])
        self.assertNotIn(COST, str(operator))


class Pass2RegressionTests(CanaryWorkspace):
    def test_publisher_activity_hides_other_users_internal_exports(self):
        from .models import Audit
        self.assertTrue(Audit.objects.filter(kind="exported", actor=self.users["steward"]).exists())
        events = overview.activity(self.users["publisher"], self.ws.pk)
        self.assertFalse([e for e in events if e["actor"] == "steward" and e["kind"] != "approved"])

    def test_invalid_assistant_return_target_saves_nothing(self):
        from django.urls import reverse
        from .models import Revision
        self.client.force_login(self.users["operator"])
        item = svc.create(self.users["operator"], self.ws.pk, "RETURN-1", "rod")
        before = Revision.objects.count()
        response = self.client.post(reverse("save", args=[self.ws.pk, item.pk]),
                                    {"number": 1, "grade": "P-1", "return_to": "00000000-0000-0000-0000-000000000000"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Revision.objects.count(), before)


class Session02PageAccessTests(CanaryWorkspace):
    def get(self, role, name, *args, query=""):
        from django.urls import reverse
        self.as_role(role)
        return self.client.get(reverse(name, args=[self.ws.pk, *args]) + query)

    def test_new_pages_deny_roles_outside_their_grant(self):
        from django.urls import reverse
        denied = [("publisher", "queue"), ("publisher", "assistant"), ("reviewer", "assistant"),
                  ("operator", "transfers"), ("reviewer", "transfers")]
        for role, name in denied:
            with self.subTest(role=role, page=name):
                self.assertEqual(self.get(role, name).status_code, 403)
        self.as_role("reviewer")
        response = self.client.post(reverse("assistant", args=[self.ws.pk]), {"text": "rod similar to 000073"})
        self.assertEqual(response.status_code, 403)

    def test_publisher_new_pages_never_show_restricted_values(self):
        pages = [("overview", (), ""), ("catalogue", (), "?q=000073"), ("catalogue", (), "?grade=P-7&sort=nominal"),
                 ("compare", (), f"?ids={self.rod.pk}&ids={self.gasket.pk}"), ("activity", (), ""), ("transfers", (), "")]
        for name, args, query in pages:
            with self.subTest(page=name, query=query):
                response = self.get("publisher", name, *args, query=query)
                self.assertEqual(response.status_code, 200)
                self.assertClean(response.content, f"{name}{query}")

    def test_operator_pages_never_show_cost_or_review_note(self):
        for name, query in (("overview", ""), ("catalogue", "?q=0"), ("queue", ""), ("activity", ""),
                            ("compare", f"?ids={self.rod.pk}&ids={self.gasket.pk}")):
            response = self.get("operator", name, query=query)
            self.assertNotContains(response, COST)
            self.assertNotContains(response, "CANARY-REVIEW-NOTE-2093")

    def test_catalogue_rejects_unsupported_or_restricted_filters(self):
        for query in ("?cost=1", "?notes=x", "?sort=cost", "?nominal_min=abc", "?q=a&q=b"):
            with self.subTest(query=query):
                self.assertEqual(self.get("operator", "catalogue", query=query).status_code, 400)

    def test_compare_rejects_foreign_or_malformed_ids(self):
        import uuid
        self.assertEqual(self.get("operator", "compare", query=f"?ids={self.rod.pk}&ids={uuid.uuid4()}").status_code, 400)
        self.assertEqual(self.get("operator", "compare", query="?ids=not-a-uuid&ids=x").status_code, 404)
        self.assertEqual(self.get("operator", "compare", query=f"?ids={self.rod.pk}&secret=1").status_code, 400)

    def test_conversations_are_not_reachable_by_other_users(self):
        from django.urls import reverse
        from .ai import orchestrator
        conv, _ = orchestrator.start(self.users["operator"], self.ws.pk)
        self.as_role("steward")
        self.assertEqual(self.client.get(reverse("conversation", args=[self.ws.pk, conv.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("conversation_decide", args=[self.ws.pk, conv.pk]), {}).status_code, 403)
