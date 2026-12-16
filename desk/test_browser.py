import re
"""Full synthetic workflow in a real, local Chromium browser and disposable PostgreSQL DB."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from .models import Membership, Workspace


class BrowserWorkflow(StaticLiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace.objects.create(name="Synthetic browser workspace")
        self.other = Workspace.objects.create(name="Other workspace private name")
        self.test_password = os.urandom(18).hex()
        for role in ("operator", "reviewer", "publisher", "steward"):
            user = get_user_model().objects.create_user(role, password=self.test_password)
            Membership.objects.create(workspace=self.workspace, user=user, role=role)

    def sign_in(self, page, role):
        if page.get_by_role("button", name="Sign out").count():
            page.get_by_role("button", name="Sign out").click()
        page.goto(self.live_server_url + reverse("login"))
        page.get_by_label("Username").fill(role)
        page.get_by_label("Password").fill(self.test_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.get_by_role("heading", name="Overview")).to_be_visible()

    def verify_all(self, page, scope=None, typed=True):
        """Session 31 (D-200): values are verified one by one. Typed values are saved first, then every shown value
        is verified through the confirmed "Verify all shown values" list."""
        scope = scope or page
        if typed:
            scope.get_by_role("button", name="Save draft").click()
            scope = page
        scope.get_by_text("Verify all shown values").first.click()
        scope.get_by_role("button", name=re.compile(r"Confirm and verify these \d+ values")).first.click()

    def lookup(self, page, identifier):
        # Session 02 shell: the catalogue is reached from the sidebar and searched with its filter form.
        page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Catalogue").click()
        page.get_by_label("Search", exact=True).fill(identifier)
        page.get_by_role("button", name="Search", exact=True).click()
        page.get_by_role("link", name=identifier, exact=True).click()
        expect(page.get_by_role("heading", name=identifier, exact=True)).to_be_visible()

    def test_import_to_reconciliation_in_chromium(self):
        failures = []
        with sync_playwright() as playwright, TemporaryDirectory() as temp:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1150, "height": 830}, accept_downloads=True)
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            self.sign_in(page, "steward")
            self.assertEqual(page.locator("body").evaluate("node => getComputedStyle(node).marginTop"), "0px")
            page.get_by_role("link", name="Excel import & export").click()
            page.get_by_role("link", name="Import product workbook").click()
            page.get_by_label("Fictional workbook").set_input_files(settings.BASE_DIR / "fixtures/catalogue.xlsx")
            page.get_by_role("button", name="Preview import").click()
            expect(page.get_by_role("heading", name="Import preview")).to_be_visible()
            expect(page.get_by_text("000073", exact=True)).to_be_visible()
            page.get_by_label("I checked the field mapping and source rows.").check()
            page.get_by_role("button", name="Confirm import").click()
            self.lookup(page, "000073")
            self.verify_all(page, typed=False)
            page.get_by_role("button", name="Submit for review").click()
            self.sign_in(page, "reviewer")
            self.lookup(page, "000073")
            page.get_by_role("button", name="Approve revision").click()
            self.sign_in(page, "operator")
            self.lookup(page, "000073")
            page.get_by_role("link", name="Use as reference").click()
            page.get_by_label("New product code").fill("000081")
            page.get_by_role("button", name="Create draft").click()
            edit_url = page.url
            expect(page.get_by_label("Material grade", exact=True)).to_have_value("P-7")
            expect(page.get_by_label("Drawing reference", exact=True)).to_have_value("")
            # Session 31 (D-196, D-200): Submit for review is disabled while validation items are open and says why;
            # the service still refuses a submission sent anyway (desk.test_session31).
            expect(page.get_by_role("button", name="Submit for review")).to_be_disabled()
            expect(page.get_by_text("Blocked:", exact=False).first).to_be_visible()
            self.assertEqual(page.url, edit_url)
            # A locale-formatted decimal is rejected inline; the employee's other entries survive.
            page.get_by_label("Nominal diameter (mm)", exact=True).fill("21,0")
            page.get_by_label("Outer diameter (mm)", exact=True).fill("30.0")
            unsaved = "() => { const e = new Event('beforeunload', {cancelable: true}); dispatchEvent(e); return e.defaultPrevented; }"
            self.assertTrue(page.evaluate(unsaved), "typing must arm the unsaved-change warning")
            page.get_by_role("button", name="Save draft").click()
            expect(page.get_by_role("heading", name="Nothing was saved. Correct the highlighted fields.")).to_be_visible()
            expect(page.get_by_label("Nominal diameter (mm)", exact=True)).to_have_value("21,0")
            expect(page.get_by_label("Nominal diameter (mm)", exact=True)).to_have_attribute("aria-invalid", "true")
            expect(page.get_by_label("Outer diameter (mm)", exact=True)).to_have_value("30.0")
            page.get_by_label("Nominal diameter (mm)", exact=True).fill("21.0")
            page.get_by_label("Outer diameter (mm)", exact=True).fill("30.0")
            page.get_by_label("Width (mm)", exact=True).fill("4.0")
            page.get_by_label("Drawing reference", exact=True).fill("PRIVATE-BROWSER-DRAW")
            page.get_by_label("Drawing revision", exact=True).fill("B")
            page.get_by_label("Internal notes", exact=True).fill("PRIVATE-BROWSER-CANARY")
            page.get_by_role("button", name="Save draft").click()
            self.assertFalse(page.evaluate(unsaved), "a successful save must clear the warning")
            self.verify_all(page, typed=False)
            page.reload()
            expect(page.get_by_label("Drawing revision", exact=True)).to_have_value("B")
            page.get_by_role("button", name="Submit for review").click()
            denied = page.goto(self.live_server_url + reverse("import", args=[self.workspace.pk]))
            self.assertEqual(denied.status, 403)
            self.sign_in(page, "reviewer")
            self.lookup(page, "000081")
            page.get_by_label("If you return it: what should the author correct?").select_option(
                "Check the drawing reference and revision.")
            page.get_by_label("Review note (required when returning; visible to reviewers only)").fill("Check the newest fictional drawing.")
            page.get_by_role("button", name="Return for correction").click()
            self.sign_in(page, "operator")
            self.lookup(page, "000081")
            expect(page.get_by_text("The reviewer returned this revision.", exact=False)).to_be_visible()
            self.assertNotIn("Check the newest fictional drawing.", page.content())
            expect(page.locator(".notice").filter(has_text="Check the drawing reference and revision.")).to_be_visible()
            page.get_by_label("Drawing revision", exact=True).fill("C")
            self.verify_all(page)
            page.get_by_role("button", name="Submit for review").click()
            self.sign_in(page, "reviewer")
            self.lookup(page, "000081")
            page.get_by_role("button", name="Approve revision").click()
            self.sign_in(page, "publisher")
            # Use the first keyboard focus stop to reach main content.
            page.reload()
            page.keyboard.press("Tab")
            expect(page.get_by_role("link", name="Skip to main content")).to_be_focused()
            page.keyboard.press("Enter")
            expect(page.locator("main")).to_be_focused()
            self.lookup(page, "000081")
            self.assertNotIn("PRIVATE-BROWSER", page.content())
            expect(page.get_by_text("Rod seal P-7 21.0 mm", exact=True)).to_be_visible()
            denied = page.goto(self.live_server_url + reverse("catalogue", args=[self.other.pk]))
            self.assertEqual(denied.status, 403)
            self.assertNotIn("Other workspace private name", page.content())
            page.goto(edit_url)
            page.get_by_role("button", name="Generate export").click()
            with page.expect_download() as pending_download:
                page.get_by_role("link", name="Download workbook").click()
            output = Path(temp) / "customer.xlsx"
            pending_download.value.save_as(output)
            with ZipFile(output) as package:
                self.assertTrue(package.namelist())
                for part in package.namelist():
                    self.assertNotIn(b"PRIVATE-BROWSER", package.read(part), part)
            page.get_by_label("I opened the workbook and its values are right.").check()
            page.get_by_role("button", name="Mark as checked").click()
            self.lookup(page, "000081")
            expect(page.get_by_text("Checked", exact=True).first).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            self.assertEqual(failures, [])
            browser.close()


    def test_keyboard_only_sign_in_search_and_verified_save(self):
        """No mouse: Tab/Enter/Space reach sign-in, search, a record, verification and save."""
        from . import services
        operator = get_user_model().objects.get(username="operator")
        item = services.create(operator, self.workspace.pk, "KEY-0042", "rod")
        services.save(operator, self.workspace.pk, item.pk, 1, {"grade": "K-1"}, False)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1150, "height": 830})
            page.goto(self.live_server_url + reverse("login"))
            expect(page.get_by_label("Username")).to_be_focused()  # autofocus
            page.keyboard.type("operator")
            page.keyboard.press("Tab")
            page.keyboard.type(self.test_password)
            page.keyboard.press("Enter")
            expect(page.get_by_role("heading", name="Overview")).to_be_visible()
            search = page.get_by_label("Search products", exact=True)
            for _ in range(20):
                page.keyboard.press("Tab")
                if search.evaluate("node => node === document.activeElement"):
                    break
            expect(search).to_be_focused()
            page.keyboard.type("KEY-0042")
            page.keyboard.press("Enter")
            link = page.get_by_role("link", name="KEY-0042", exact=True)
            link.focus()
            page.keyboard.press("Enter")
            expect(page.get_by_role("heading", name="KEY-0042", exact=True)).to_be_visible()
            checkbox = page.get_by_label(re.compile("^Verify material grade"))
            checkbox.focus()
            page.keyboard.press("Space")
            expect(checkbox).to_be_checked()
            save = page.get_by_role("button", name="Save draft")
            for _ in range(40):          # Session 31: the verify box sits beside its value, not next to Save
                page.keyboard.press("Tab")
                if save.evaluate("node => node === document.activeElement"):
                    break
            expect(save).to_be_focused()
            page.keyboard.press("Enter")
            expect(page.get_by_role("status")).to_have_text("Draft saved.")
            browser.close()

    def test_gasket_assistant_to_reconciliation_in_chromium(self):
        """Second family end to end: compare, assistant proposals, manual completion, return, release."""
        from . import services
        users = {u.username: u for u in get_user_model().objects.all()}
        ws = self.workspace.pk
        for material_id, grade in (("GK-REF-1", "G-9"), ("GK-REF-2", "G-4")):
            ref = services.create(users["operator"], ws, material_id, "gasket")
            rev = services.save(users["operator"], ws, ref.pk, 1, dict(
                classification="Flat gasket", grade=grade, nominal_mm="30", supplier="SUP-OLD-1", pack="10"), True)
            services.submit(users["operator"], ws, ref.pk, rev.number)
            services.review(users["reviewer"], ws, ref.pk, rev.number, True)
        failures = []
        with sync_playwright() as playwright, TemporaryDirectory() as temp:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900}, accept_downloads=True)
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            self.sign_in(page, "operator")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Catalogue").click()
            page.get_by_label("Search", exact=True).fill("GK-REF")
            page.get_by_role("button", name="Search", exact=True).click()
            page.get_by_label("Compare GK-REF-1").check()
            page.get_by_label("Compare GK-REF-2").check()
            page.get_by_role("button", name="Compare selected").click()
            expect(page.get_by_role("heading", name="Compare products")).to_be_visible()
            expect(page.get_by_role("row", name="Material grade G-9 G-4 Differs")).to_be_visible()
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Assistant").click()
            page.get_by_role("textbox", name="Message").fill(
                "Purchased gasket similar to GK-REF-1, nominal 32, pack 25, call it GK-NEW-32")
            page.get_by_role("button", name="Send", exact=True).click()
            expect(page.get_by_text("Create GK-NEW-32", exact=True)).to_be_visible()
            expect(page.get_by_text("Still needed before review: supplier.")).to_be_visible()
            page.get_by_role("button", name="Apply selected").click()
            expect(page.get_by_label("Nominal diameter (mm)", exact=True)).to_have_value("32")
            expect(page.get_by_label("Material grade", exact=True)).to_have_value("G-9")
            expect(page.get_by_text("Copied from GK-REF-1 · revision 1").first).to_be_visible()   # D-201: counted from submission
            page.get_by_label("Supplier reference", exact=True).fill("PRIVATE-SUPPLIER-77")
            self.verify_all(page)
            expect(page.get_by_role("heading", name="GK-NEW-32", level=1)).to_be_visible()  # back in the assistant workspace
            page.get_by_role("button", name="Submit for review").click()
            expect(page.get_by_text("Submitted.")).to_be_visible()
            self.sign_in(page, "reviewer")
            page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Review queue").click()
            page.get_by_role("link", name="Review", exact=True).click()
            page.get_by_label("If you return it: what should the author correct?").select_option(
                "Check the supplier reference and pack quantity.")
            page.get_by_label("Review note (required when returning; visible to reviewers only)").fill("Pack size looks wrong.")
            page.get_by_role("button", name="Return for correction").click()
            self.sign_in(page, "operator")
            self.lookup(page, "GK-NEW-32")
            expect(page.locator(".notice").filter(has_text="Check the supplier reference and pack quantity.")).to_be_visible()
            page.get_by_label("Pack quantity", exact=True).fill("50")
            self.verify_all(page)
            page.get_by_role("button", name="Submit for review").click()
            self.sign_in(page, "reviewer")
            self.lookup(page, "GK-NEW-32")
            page.get_by_role("button", name="Approve revision").click()
            self.sign_in(page, "steward")
            self.lookup(page, "GK-NEW-32")
            page.get_by_label("Export audience").select_option("internal")
            page.get_by_role("button", name="Generate export").click()
            with page.expect_download() as pending:
                page.get_by_role("link", name="Download workbook").first.click()
            internal = Path(temp) / "internal.xlsx"
            pending.value.save_as(internal)
            with ZipFile(internal) as package:
                self.assertTrue(any(b"PRIVATE-SUPPLIER-77" in package.read(p) for p in package.namelist()))
            self.sign_in(page, "publisher")
            self.lookup(page, "GK-NEW-32")
            self.assertNotIn("PRIVATE-SUPPLIER-77", page.content())
            expect(page.get_by_text("Gasket G-9 32 mm", exact=True)).to_be_visible()
            page.get_by_role("button", name="Generate export").click()
            with page.expect_download() as pending:
                page.get_by_role("link", name="Download workbook").first.click()
            customer = Path(temp) / "customer.xlsx"
            pending.value.save_as(customer)
            with ZipFile(customer) as package:
                for part in package.namelist():
                    self.assertNotIn(b"PRIVATE-SUPPLIER-77", package.read(part), part)
            page.get_by_label("I opened the workbook and its values are right.").first.check()
            page.get_by_role("button", name="Mark as checked").first.click()
            self.lookup(page, "GK-NEW-32")
            expect(page.get_by_text("Checked", exact=True).first).to_be_visible()
            self.assertEqual(failures, [])
            browser.close()
