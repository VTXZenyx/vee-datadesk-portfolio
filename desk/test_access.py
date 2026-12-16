"""HTTP-level confidentiality and authorization sweep using synthetic canary values.

Every request below goes through the real URL routing, middleware, decorators and templates.
Hidden buttons are never relied on: forbidden actions are sent directly.
"""
from io import BytesIO
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from . import services as svc
from .models import Audit, Export, Item, Membership, Revision, Workspace

NOTES = "CANARY-NOTES-7731"
COST = "987654.32"
DRAWING = "CANARY-DRAW-5512"
SUPPLIER = "CANARY-SUPPLIER-4410"
REVIEW_NOTE = "CANARY-REVIEW-NOTE-2093"
RESTRICTED = (NOTES, COST, DRAWING, SUPPLIER, REVIEW_NOTE)
ROLES = ("operator", "reviewer", "publisher", "steward")


class CanaryWorkspace(TestCase):
    """One released rod and one released gasket, each carrying restricted canaries."""

    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user
        cls.ws = Workspace.objects.create(name="Canary workshop")
        cls.foreign_ws = Workspace.objects.create(name="Foreign workshop")
        cls.users = {}
        for role in ROLES:
            cls.users[role] = user(role)
            Membership.objects.create(user=cls.users[role], workspace=cls.ws, role=role)
        cls.foreign = user("foreign_steward")
        Membership.objects.create(user=cls.foreign, workspace=cls.foreign_ws, role="steward")
        op, st, rv = cls.users["operator"], cls.users["steward"], cls.users["reviewer"]
        w = cls.ws.pk
        # Rod: operator facts, a return carrying a private reviewer note, steward-attested cost.
        rod = svc.create(op, w, "000073", "rod")
        rev = svc.save(op, w, rod.pk, 1, dict(
            classification="Seal", grade="P-7", nominal_mm="24.500", outer_mm="32.25", width_mm="4.0",
            drawing=DRAWING, drawing_rev="A", notes=NOTES), True)
        svc.submit(op, w, rod.pk, rev.number)
        svc.review(rv, w, rod.pk, rev.number, False, REVIEW_NOTE, svc.CORRECTIONS[2])
        rev = svc.save(st, w, rod.pk, rev.number, {"cost": COST}, True)
        svc.submit(st, w, rod.pk, rev.number)
        svc.review(rv, w, rod.pk, rev.number, True)
        cls.rod, cls.rod_rev = rod, rev
        # Gasket: purchased route with a restricted supplier reference.
        gasket = svc.create(op, w, "Δ-GK-000000000000000000047", "gasket")
        grev = svc.save(op, w, gasket.pk, 1, dict(
            classification="Gasket", grade="G-9", nominal_mm="18.75", supplier=SUPPLIER, pack="8",
            notes=NOTES), True)
        svc.submit(op, w, gasket.pk, grev.number)
        svc.review(rv, w, gasket.pk, grev.number, True)
        cls.gasket, cls.gasket_rev = gasket, grev
        cls.internal = svc.publish(st, w, rod.pk, rev.number, "internal")

    def as_role(self, role):
        self.client.force_login(self.users[role] if role in self.users else self.foreign)

    def url(self, name, *args):
        return reverse(name, args=[self.ws.pk, *args])

    def assertClean(self, content, where):
        for marker in RESTRICTED:
            self.assertNotIn(marker.encode(), content, f"{marker} leaked through {where}")


