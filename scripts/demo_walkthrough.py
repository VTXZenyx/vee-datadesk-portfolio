"""Drive the business demonstration in Chromium, check each expected outcome and capture screenshots.

  .venv/bin/python scripts/demo_walkthrough.py seals      [--url http://127.0.0.1:8077] [--shots docs/screenshots/session17]
  .venv/bin/python scripts/demo_walkthrough.py fasteners  [--url http://127.0.0.1:8078]

Run against a freshly reset demonstration database (scripts/demo.py reset --yes) and a running demonstration
server (scripts/demo.py start). It changes the demonstration database exactly as a presenter would.
Passwords are read from .local/<database>-accounts.json and never printed.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
DB = {"seals": "datadesk_synthetic_show", "fasteners": "datadesk_synthetic_show_fasteners"}


class Walk:
    def __init__(self, page, url, shots, passwords):
        self.page, self.url, self.shots, self.passwords = page, url.rstrip("/"), shots, passwords
        self.log, self.started = [], time.monotonic()

    def step(self, text):
        self.log.append(f"{time.monotonic() - self.started:6.1f}s  {text}")
        print(self.log[-1], flush=True)

    def shot(self, name, full=False):
        if self.shots:
            self.page.screenshot(path=str(self.shots / f"{name}.png"), full_page=full)

    def sign_in(self, user):
        page = self.page
        if page.get_by_role("button", name="Sign out").count():
            page.get_by_role("button", name="Sign out").click()
        page.goto(self.url + "/accounts/login/")
        page.get_by_label("Username").fill(user)
        page.get_by_label("Password").fill(self.passwords[user])
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.get_by_role("navigation", name="Workspace")).to_be_visible()
        self.step(f"signed in as {user}")

    def nav(self, name):
        self.page.get_by_role("navigation", name="Workspace").get_by_role("link", name=name).first.click()

    def say(self, text, wait_for=None):
        page = self.page
        box = page.get_by_role("textbox", name="Message")
        box.fill(text)
        box.press("Enter")
        expect(page.get_by_text(text, exact=True).last).to_be_visible(timeout=30000)
        page.wait_for_timeout(2600)            # progressive reveal finishes before the screenshot
        if wait_for:
            expect(page.locator(".msg.assistant, .message.assistant, article").filter(has_text=wait_for).last
                   ).to_be_visible(timeout=30000)
        self.step(f"employee: {text}")

    def base(self):
        href = self.page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Catalogue") \
            .first.get_attribute("href")
        return self.url + href.rsplit("catalogue/", 1)[0]

    def open_product(self, code):
        href = self.page.get_by_role("navigation", name="Workspace").get_by_role("link", name="Catalogue") \
            .first.get_attribute("href")
        self.page.goto(self.url + href + "?q=" + code)
        self.page.get_by_role("link", name=code, exact=True).first.click()

    def panel(self):
        return self.page.get_by_role("complementary", name="Product in progress")


def seals(w):
    page = w.page
    w.sign_in("demo_owner")
    expect(page.get_by_role("heading", name="Overview")).to_be_visible()
    w.shot("01-overview")
    w.nav("Catalogue")
    expect(page.locator(".resultbar")).to_contain_text("match")
    w.shot("02-catalogue")
    w.step("1-2: owner opens the business; approved catalogue visible")

    w.nav("Excel import & export")
    page.get_by_role("link", name="Import product workbook").click()
    page.get_by_label("Fictional workbook").set_input_files(str(ROOT / "fixtures/demo/seal-catalogue-update.xlsx"))
    page.get_by_role("button", name="Preview import").click()
    expect(page.get_by_text("RS-209003")).to_be_visible()
    w.shot("03-import-preview", full=True)
    page.get_by_label("I checked the field mapping and source rows.").check()
    page.get_by_role("button", name="Confirm import").click()
    w.step("3: workbook previewed with diagnostics and imported as unverified historical records")

    w.nav("Business knowledge")
    page.get_by_role("button", name="Find conventions in approved records").click()
    expect(page.get_by_text("Analysis finished")).to_be_visible()
    expect(page.locator("article.receipt").filter(has_text="U-cup rod seal").first).to_be_visible()
    w.shot("04-conventions-proposed", full=True)
    w.step("4: DataDesk proposes conventions with evidence (code patterns, classification wording)")

    w.sign_in("demo_reviewer")
    w.nav("Business knowledge")
    for pattern in (r"Rod seal codes follow", r"Classification is written “U-cup rod seal”"):
        card = page.locator("article.receipt").filter(has_text=re.compile(pattern)).first
        card.get_by_role("button", name="Approve", exact=True).click()
        expect(page.get_by_text(re.compile(r"Business knowledge is now version \d"))).to_be_visible()
    w.shot("05-conventions-approved", full=True)
    w.step("5: an independent reviewer approves the code pattern and the classification wording")

    w.sign_in("demo_employee")
    w.nav("Create product")
    expect(page.get_by_text(re.compile(r"codes follow RS-999999"))).to_be_visible()
    w.shot("06-create-form-convention")
    w.step("6a: the approved code pattern appears where a new product code is typed")
    w.nav("Assistant")
    w.say("Do we have any rod seals around 20 mm?")
    w.say("only the U-cup ones")
    w.shot("07-assistant-search")
    w.say("compare the first two")
    expect(page.get_by_role("columnheader").nth(1)).to_be_visible()
    w.say("what's the difference in plain words?")
    w.shot("08-assistant-compare")
    w.step("6-8: natural search, narrowing, comparison and plain-English explanation")
    w.say("I need a new 22 mm seal like the first one")
    w.say("check the supplier list for that size")
    expect(page.get_by_text(re.compile("RX-2230")).last).to_be_visible()
    w.say("use that supplier row and call it RS-209100")
    expect(w.panel().get_by_text("RS-209100").first).to_be_visible()
    w.shot("09-assistant-suggestions")
    w.step("9: supplier information gathered; suggestions bound to the reference, the message and the supplier row")
    w.panel().get_by_role("button", name="Apply selected").click()
    expect(w.panel().get_by_label("Outer diameter (mm)", exact=True)).to_have_value("30")
    w.say("the drawing is DRW-22030 rev A")
    w.say("actually make the width 5.5 mm")
    w.say("what's still missing?")
    w.shot("10-assistant-missing")
    w.step("10-11: a specification corrected in conversation; remaining information identified")
    w.panel().get_by_role("button", name="Apply selected").click()
    expect(w.panel().get_by_label("Width (mm)", exact=True)).to_have_value("5.5")
    w.panel().get_by_label(re.compile("I verified the technical facts")).check()
    w.panel().get_by_role("button", name="Save draft").click()
    w.panel().get_by_role("button", name="Submit for review").click()
    expect(page.get_by_text(re.compile("approve your own work|submitted", re.I)).first).to_be_visible()
    w.shot("11-submitted")
    w.step("12: employee applies, verifies and submits")

    w.sign_in("demo_reviewer")
    w.nav("Review queue")
    page.get_by_role("link", name="RS-209100").first.click()
    w.shot("12-review", full=True)
    page.get_by_role("button", name="Approve revision").click()
    expect(page.get_by_text("Revision approved.")).to_be_visible()
    w.step("13: a separate reviewer approves the exact revision")

    w.sign_in("demo_sales")
    w.open_product("RS-209100")
    page.get_by_role("button", name="Generate export").click()
    with page.expect_download() as download:
        page.get_by_role("link", name="Download workbook").click()
    path = download.value.path()
    from openpyxl import load_workbook
    import io
    sheet = load_workbook(io.BytesIO(Path(path).read_bytes())).active
    rows = [[c.value for c in r] for r in sheet.iter_rows()]
    assert rows[0][:2] == ["material_id", "family"] and any("RS-209100" in r for r in rows), rows
    assert not any("DRW-22030" in str(v) for r in rows for v in r), "drawing leaked into customer export"
    w.shot("13-export")
    w.step(f"14: sales exports the customer workbook ({len(rows) - 1} row, columns {', '.join(map(str, rows[0]))})")

    w.sign_in("demo_owner")
    w.open_product("RS-209100")
    w.shot("14-provenance", full=True)
    w.nav("Activity")
    w.shot("15-activity")
    w.step("15: audit history and per-field provenance")

    # Supplier-document versions (15-minute demo).
    page.goto(w.base() + "supplier-documents/")
    page.get_by_label(re.compile("CSV, XLSX or text PDF")).set_input_files(
        str(ROOT / "fixtures/demo/supplier-rodseals-issue-2.csv"))
    page.get_by_role("button", name="Preview").click()
    page.get_by_role("button", name="Confirm the column mapping and rows").click()
    expect(page.get_by_label("This document replaces")).to_be_visible()
    # The older issue is preselected as the suggested predecessor (same name stem, shared supplier parts).
    page.get_by_role("button", name="Record as the current version").click()
    expect(page.get_by_text("Recorded as the current version")).to_be_visible()
    w.shot("16-supplier-versions", full=True)
    w.step("supplier list issue 2 recorded as the current version with a change table")

    page.set_viewport_size({"width": 390, "height": 844})
    w.sign_in("demo_employee")
    w.nav("Assistant")
    w.say("Do we have gaskets between 40 and 50 mm?")
    w.shot("17-mobile-assistant")
    page.set_viewport_size({"width": 1440, "height": 900})
    w.step("phone-width assistant checked")


def fasteners(w):
    page = w.page
    w.sign_in("demo_owner")
    w.nav("Business setup")
    w.shot("21-business-setup", full=True)
    page.get_by_label(re.compile("CSV or XLSX workbook")).set_input_files(str(ROOT / "fixtures/demo/fastener-erp-export.xlsx"))
    page.get_by_role("button", name="Preview import").click()
    expect(page.get_by_text("This workbook has 3 worksheets")).to_be_visible()
    expect(page.get_by_text("Description format found")).to_be_visible()
    w.shot("22-onboarding-preview", full=True)
    page.get_by_role("button", name=re.compile("Propose as the bolt description format")).click()
    expect(page.get_by_text("Description format proposed")).to_be_visible()
    page.get_by_role("button", name=re.compile(r"Import \d+ product")).click()
    w.step("onboarding: worksheet chosen, mapping suggested, description format proposed, rows imported")
    w.nav("Business knowledge")
    page.get_by_role("button", name="Find conventions in approved records").click()
    w.shot("23-fastener-knowledge", full=True)
    w.sign_in("demo_reviewer")
    w.nav("Business knowledge")
    card = page.locator("article.receipt").filter(has_text="Description format").first
    card.get_by_role("button", name="Approve", exact=True).click()
    relation = page.locator("article.receipt").filter(has_text="Advisory check only").first
    if relation.count():
        relation.get_by_role("button", name="Approve", exact=True).click()
    w.shot("24-fastener-approved", full=True)
    w.step("reviewer approves the description format and an observed relationship")
    w.sign_in("demo_owner")
    page.goto(w.base() + "setup/families/bolt/")
    w.shot("25-family-editor", full=True)
    w.nav("Assistant")
    w.say("Do we have M10 bolts in zinc?")
    w.say("what fields does a bolt need?")
    w.shot("26-fastener-assistant")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("business", choices=DB)
    parser.add_argument("--url", default=None)
    parser.add_argument("--shots", default=str(ROOT / "docs" / "screenshots" / "session17"))
    args = parser.parse_args()
    url = args.url or ("http://127.0.0.1:8077" if args.business == "seals" else "http://127.0.0.1:8078")
    passwords = json.loads((ROOT / ".local" / f"{DB[args.business]}-accounts.json").read_text())
    shots = Path(args.shots) if args.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900}, accept_downloads=True)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        walk = Walk(page, url, shots, passwords)
        try:
            (seals if args.business == "seals" else fasteners)(walk)
        except Exception:
            walk.shot("failure", full=True)
            raise
        finally:
            browser.close()
        if errors:
            sys.exit(f"JavaScript errors: {errors}")
    print(f"Walkthrough complete in {time.monotonic() - walk.started:.0f} s.")


if __name__ == "__main__":
    main()
