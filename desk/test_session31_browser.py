"""Session 31 (Step 3): the full variant workflow in Chromium, measured.

From the first assistant message to "Submitted", for the demonstration seal and for a fictional 35-field valve family
(public, internal and restricted values; numbers, choices, text, drawing, supplier and cost). Counts every click and
every typed entry and the elapsed seconds, and writes them to DATADESK_S31_TIMINGS when that is set. The same journey
runs on the Session 30 code (single verification box) for the before figures."""
import json
import os
import re
import time

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings

from . import datasets, families, services
from .models import AIProviderBudget, Item, Membership, Workspace

PASSWORD = "fictional-pass-31"
VALVE_FIELDS = (
    # 16 customer-visible
    ("valve_type", "Valve type", "choice", True, "public", ["Ball", "Gate", "Globe"]),
    ("size_mm", "Nominal size (mm)", "decimal", True, "public", []),
    ("pressure_class", "Pressure class", "choice", True, "public", ["PN16", "PN25", "PN40"]),
    ("body_material", "Body material", "choice", True, "public", ["Brass", "Carbon steel", "Stainless 316"]),
    ("seat_material", "Seat material", "choice", True, "public", ["PTFE", "EPDM", "Metal"]),
    ("end_connection", "End connection", "choice", True, "public", ["Threaded", "Flanged", "Welded"]),
    ("length_mm", "Face-to-face length (mm)", "decimal", True, "public", []),
    ("height_mm", "Height (mm)", "decimal", False, "public", []),
    ("bore_mm", "Bore (mm)", "decimal", True, "public", []),
    ("temp_min", "Minimum temperature (°C)", "integer", False, "public", []),
    ("temp_max", "Maximum temperature (°C)", "integer", False, "public", []),
    ("actuation", "Actuation", "choice", False, "public", ["Lever", "Gear", "Electric"]),
    ("colour", "Colour", "choice", False, "public", ["Red", "Blue", "Grey"]),
    ("standard", "Standard", "choice", False, "public", ["EN 13709", "ISO 17292"]),
    ("weight_g", "Weight (g)", "integer", False, "public", []),
    ("alt_names", "Other names", "text", False, "public", []),
    # 15 staff only
    ("drawing", "Drawing number", "text", True, "internal", []),
    ("drawing_rev", "Drawing revision", "text", True, "internal", []),
    ("supplier", "Supplier", "text", True, "internal", []),
    ("supplier_code", "Supplier product code", "text", True, "internal", []),
    ("origin", "Country of origin", "text", False, "internal", []),
    ("hs_code", "Tariff code", "text", False, "internal", []),
    ("lead_days", "Lead time (days)", "integer", False, "internal", []),
    ("moq", "Minimum order quantity", "integer", False, "internal", []),
    ("bin", "Bin location", "text", False, "internal", []),
    ("packaging", "Packaging", "choice", False, "internal", ["Box", "Crate", "Pallet"]),
    ("inspection", "Inspection level", "choice", False, "internal", ["Standard", "Tightened"]),
    ("certificate", "Test certificate", "choice", False, "internal", ["None", "2.1", "3.1"]),
    ("notes", "Internal notes", "text", False, "internal", []),
    ("coating", "Coating specification", "text", False, "internal", []),
    ("tooling", "Tooling reference", "text", False, "internal", []),
    # 4 restricted
    ("cost", "Supplier cost (NZD)", "decimal", False, "restricted", []),
    ("landed_cost", "Landed cost (NZD)", "decimal", False, "restricted", []),
    ("margin_band", "Margin band", "choice", False, "restricted", ["A", "B", "C"]),
    ("price_break", "Supplier price break", "text", False, "restricted", []),
)
VALVE = {"valve_type": "Ball", "size_mm": "50", "pressure_class": "PN40", "body_material": "Stainless 316",
         "seat_material": "PTFE", "end_connection": "Flanged", "length_mm": "180", "height_mm": "120", "bore_mm": "49",
         "temp_min": "5", "temp_max": "180", "actuation": "Lever", "colour": "Grey", "standard": "EN 13709",
         "weight_g": "6400", "alt_names": "Full bore ball valve", "drawing": "DRW-V-5000", "drawing_rev": "C",
         "supplier": "Fictional Valve Works", "supplier_code": "FVW-50-40", "origin": "Fictionland", "hs_code": "8481.80",
         "lead_days": "21", "moq": "2", "bin": "A-12-3", "packaging": "Crate", "inspection": "Standard",
         "certificate": "3.1", "notes": "Fictional internal note", "coating": "None", "tooling": "T-77",
         "cost": "412.50", "landed_cost": "455.00", "margin_band": "B", "price_break": "10+ at 398.00"}