class PublisherConfidentialityTests(CanaryWorkspace):
    def test_publisher_never_receives_restricted_values_through_any_page_search_or_file(self):
        self.as_role("publisher")
        pages = [
            self.url("catalogue"),
            self.url("catalogue") + "?q=000073",
            self.url("catalogue") + "?nominal_mm=24.500",
            self.url("catalogue") + "?family=gasket",
            self.url("item", self.rod.pk),
            self.url("item", self.gasket.pk),
            self.url("released_snapshot", self.rod.pk, self.rod_rev.number),
            self.url("released_snapshot", self.gasket.pk, self.gasket_rev.number),
        ]
        for path in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertClean(response.content, path)
        for item, rev in ((self.rod, self.rod_rev), (self.gasket, self.gasket_rev)):
            response = self.client.post(self.url("publish", item.pk), {"number": rev.number, "audience": "customer"})
            self.assertEqual(response.status_code, 302)
            export = Export.objects.get(approval__revision=rev, audience="customer")
            data = self.client.get(self.url("download", export.pk)).content
            with ZipFile(BytesIO(data)) as package:
                for part in package.namelist():
                    self.assertClean(package.read(part), f"customer XLSX part {part}")
            self.assertClean(self.client.get(self.url("item", item.pk)).content, "item page after export")

    def test_customer_export_has_exactly_the_allowlisted_columns_and_values(self):
        export = svc.publish(self.users["publisher"], self.ws.pk, self.gasket.pk, self.gasket_rev.number)
        sheet = load_workbook(BytesIO(bytes(export.payload))).active
        rows = [tuple(cell.value for cell in row) for row in sheet.iter_rows()]
        self.assertEqual(rows, [
            ("material_id", "family", "classification", "grade", "nominal_mm",
             "short_description", "customer_description"),
            ("Δ-GK-000000000000000000047", "gasket", "Gasket", "G-9", "18.75",
             "Gasket G-9 18.75 mm", "Gasket, grade G-9, nominal size 18.75 mm."),
        ])
        self.assertTrue(all(cell.data_type == "s" for row in sheet.iter_rows() for cell in row))

    def test_restricted_values_are_not_searchable_or_filterable(self):
        self.as_role("publisher")
        for query in ({"q": NOTES}, {"q": DRAWING}, {"q": SUPPLIER}):
            response = self.client.get(self.url("catalogue"), query)
            self.assertNotContains(response, f'href="{self.url("item", self.rod.pk)}"')
            self.assertContains(response, "No matching products")
        for query in ({"cost": COST}, {"notes": NOTES}, {"supplier": SUPPLIER}):
            response = self.client.get(self.url("catalogue"), query)
            self.assertEqual(response.status_code, 400)
            self.assertClean(response.content, f"rejected filter {list(query)}")

    def test_publisher_cannot_create_or_retrieve_internal_output(self):
        self.as_role("publisher")
        response = self.client.post(self.url("publish", self.rod.pk), {"number": self.rod_rev.number, "audience": "internal"})
        self.assertEqual(response.status_code, 403)
        response = self.client.get(self.url("download", self.internal.pk))
        self.assertEqual(response.status_code, 403)
        self.assertClean(response.content, "denied internal download")


class EmployeeConfidentialityTests(CanaryWorkspace):
    def test_operator_cannot_see_cost_or_private_review_note_but_sees_fixed_correction(self):
        self.as_role("operator")
        for path in (self.url("item", self.rod.pk),
                     self.url("released_snapshot", self.rod.pk, self.rod_rev.number)):
            response = self.client.get(path)
            self.assertNotContains(response, COST)
            self.assertNotContains(response, REVIEW_NOTE)
        self.assertContains(self.client.get(self.url("item", self.rod.pk)), svc.CORRECTIONS[2])

    def test_operator_cannot_write_cost_and_no_revision_is_created(self):
        self.as_role("operator")
        before = Revision.objects.count()
        response = self.client.post(self.url("save", self.rod.pk), {"number": self.rod_rev.number, "cost": "1.00"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Revision.objects.count(), before)

    def test_reviewer_and_steward_can_read_the_private_note(self):
        for role in ("reviewer", "steward"):
            self.as_role(role)
            self.assertContains(self.client.get(self.url("item", self.rod.pk)), REVIEW_NOTE)

    def test_internal_export_contains_restricted_fields_only_for_the_steward(self):
        self.as_role("steward")
        data = self.client.get(self.url("download", self.internal.pk)).content
        rows = list(load_workbook(BytesIO(data)).active.values)
        self.assertEqual(len(rows[0]), 16)
        self.assertEqual(dict(zip(rows[0], rows[1]))["cost"], COST)
        for role in ("operator", "reviewer"):
            self.as_role(role)
            self.assertEqual(self.client.get(self.url("download", self.internal.pk)).status_code, 403)


class AuthorizationMatrixTests(CanaryWorkspace):
    def actions(self):
        rod, rev = self.rod, self.rod_rev
        return {
            "save": (lambda: self.client.post(self.url("save", rod.pk), {"number": rev.number, "grade": "Z"}), {"operator", "steward"}),
            "submit": (lambda: self.client.post(self.url("submit", rod.pk), {"number": rev.number}), {"operator", "steward"}),
            "review": (lambda: self.client.post(self.url("review", rod.pk), {"number": rev.number, "decision": "approve"}), {"reviewer"}),
            "publish": (lambda: self.client.post(self.url("publish", rod.pk), {"number": rev.number, "audience": "customer"}), {"publisher", "steward"}),
            "new": (lambda: self.client.post(self.url("new"), {"material_id": "MATRIX", "family": "rod"}), {"operator", "steward"}),
            "import": (lambda: self.client.get(self.url("import")), {"steward"}),
            "download": (lambda: self.client.get(self.url("download", self.internal.pk)), {"steward"}),
            "reconcile": (lambda: self.client.post(self.url("reconcile", self.internal.pk), {"confirmed": "yes"}), {"steward"}),
        }

    def test_every_role_is_denied_every_action_outside_its_grant(self):
        for role in ROLES:
            self.as_role(role)
            for name, (send, allowed) in self.actions().items():
                if role in allowed:
                    continue
                with self.subTest(role=role, action=name):
                    events = Audit.objects.count()
                    response = send()
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(Audit.objects.count(), events)

    def test_foreign_workspace_member_gets_no_access_or_signal(self):
        self.as_role("foreign")
        targets = [
            ("get", reverse("catalogue", args=[self.ws.pk])),
            ("get", reverse("item", args=[self.ws.pk, self.rod.pk])),
            ("get", reverse("download", args=[self.ws.pk, self.internal.pk])),
            ("post", reverse("save", args=[self.ws.pk, self.rod.pk])),
        ]
        for method, path in targets:
            with self.subTest(path=path):
                response = getattr(self.client, method)(path, {"number": 1} if method == "post" else {})
                self.assertEqual(response.status_code, 403)
                self.assertClean(response.content, path)
                self.assertNotContains(response, "000073", status_code=403)
        # Reaching the record through the foreign member's own workspace reveals nothing either.
        for name, args in (("item", [self.rod.pk]), ("download", [self.internal.pk]),
                           ("released_snapshot", [self.rod.pk, self.rod_rev.number])):
            response = self.client.get(reverse(name, args=[self.foreign_ws.pk, *args]))
            self.assertEqual(response.status_code, 404)
            self.assertClean(response.content, name)

    def test_anonymous_requests_are_sent_to_sign_in(self):
        for path in (self.url("download", self.internal.pk), self.url("item", self.rod.pk)):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)

    def test_inactive_member_loses_access_immediately(self):
        self.as_role("publisher")
        self.users["publisher"].is_active = False
        self.users["publisher"].save()
        response = self.client.get(self.url("catalogue"))
        self.assertIn(response.status_code, (302, 403))


