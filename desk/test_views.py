from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from desk.models import Membership, Workspace


class WorkspaceBrowserTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name="Fictional factory")
        self.operator = get_user_model().objects.create_user("worker")
        Membership.objects.create(user=self.operator, workspace=self.workspace, role="operator")
        self.client.force_login(self.operator)

    def test_anonymous_visitors_must_sign_in(self):
        self.client.logout()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response.url)

    def test_catalogue_provides_keyboard_skip_and_search(self):
        response = self.client.get("/")
        self.assertContains(response, 'href="#main"')
        self.assertContains(response, 'role="search"')          # the search every page has
        self.assertContains(response, "What do you need?")       # Session 27: the overview asks in words
        self.assertIn("no-store", response["Cache-Control"])

    def test_cross_workspace_catalogue_is_denied(self):
        other = Workspace.objects.create(name="Other fictional organization")
        response = self.client.get(reverse("catalogue", args=[other.pk]))
        self.assertIn(response.status_code, (403, 404))
        self.assertNotContains(response, other.name, status_code=response.status_code)

    def test_operator_cannot_upload(self):
        path = reverse("import", args=[self.workspace.pk])
        response = self.client.post(path, {"workbook": SimpleUploadedFile("example.xlsx", b"fictional")})
        self.assertEqual(response.status_code, 403)

    def test_draft_requires_csrf_and_survives_refresh(self):
        path = reverse("new", args=[self.workspace.pk])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        response = client.post(path, {"material_id": "000019", "family": "rod"})
        self.assertEqual(response.status_code, 403)
        response = self.client.post(path, {"material_id": "000019", "family": "rod"}, follow=True)
        self.assertContains(response, "000019")
        self.assertContains(self.client.get(response.request["PATH_INFO"]), "000019")


    def test_invalid_workspace_and_absent_record_return_safe_error(self):
        self.assertEqual(self.client.get("/w/invalid/").status_code, 404)
        response = self.client.get(reverse("item", args=[self.workspace.pk, uuid4()]))
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "Traceback", status_code=404)

    def test_search_rejects_overlong_or_private_filter(self):
        for query in ({"q": "Z" * 97}, {"cost": "PRIVATE-UNSEEN"}):
            with self.subTest(query=list(query)):
                response = self.client.get("/", query)
                self.assertEqual(response.status_code, 400)
                self.assertNotContains(response, "PRIVATE-UNSEEN", status_code=400)

    def test_unrelated_address_parameters_do_not_break_the_home_page(self):
        # Session 08: a sign-in "next" value or tracking parameter on the home address is not a form.
        for query in ({"next": "/"}, {"utm_source": "mail"}, {"fbclid": "x"}):
            with self.subTest(query=list(query)):
                response = self.client.get("/", query)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "unsupported")

    def test_cross_workspace_product_does_not_expose_identity(self):
        from .models import Item
        other = Workspace.objects.create(name="Other organization")
        item = Item.objects.create(workspace=other, material_id="FORBIDDEN-MARKER", family="rod")
        response = self.client.get(reverse("item", args=[self.workspace.pk, item.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "FORBIDDEN-MARKER", status_code=404)


    def test_import_preview_marks_identity_collision_and_hides_confirmation(self):
        from django.conf import settings
        from .models import Item

        Membership.objects.filter(user=self.operator).update(role="steward")
        Item.objects.create(workspace=self.workspace, material_id="000073", family="rod")
        source = (settings.BASE_DIR / "fixtures/catalogue.xlsx").read_bytes()
        response = self.client.post(reverse("import", args=[self.workspace.pk]),
                                    {"workbook": SimpleUploadedFile("fictional.xlsx", source)}, follow=True)
        self.assertContains(response, "Row 2")
        self.assertContains(response, "Import blocked.")
        self.assertNotContains(response, "<button>Confirm import</button>")