class Counter:
    def __init__(self, page):
        self.page, self.clicks, self.typed, self.started, self.steps = page, 0, 0, time.monotonic(), []

    def click(self, locator):
        try:
            locator.click(timeout=8000)
        except Exception:
            dump = os.environ.get("DATADESK_S31_DUMP")
            if dump:
                with open(dump, "a") as handle:
                    handle.write("\n=====\n" + self.page.locator("main").inner_text())
            raise
        self.clicks += 1
        self.steps.append("click: " + (locator.inner_text(timeout=1000) if False else str(locator)[-80:]))

    def fill(self, locator, text):
        locator.fill(text)
        self.typed += 1
        self.steps.append(f"type: {text}")

    def say(self, text):
        from playwright.sync_api import expect
        box = self.page.get_by_role("textbox", name="Message")
        box.fill(text)
        box.press("Enter")
        self.typed += 1
        self.steps.append(f"message: {text}")
        expect(self.page.get_by_text(text, exact=True).last).to_be_visible()

    def result(self, outcome):
        return {"clicks": self.clicks, "typed": self.typed, "actions": self.clicks + self.typed,
                "seconds": round(time.monotonic() - self.started, 1), "outcome": outcome, "steps": self.steps}


@override_settings(DATADESK_AI={"provider": "simulated"}, DATADESK_AI_SYNTHETIC=True, DATADESK_AI_DISCLOSURE={})
class VariantJourneyTimings(StaticLiveServerTestCase):
    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        User = get_user_model()
        self.ws = Workspace.objects.create(name="Fictional Seals and Valves S31")
        self.owner = User.objects.create_user("owner_ana", password=PASSWORD)
        self.employee = User.objects.create_user("employee_ben", password=PASSWORD)
        self.reviewer = User.objects.create_user("reviewer_rita", password=PASSWORD)
        Membership.objects.create(workspace=self.ws, user=self.owner, role="owner")
        Membership.objects.create(workspace=self.ws, user=self.reviewer, role="reviewer")
        Membership.objects.create(workspace=self.ws, user=self.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit", "export", "import",
                                                "propose_knowledge"])
        datasets.build_curated(self.ws, self.employee, self.owner)
        families.install(self.ws.pk, [{"key": "s31valve", "label": "Valve",
                                       "description": "{label} {size_mm} mm {pressure_class} {body_material} {length_mm}",
                                       "fields": [{"key": k, "label": l, "type": t, "required": r, "access": a,
                                                   "choices": c, **({"depends_on": ["size_mm"]} if k == "bore_mm" else {})}
                                                  for k, l, t, r, a, c in VALVE_FIELDS]}])
        reference = services.create(self.owner, self.ws.pk, "VLV-1000", "s31valve")
        rev = services.save(self.owner, self.ws.pk, reference.pk, reference.number, VALVE, True)
        try:
            services.submit(self.owner, self.ws.pk, reference.pk, rev.number, _existing_catalogue=True)
        except TypeError:                     # the Session 30 code, for the before figures
            services.submit(self.owner, self.ws.pk, reference.pk, rev.number)
        services.review(self.reviewer, self.ws.pk, reference.pk, rev.number, True)
        self.results = {}

    def tearDown(self):
        path = os.environ.get("DATADESK_S31_TIMINGS")
        if path and self.results:
            existing = json.loads(open(path).read()) if os.path.exists(path) else {}
            existing.update(self.results)
            with open(path, "w") as handle:
                json.dump(existing, handle, indent=1)

    def sign_in(self, page, name):
        if page.get_by_role("button", name="Sign out").count():
            page.get_by_role("button", name="Sign out").click()
        page.goto(self.live_server_url + "/")
        page.get_by_label("Username").fill(name)
        page.get_by_label("Password").fill(PASSWORD)
        page.get_by_role("button", name="Sign in", exact=True).click()

    def shot(self, page, name):
        folder = os.environ.get("DATADESK_SCREENSHOTS")
        if folder:
            page.screenshot(path=f"{folder}/{name}.png", full_page=True)

    def open_assistant(self, page):
        page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Assistant").click()

    def chip_or_say(self, run, page, chip, text):
        button = page.get_by_role("button", name=re.compile(chip))
        if button.count():
            run.click(button.first)
        else:
            run.say(text)

    def verify_and_submit(self, run, page):
        """Session 30 code: one box and Save. Session 31: the confirmed "Verify all shown values" list."""
        from playwright.sync_api import expect
        panel = page.get_by_role("complementary", name="Product in progress")
        legacy = panel.get_by_label("I verified the technical facts")
        if legacy.count():
            run.click(legacy)
            run.click(panel.get_by_role("button", name="Save draft"))
        else:
            run.click(panel.get_by_text("Verify all shown values"))
            self.shot(page, f"s31-verify-all-{len(self.results)}")
            run.click(panel.get_by_role("button", name=re.compile(r"Confirm and verify these \d+ values")))
        panel = page.get_by_role("complementary", name="Product in progress")
        submit = panel.get_by_role("button", name="Submit for review")
        self.shot(page, f"s31-after-verify-{len(self.results)}")
        if not submit.count() or submit.is_disabled():
            return "blocked before submission: " + " ".join(panel.locator(".checks li").all_inner_texts())[:300]
        confirm = panel.locator("input[name=shared_description]")
        if confirm.count():                   # Session 32 (D-203): same customer description, confirmed
            self.shared = panel.locator("#shared-description").inner_text()
            run.click(confirm)
        run.click(submit)
        expect(page.get_by_text("Submitted", exact=False).first).to_be_visible()
        return "submitted"

    def seal(self, page, change):
        self.sign_in(page, "employee_ben")
        self.open_assistant(page)
        run = Counter(page)
        run.say("Do we have any U-cup rod seals for a 20 mm rod?")
        run.say(change)
        self.chip_or_say(run, page, r"^Keep .*other sizes", "Keep the rest the same as the reference")
        self.chip_or_say(run, page, r"^Use the next free code", "Code QA-RS-2001")
        run.click(page.get_by_role("button", name="Apply selected"))
        run.say("Drawing reference DRW-22295, revision A")
        page.wait_for_load_state("networkidle")
        panel = page.get_by_role("complementary", name="Product in progress")
        if not panel.locator(".value", has_text="DRW-22295").count():
            run.say("The drawing reference is DRW-22295")            # Session 30 code: the pair was half read
            page.wait_for_load_state("networkidle")
        run.click(page.get_by_role("button", name="Apply selected"))
        return run, self.verify_and_submit(run, page)

    def journey(self, name, change):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            run, outcome = self.seal(page, change)
            self.results[name] = run.result(outcome)
            browser.close()
        return self.results[name]

    def test_seal_owners_path(self):
        """The owner's exact path. The new seal carries QA-RS-2000's customer description, because width and outer
        diameter are staff-only for the built-in seal family. D-196 (Session 31) stopped it before submission; since
        D-203 (Session 32) the employee sees the shared description, confirms it beside Submit, and it is submitted."""
        self.shared = ""
        result = self.journey("seal: owner's path (1 mm wider)", "Make a new one based on the first one, but 1 mm wider")
        self.assertEqual(result["outcome"], "submitted")
        self.assertIn("same description as QA-RS-2000", self.shared)
        self.assertIn("differs in width", self.shared)

    def test_seal_with_a_customer_visible_difference(self):
        result = self.journey("seal: 1 mm wider and grade PU93",
                              "Make a new one based on the first one, but 1 mm wider and grade PU93")
        self.assertEqual(result["outcome"], "submitted")

    def test_35_field_valve_journey(self):
        from playwright.sync_api import expect, sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            self.sign_in(page, "employee_ben")
            self.open_assistant(page)
            run = Counter(page)
            run.say("Make a new valve based on VLV-1000, but 20 mm longer")
            self.chip_or_say(run, page, r"^Use the next free code", "Code VLV-1001")
            run.click(page.get_by_role("button", name="Apply selected"))
            panel = page.get_by_role("complementary", name="Product in progress")
            expect(panel.get_by_label("Face-to-face length (mm)", exact=True)).to_have_value("200")
            # Staff-only values are never copied from a reference; the employee enters the four required ones.
            for label, value in (("Drawing number", "DRW-V-5001"), ("Drawing revision", "A"),
                                 ("Supplier", "Fictional Valve Works"), ("Supplier product code", "FVW-50-40-L")):
                run.fill(panel.get_by_label(label, exact=True), value)
            run.click(panel.get_by_role("button", name="Save draft"))
            # Usability: required values are grouped first, unused optional values are folded away.
            panel = page.get_by_role("complementary", name="Product in progress")
            legends = panel.locator("legend").all_inner_texts()
            folded = panel.locator("details.optional").count()
            outcome = self.verify_and_submit(run, page)
            self.results["valve: 35 fields, 20 mm longer"] = {**run.result(outcome), "groups": legends,
                                                              "folded_groups": folded}
            browser.close()
        self.assertEqual(self.results["valve: 35 fields, 20 mm longer"]["outcome"], "submitted")