class ResponseHardeningTests(CanaryWorkspace):
    def test_security_headers_and_no_caching_of_records(self):
        self.as_role("steward")
        response = self.client.get(self.url("item", self.rod.pk))
        self.assertIn("default-src 'self'", response["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", response["Cache-Control"])

    def test_download_is_named_by_audience_and_revision_and_is_audited(self):
        self.as_role("steward")
        response = self.client.get(self.url("download", self.internal.pk))
        # Session 32 (D-204): the name carries the revision the product page shows (stored 3 = "Revision 2" here,
        # first submitted at stored revision 2); the audit keeps the stored number.
        shown = svc.revision_no(self.rod.pk, self.rod_rev.number)
        self.assertEqual((self.rod_rev.number, shown), (3, 2))
        self.assertIn(f"datadesk-internal-revision-{shown}-", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        event = Audit.objects.filter(kind="downloaded").latest("pk")
        self.assertEqual((event.item_id, event.number), (self.rod.pk, self.rod_rev.number))

    def test_markup_in_facts_is_escaped(self):
        self.as_role("operator")
        item = svc.create(self.users["operator"], self.ws.pk, "<script>x</script>", "rod")
        response = self.client.get(self.url("item", item.pk))
        self.assertNotContains(response, "<script>x</script>")
        self.assertContains(response, "&lt;script&gt;x&lt;/script&gt;")

    def test_field_errors_keep_the_employees_input_and_save_nothing(self):
        self.as_role("operator")
        item = svc.create(self.users["operator"], self.ws.pk, "KEEP", "rod")
        response = self.client.post(self.url("save", item.pk), {
            "number": 1, "grade": "P-9", "nominal_mm": "12 kg", "outer_mm": "30", "verify": "grade"})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'value="P-9"', status_code=400)
        self.assertContains(response, 'value="12 kg"', status_code=400)
        self.assertContains(response, 'aria-invalid="true"', status_code=400)
        self.assertContains(response, "Nothing was saved", status_code=400)
        self.assertEqual(Item.objects.get(pk=item.pk).number, 1)

    def test_duplicate_identifier_on_create_keeps_the_typed_value(self):
        self.as_role("operator")
        response = self.client.post(self.url("new"), {"material_id": "000073", "family": "rod"})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "already exists", status_code=400)
        self.assertContains(response, 'value="000073"', status_code=400)
