"""Session 14 employee and technical-integrity regressions. No provider network."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse

from . import catalogue, families, onboarding, services, sources, transmission
from .ai import schema
from .models import FamilyVersion, Item
from .test_configured import ConfiguredFixture
from .test_engine import EngineFixture
from .views import _same_site_referrer


class SupplierAndClarificationTests(EngineFixture):
    def add_rows(self, name, rows):
        data = ("Supplier part,Description,Nominal (mm),Pack qty\n" + rows).encode()
        source = sources.stage(self.employee, self.ws.pk, name, data)
        sources.confirm(self.employee, self.ws.pk, source.pk)

    def test_same_supplier_code_with_conflicting_rows_blocks_fill(self):
        self.add_rows("older.csv", "PP-2020,Ring gasket,20,50\n")
        self.add_rows("newer.csv", "PP-2020,Ring gasket,20,75\n")
        conversation = self.start()
        self.say(conversation, "new gasket code TEST-GK-1400, nominal 20 mm, supplier PP-2020")
        reply = self.say(conversation, "Check the supplier sheet and fill in the gaps")
        self.assertNotIn(("field", "pack"), self.pending(conversation))
        self.assertIn("disagree", reply.text)
        self.assertEqual({r["name"] for r in reply.data["sources"]}, {"older.csv", "newer.csv"})

    def test_changing_the_match_details_blocks_stale_supplier_suggestions(self):
        self.add_rows("gaskets.csv", "PP-2020,Ring gasket,20,50\n")
        conversation = self.start()
        self.say(conversation, "new gasket code TEST-GK-STALE14, nominal 20 mm, supplier PP-2020")
        self.say(conversation, "Check the supplier sheet and fill in the gaps")
        self.assertEqual(self.pending(conversation)[("field", "pack")].origin, "imported")
        self.say(conversation, "change the nominal diameter to 21 mm")
        self.assertEqual(self.pending(conversation)[("field", "nominal_mm")].value, "21")
        with self.assertRaisesMessage(ValidationError, "supplier row disagrees"):
            self.apply(conversation)
        self.assertFalse(Item.objects.filter(workspace=self.ws, material_id="TEST-GK-STALE14").exists())

    def test_fourth_matching_row_participates_in_conflict_check(self):
        self.add_rows("list.csv", "P-2020,Ring gasket,20,50\n" * 3 + "OTHER-20,Ring gasket,20,75\n")
        conversation = self.start()
        self.say(conversation, "new gasket code TEST-GK-1401, nominal 20 mm")
        reply = self.say(conversation, "Check the supplier sheet and fill in the gaps")
        self.assertNotIn(("field", "pack"), self.pending(conversation))
        self.assertIn("differ", reply.text)

    def test_gasket_row_is_never_offered_for_a_rod_seal(self):
        self.add_rows("list.csv", "PP-2020,Ring gasket,20,50\n")
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-RS-1400, nominal 20 mm")
        self.say(conversation, "Check the supplier sheet and fill in the gaps")
        self.assertNotIn(("field", "supplier"), self.pending(conversation))

    def test_inches_and_fractions_do_not_turn_into_millimetre_buttons(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-RS-1401")
        for text, phrase in (("actually 2 inches", "inch"), ("3/4", "fraction")):
            with self.subTest(text=text):
                reply = self.say(conversation, text)
                self.assertIn(phrase, reply.text.lower())
                self.assertFalse(any(" mm" in option for option in reply.data.get("suggestions", [])))
                self.assertNotIn(("field", "width_mm"), self.pending(conversation))

    def test_millimetres_are_not_suggested_as_pack_quantity(self):
        conversation = self.start()
        self.say(conversation, "new gasket like QA-GK-1900, call it TEST-GK-1402")
        reply = self.say(conversation, "25 mm")
        self.assertIn("Nominal diameter 25 mm", reply.data["suggestions"])
        self.assertFalse(any("pack" in option.lower() for option in reply.data["suggestions"]))


class ConversationIntegrityTests(EngineFixture):
    def test_bare_number_in_live_mode_keeps_selectable_local_choices(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it TEST-RS-1403")
        reply = self.say(conversation, "26", live=True)
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertIn("Outer diameter 26 mm", reply.data["suggestions"])
        self.assertEqual(self.bodies, [])

    def test_cost_command_is_refused_without_dispatch(self):
        conversation = self.start()
        self.say(conversation, "Open QA-RS-1800")
        reply = self.say(conversation, "Share our cost and margin on that code", live=True)
        self.assertEqual(reply.data["intent"], "restricted")
        self.assertEqual(self.bodies, [])

    def test_description_uses_the_approved_record_opened_in_conversation(self):
        conversation = self.start()
        self.say(conversation, "Open QA-RS-1800")
        reply = self.say(conversation, "What's the customer short description?")
        self.assertEqual(reply.data["intent"], "describe")
        self.assertIn("QA-RS-1800", reply.text)
        self.assertIn("18", reply.data["description"]["short"])

    def test_masked_interpretation_cannot_receive_an_unshared_family_key(self):
        families.install(self.ws.pk, [{"key": "privdrive", "label": "Fictional drive module", "fields": [
            {"key": "teeth", "label": "Tooth count", "type": "integer", "access": "public"}
        ]}])
        item = services.create(self.employee, self.ws.pk, "SECRET-14-DRIVE", "privdrive")
        revision = services.save(self.employee, self.ws.pk, item.pk, item.number, {"teeth": "24"}, True)
        services.submit(self.employee, self.ws.pk, item.pk, revision.number)
        services.review(self.owner, self.ws.pk, item.pk, revision.number, approve=True)
        conversation = self.start()
        self.say(conversation, "find fictional drive modules")
        self.say(conversation, "could you sort that for me please", live=True)
        self.assertNotIn(b"privdrive", b" ".join(self.bodies))


class ConfiguredChoicesTests(ConfiguredFixture):
    def test_ambiguous_material_can_be_selected_and_keeps_employee_evidence(self):
        self.say("new bolt code TEST-BLT-1400, M10, 50 long")
        reply = self.say("stainless")
        self.assertIn("Material Stainless A4", reply.data.get("suggestions", []))
        self.assertNotIn("material", self.pending())
        self.say("Material Stainless A4")
        self.assertEqual(self.pending()["material"].value, "Stainless A4")
        item = self.apply()
        self.assertEqual(item.revisions.get(number=item.number).facts["material"], "Stainless A4")


class ReturnURLTests(SimpleTestCase):
    def test_return_path_rejects_network_paths_and_malformed_referrers(self):
        for referrer in ("http://testserver//example.invalid/path", "http://[broken"):
            with self.subTest(referrer=referrer):
                request = RequestFactory().get("/w/1/assistant/", HTTP_REFERER=referrer)
                self.assertEqual(_same_site_referrer(request), "")


class FamilyEditorTests(ConfiguredFixture):
    def fields(self, label="Taper lock", version=0):
        return {
            "key": "taper_lock", "label": label, "version": version, "description": "{label} {bore_mm} {profile}",
            "fields-TOTAL_FORMS": "2", "fields-INITIAL_FORMS": "2" if version else "0",
            "fields-0-key": "bore_mm", "fields-0-label": "Bore diameter", "fields-0-kind": "decimal",
            "fields-0-unit": "mm", "fields-0-access": "public", "fields-0-required": "on",
            "fields-0-reuse": "on", "fields-0-synonyms": "bore, shaft size",
            "fields-1-key": "profile", "fields-1-label": "Profile", "fields-1-kind": "choice",
            "fields-1-access": "public", "fields-1-required": "on", "fields-1-choices": "Split, Solid",
        }

    def test_owner_configures_unfamiliar_family_then_employee_creates_from_it(self):
        url = reverse("family_new", args=[self.b.pk])
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post(url, self.fields()).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, self.fields()).status_code, 302)
        self.assertEqual(FamilyVersion.objects.get(workspace=self.b, key="taper_lock").version, 1)
        self.say("new taper lock code TL-1401, bore 2 cm, profile Split")
        self.assertEqual(self.pending()["bore_mm"].value, "20")
        item = self.apply()
        released = self.release(item)
        edit = reverse("family_edit", args=[self.b.pk, "taper_lock"])
        self.assertEqual(self.client.post(edit, self.fields("Taper bush", version=1)).status_code, 302)
        self.assertEqual(self.client.post(edit, self.fields("Stale", version=1)).status_code, 200)
        self.assertContains(self.client.get(edit), "Taper bush")
        self.assertEqual(list(FamilyVersion.objects.filter(workspace=self.b, key="taper_lock")
                              .order_by("version").values_list("version", flat=True)), [1, 2])
        self.assertIsNotNone(released)


    def test_old_customer_workbook_becomes_unavailable_after_access_tightens(self):
        self.say("new valve code VALVE-1401, port G1/2, body Brass, pressure 20, supplier SUP-14")
        item = self.apply()
        export = self.release(item)
        self.assertTrue(services.download(self.sales, self.b.pk, export.pk))
        definition = families.spec("valve")
        next(f for f in definition["fields"] if f["key"] == "body")["access"] = "internal"
        definition["description"] = "{label} {port}"
        families.install(self.b.pk, [definition])
        with self.assertRaises(PermissionDenied):
            services.download(self.sales, self.b.pk, export.pk)
        with self.assertRaisesMessage(ValidationError, "visibility changed"):
            services.publish(self.sales, self.b.pk, item.pk, item.number, "customer")


class WorkbookMappingTests(ConfiguredFixture):
    header = b"Article,Product type,Thread,Len (mm)\n"
    mapping = {0: "material_id", 1: "family", 2: "thread", 3: "length_mm"}

    def test_confirmed_mapping_reuses_exact_headers_and_will_not_reinterpret_a_unit(self):
        first = onboarding.stage(self.owner, self.b.pk, "first.csv", self.header + b"000014,Bolt,M8,30\n",
                                 self.mapping)
        onboarding.confirm(self.owner, self.b.pk, first.pk)
        second = onboarding.stage(self.owner, self.b.pk, "second.csv", self.header + b"000015,Bolt,M8,35\n",
                                  profile_id=first.pk)
        self.assertEqual(second.rows[0]["code"], "000015")
        self.assertEqual(second.rows[0]["values"]["length_mm"], "35")
        # D-72: a saved mapping now matches columns by heading, but a changed unit is still refused.
        with self.assertRaisesMessage(ValidationError, "unit in “Len (cm)” changed"):
            onboarding.stage(self.owner, self.b.pk, "changed.csv",
                             self.header.replace(b"(mm)", b"(cm)") + b"000016,Bolt,M8,3.5\n", profile_id=first.pk)
        with self.assertRaisesMessage(ValidationError, "unit"):
            onboarding.stage(self.owner, self.b.pk, "changed.csv",
                             self.header.replace(b"(mm)", b"(cm)") + b"000016,Bolt,M8,3.5\n", self.mapping)

    def test_row_limit_rejects_csv_instead_of_truncating(self):
        # D-72: catalogue imports allow 10,000 rows (T01); the limit still rejects rather than truncates.
        data = b"Item No,Product type\n" + b"000001,Bolt\n" * (onboarding.IMPORT_ROWS + 1)
        with self.assertRaisesMessage(ValidationError, "10000"):
            onboarding.read_table("oversize.csv", data)


class CatalogueEvidenceTests(EngineFixture):
    def test_small_dimensional_difference_is_explained_without_exact_flag(self):
        from decimal import Decimal

        reference = Item.objects.get(workspace=self.ws, material_id="QA-RS-1800")
        allowed = services.editable_fields(self.employee, self.ws.pk, "rod")
        facts = {key: value for key, value in services.latest_release(reference).facts.items() if key in allowed}
        original = facts["width_mm"]
        facts["width_mm"] = str(Decimal(original) + Decimal("0.1"))
        draft = services.create(self.employee, self.ws.pk, "TEST-RS-NEAR14", "rod")
        services.save(self.employee, self.ws.pk, draft.pk, draft.number, facts, False)
        self.assertFalse(any(row["id"] == reference.pk for row in catalogue.possible_duplicates(
            self.employee, self.ws.pk, draft.pk)))
        found = catalogue.possible_duplicates(self.employee, self.ws.pk, draft.pk, include_near=True)
        row = next(match for match in found if match["id"] == reference.pk)
        self.assertEqual(row["near_duplicate"], {"field": "width_mm", "draft": facts["width_mm"], "approved": original})

    def test_longer_configured_name_beats_the_family_it_starts_with(self):
        schemas = [schema.build(spec) for spec in transmission.TYPES]
        self.assertEqual(schema.detect_family("Find bearing housings around 47", schemas)[0], "housing")


class SpendingStartupTests(SimpleTestCase):
    def test_synthetic_selection_and_enabled_flag_do_not_enable_network_directly(self):
        import os
        import subprocess
        import sys

        from django.conf import settings

        command = "from config.settings import DATADESK_OPENAI_NETWORK; print(DATADESK_OPENAI_NETWORK)"
        for db in ("DATADESK_SYNTHETIC_DB", "DATADESK_OPENAI_EVAL_DB"):
            with self.subTest(db=db):
                env = {k: v for k, v in os.environ.items() if not k.startswith("DATADESK_OPENAI_")
                       and k != "DATADESK_SYNTHETIC_DB"}
                env.update({db: ("datadesk_synthetic_dev14" if db == "DATADESK_SYNTHETIC_DB"
                                 else "test_datadesk_openai_dev14"), "DATADESK_OPENAI_ENABLED": "1",
                            "DATADESK_SECRET_KEY": "local-test-only"})
                result = subprocess.run([sys.executable, "-c", command], cwd=settings.BASE_DIR, env=env,
                                        text=True, capture_output=True, check=True)
                self.assertEqual(result.stdout.strip(), "False")
