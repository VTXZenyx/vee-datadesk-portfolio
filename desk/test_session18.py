"""Session 18 audit regressions: each class names the finding it guards (Session 18 audit). Offline."""
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from . import families, policy, services, transmission
from .ai import orchestrator, proposals
from .models import AIProviderBudget, Item, Membership, Workspace
from .test_engine import LOCAL


class TransmissionFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.ws = Workspace.objects.create(name=transmission.COMPANY)
        cls.owner = User.objects.create_user("t_owner")
        cls.employee = User.objects.create_user("t_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit"])
        transmission.seed(cls.ws.pk, cls.employee, cls.owner, 400)
        policy.set_ai_share(cls.ws.pk, ["dimensions"])

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        with override_settings(**LOCAL):
            self.conv = orchestrator.start(self.employee, self.ws.pk)[0]

    def say(self, text):
        with override_settings(**LOCAL):
            return orchestrator.respond(self.employee, self.ws.pk, self.conv, text)

    def apply(self):
        with override_settings(**LOCAL):
            proposals.decide(self.employee, self.ws.pk, self.conv,
                             list(self.conv.proposals.filter(status="pending").values_list("pk", flat=True)))
        self.conv.refresh_from_db()
        item = self.conv.item
        return item, item.revisions.get(number=item.number)

    def reference(self, code):
        return Item.objects.get(workspace=self.ws, material_id=code)


class DependentDimensionTests(TransmissionFixture):
    """S18-F01 (high, technical integrity): a reference's dependent dimensions were copied after the value
    they depend on changed (a 40-tooth pulley kept the 30-tooth outside diameter; a 25 mm bore bearing kept
    the 20 mm bore bearing's outside diameter and width)."""

    def test_pulley_with_more_teeth_does_not_keep_the_old_outside_diameter(self):
        reply = self.say("start a new pulley like PLY-30-5-20 but 40 teeth, code PLY-40-5-20")
        self.assertNotIn("47.7", reply.text)
        self.assertIn("haven't copied", reply.text)
        self.assertIn("outside diameter", reply.text)
        item, revision = self.apply()
        self.assertEqual(revision.facts.get("teeth"), "40")
        self.assertNotIn("outer_mm", revision.facts)
        self.assertEqual((revision.facts["bore_mm"], revision.facts["pitch_mm"]), ("20", "5"))
        self.assertTrue(any("outside diameter" in i.lower() for i in revision.issues))

    def test_bearing_with_another_bore_keeps_independent_values_only(self):
        reply = self.say("I want a new bearing like BRG-20-R but with a 25 bore, call it BRG-25-NEW")
        self.assertNotIn("47 mm", reply.text)
        item, revision = self.apply()
        self.assertEqual(revision.facts["bore_mm"], "25")
        self.assertNotIn("outer_mm", revision.facts)
        self.assertNotIn("width_mm", revision.facts)
        self.assertEqual((revision.facts["seal_type"], revision.facts["bearing_type"]), ("Rubber sealed", "Deep groove"))

    def test_an_unrelated_change_still_copies_everything_else(self):
        self.say("new bearing like BRG-20-R but metal shielded, code BRG-20-MX")
        _item, revision = self.apply()
        self.assertEqual((revision.facts["outer_mm"], revision.facts["width_mm"]), ("47", "14"))
        self.assertEqual(revision.facts["seal_type"], "Metal shielded")

    def test_manual_edit_of_the_basis_flags_the_copied_value_until_checked(self):
        ref = self.reference("PLY-30-5-20")
        item = services.create(self.employee, self.ws.pk, "PLY-MANUAL-1", "pulley", reference_id=ref.pk)
        head = item.revisions.get(number=1)
        self.assertEqual(head.facts["outer_mm"], "47.7")
        rev = services.save(self.employee, self.ws.pk, item.pk, 1, {"teeth": "40"}, False)
        self.assertTrue(any("outside diameter was copied" in i for i in rev.issues))
        rev = services.save(self.employee, self.ws.pk, item.pk, 2, {"outer_mm": "63.5", "supplier_code": "FIC-P40"}, True)
        self.assertFalse(any("copied" in i for i in rev.issues))

    def test_verifying_unchanged_copied_value_clears_the_flag(self):
        ref = self.reference("PLY-30-5-20")
        item = services.create(self.employee, self.ws.pk, "PLY-MANUAL-2", "pulley", reference_id=ref.pk)
        services.save(self.employee, self.ws.pk, item.pk, 1, {"teeth": "31", "supplier_code": "FIC-P31"}, False)
        rev = services.save(self.employee, self.ws.pk, item.pk, 2, {}, True)
        self.assertFalse(any("copied" in i for i in rev.issues))


class DependencyDefinitionTests(TestCase):
    def test_declared_dependencies_and_conservative_default(self):
        pulley = next(t for t in transmission.TYPES if t["key"] == "pulley")
        clean = families.validate_family(pulley)
        self.assertEqual(next(f for f in clean["fields"] if f["key"] == "outer_mm")["depends_on"], ["teeth", "pitch_mm"])
        with self.assertRaises(ValidationError):
            families.validate_family({**pulley, "fields": [*pulley["fields"][:1],
                                                           {**pulley["fields"][1], "depends_on": ["nonexistent"]}]})
        ws = Workspace.objects.create(name="Fictional Gauge Co")
        families.install(ws.pk, [{"key": "gauge", "label": "Gauge", "fields": [
            {"key": "a_mm", "label": "A (mm)", "type": "decimal", "access": "public", "required": True},
            {"key": "b_mm", "label": "B (mm)", "type": "decimal", "access": "public", "required": True},
            {"key": "finish", "label": "Finish", "type": "choice", "choices": ["Plain"], "access": "public"}]}])
        # Nothing declared: changing one measurement withholds the other, never the choice field.
        self.assertEqual(families.dependents("gauge", {"a_mm"}), {"b_mm"})
        self.assertEqual(families.dependents("gauge", {"finish"}), set())
        self.assertEqual(families.dependents("rod", {"nominal_mm"}), set())


class UnitReadingTests(TestCase):
    """S18-F02 (high, technical integrity): "M12 x 50 in hot dip gal" became a 1,270 mm length, and
    "length 2 in." became 2 mm because the unit was dropped before a full stop."""

    def setUp(self):
        from .ai import schema
        self.schema = schema
        self.bolt = schema.build(next(f for f in families.TEMPLATES["fasteners"] if f["key"] == "bolt"))

    def values(self, text):
        return {k: c["value"] for k, c in self.schema.understand(text, self.bolt).claims.items()}

    def test_in_before_a_word_is_a_preposition(self):
        self.assertEqual(self.values("need a hex bolt M12 x 50 in hot dip gal"),
                         {"thread": "M12", "length_mm": "50", "finish": "Hot-dip galvanised"})
        self.assertEqual(self.values("M12x50 in stainless A4")["length_mm"], "50")

    def test_real_inches_still_convert_and_are_never_dropped(self):
        for text in ("length 2 in", "length 2 in.", "length 2 inches", "length 2 in x 3"):
            self.assertEqual(self.values(text).get("length_mm"), "50.8", text)
        self.assertEqual(self.values("length 50. thanks")["length_mm"], "50")

    def test_built_in_search_reads_inches_exactly_and_never_the_preposition(self):
        from .ai.extract import extract
        self.assertEqual(extract("anything in stock for a 1 inch rod?")["search"]["near"], "25.4")
        self.assertEqual(extract('rod seals for 3/4" rods')["search"]["near"], "19.05")
        self.assertIsNone(extract("2 in stock?")["search"])
        self.assertNotIn("nominal_mm", extract("a 1 inch rod seal")["claims"])     # a hint, never a value


from .test_agent import AgentFixture, answer, call_body  # noqa: E402
from .test_engine import EngineFixture  # noqa: E402


class AgentViewTests(AgentFixture):
    """S18-F03 (high): a fresh search in the same turn as a status step left the old cards and state, so
    "compare the first two" would have used products the reply no longer talked about.
    S18-F04 (medium): replies claiming a change with no DataDesk step, or mentioning hidden words, were shown."""

    def test_newest_search_decides_the_cards_and_the_next_turn(self):
        conversation = self.start()
        self.say(conversation, "gaskets around 50 mm")
        before = [r["material_id"] for r in conversation.messages.filter(author="assistant").last().data["results"]]

        def script(body, outputs):
            if len(outputs) == 1:   # DataDesk resumed first; the model then narrows the search
                return call_body(("search_products", {"family": "gasket", "near_mm": None, "min_mm": None,
                                                      "max_mm": None, "outer_mm": None, "width_mm": None,
                                                      "words": ["cnaf"], "keep_previous": True}))
            return answer("Back on the gaskets, narrowed as you asked.")
        reply = self.talk(conversation, "ok back to it", script)
        shown = [r["material_id"] for r in reply.data["results"]]
        self.assertEqual(reply.data["tools"], ["task_status", "search_products"])
        self.assertNotEqual(shown, before)
        self.assertTrue(all(r["grade"].startswith("CNAF") for r in reply.data["results"]))
        from .ai.engine import load_state
        self.assertEqual([r["material_id"] for r in load_state(conversation).results], shown)

    def test_a_claimed_change_without_a_step_is_not_shown(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 20 mm")
        reply = self.talk(conversation, "hmm", lambda body, outputs: answer(
            "Got it - I've narrowed it down to the PU93 ones for you."))
        self.assertNotIn("narrowed", reply.text)

    def test_talk_about_masked_words_is_not_shown(self):
        conversation = self.start()
        reply = self.talk(conversation, "what's the deal with zorbonite seals", lambda body, outputs: answer(
            "I can't see the masked word you typed, can you rephrase?"))
        self.assertNotIn("masked", reply.text.lower())


class ConversationRepairTests(EngineFixture):
    """S18-F05/F06 (medium): small talk got "Which product do you mean?"; "only the ones in PU93" dropped the size;
    "back to it - just the X ones" resumed without narrowing."""

    def results(self, message):
        return message.data.get("results") or []

    def test_small_talk_keeps_the_task_and_does_not_ask_which_product(self):
        conversation = self.start()
        self.say(conversation, "gaskets around 50 mm")
        reply = self.say(conversation, "btw what time do you guys usually knock off on fridays lol")
        self.assertNotIn("Which product", reply.text)
        self.assertIn("gaskets around 50 mm", reply.text)
        self.assertEqual(self.results(self.say(conversation, "ok carry on")),
                         self.results(conversation.messages.filter(author="assistant").order_by("pk")[0]))

    def test_grade_code_refinement_keeps_the_size(self):
        conversation = self.start()
        first = self.say(conversation, "rod seals around 30 mm")
        grade = self.results(first)[0]["grade"]
        narrowed = self.say(conversation, f"only the ones in {grade} thanks")
        self.assertTrue(self.results(narrowed))
        self.assertTrue(all(r["grade"] == grade for r in self.results(narrowed)))
        self.assertEqual(narrowed.data["search_criteria"]["near"], "30")

    def test_resume_with_a_narrowing_clause_narrows(self):
        conversation = self.start()
        first = self.say(conversation, "gaskets around 50 mm")
        grade = self.results(first)[-1]["grade"]
        reply = self.say(conversation, f"right, where were we - just the {grade} ones")
        self.assertEqual(reply.data["intent"], "search")
        self.assertTrue(all(r["grade"] == grade for r in self.results(reply)))


class LookupAndConventionTests(EngineFixture):
    """S18-F08 (medium): a supplier part number was answered "no product with that code"; "that size" for supplier
    rows returned a question even when the size was known. S18-F09 (medium): numbering questions ran a product
    search, and observed patterns were never distinguished from approved rules."""

    def test_supplier_part_number_is_answered_from_supplier_documents(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "rows.csv",
                            "Supplier part,Nominal (mm),OD (mm),Width (mm)\nZX-4040,40,50,5\n".encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        reply = self.say(conversation, "ZX-4040")
        self.assertEqual(reply.data["intent"], "source")
        self.assertIn("ZX-4040", reply.text)
        self.assertNotIn("couldn't find a product", reply.text)

    def test_numbering_question_reports_observed_pattern_as_observation(self):
        from unittest.mock import patch
        finding = {"kind": "code", "key": "GK-999999", "family": "gasket", "payload": {"example": "GK-100009"},
                   "exceptions": [{"material_id": "00003566"}], "support": 884,
                   "reason": "884 of 977 approved gasket codes (90%) follow this pattern."}
        conversation = self.start()
        with patch("desk.learning.findings", return_value=[finding]):
            reply = self.say(conversation, "is there a pattern for how we number gaskets?")
        self.assertEqual(reply.data["intent"], "conventions")
        self.assertFalse(reply.data.get("results"))
        self.assertIn("Not approved as a rule yet", reply.text)
        self.assertIn("approves it", reply.text)
        self.assertIn("look like GK-100009", reply.text)
        self.assertIn("00003566", reply.text)


class PlanningTests(EngineFixture):
    """S18-F10 (medium): a new product described without a code got only "what code?"; a named supplier part was
    ignored; an inline classification was silently lost. S18-F11 (high): "but 52 mm" was not the new size and
    "I meant 54 not 52" was not understood (the live model then claimed it had applied it)."""

    def test_description_without_code_offers_matching_references_and_asks_how_much(self):
        conversation = self.start()
        reply = self.say(conversation, "I want to make a new rod seal based on one of our 18 mm compact seals, but a bit wider")
        self.assertTrue(reply.data.get("results"))
        self.assertTrue(all(r["family"] == "rod" for r in reply.data["results"]))
        self.assertIn("How much wider", reply.text)
        self.assertFalse(Item.objects.filter(material_id__startswith="NEW").exists())

    def test_but_size_and_correction_pair_end_in_the_corrected_draft(self):
        conversation = self.start()
        gasket = Item.objects.filter(workspace=self.ws, family="gasket", status="approved").order_by("material_id").first()
        self.say(conversation, f"new gasket like {gasket.material_id} but 52 mm, code S18-GK-1")
        self.assertEqual(self.pending(conversation)[("field", "nominal_mm")].value, "52")
        reply = self.say(conversation, "sorry, I meant 54 not 52")
        self.assertIn("54", reply.text)
        self.assertEqual(self.pending(conversation)[("field", "nominal_mm")].value, "54")
        item = self.apply(conversation)
        self.assertEqual(item.revisions.get(number=item.number).facts["nominal_mm"], "54")

    def test_correction_pair_without_a_matching_value_asks(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S18-RS-2")
        reply = self.say(conversation, "77 not 66")
        self.assertEqual(reply.data["intent"], "clarify")
        self.assertNotIn(("field", "nominal_mm"), self.pending(conversation))


class ConfiguredSharingTests(TestCase):
    """D-76 / S18-A1 (architecture): for owner-configured families the model received no values at all, so live
    fastener and bearing turns could only be worded locally. With the owner's "configured" share the model sees
    customer-visible typed fields; internal and restricted fields, free text, codes and supplier data never leave."""

    @classmethod
    def setUpTestData(cls):
        from . import datasets
        User = get_user_model()
        cls.ws = Workspace.objects.create(name=datasets.FASTENER_COMPANY)
        families.install(cls.ws.pk, families.TEMPLATES["fasteners"])
        cls.owner = User.objects.create_user("f_owner")
        cls.employee = User.objects.create_user("f_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit"])
        datasets.build_fasteners(cls.ws, cls.employee, cls.owner, count=120)

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        self.bodies = []

    def talk(self, share, text, script):
        import json
        from unittest.mock import patch
        from .test_agent import AGENT
        policy.set_ai_share(self.ws.pk, share)
        with override_settings(**LOCAL):
            conversation = orchestrator.start(self.employee, self.ws.pk)[0]

        def post(body, headers, timeout):
            self.bodies.append(body)
            parsed = json.loads(body)
            outputs = [json.loads(i["output"]) for i in parsed["input"] if i.get("type") == "function_call_output"]
            return script(parsed, outputs)
        with override_settings(**AGENT, DATADESK_AI_EVERY_TURN=True), patch("desk.ai.openai_adapter._post", side_effect=post):
            return orchestrator.respond(self.employee, self.ws.pk, conversation, text)

    def secrets(self):
        from .models import Revision
        found = set()
        for rev in Revision.objects.filter(item__workspace=self.ws):
            for key in ("supplier_code", "cost", "alt_names"):
                if rev.facts.get(key):
                    found.add(rev.facts[key])
        found |= set(Item.objects.filter(workspace=self.ws).values_list("material_id", flat=True))
        return found

    def test_shared_public_fields_reach_the_model_and_nothing_else_does(self):
        def script(body, outputs):
            first = outputs[0]["results_in_order"][0]
            return answer(f"{first['ref']} is {first['material']} in {first['thread size']}.")
        from .models import Revision
        bolt = Revision.objects.filter(item__workspace=self.ws, item__family="bolt", item__status="approved",
                                       facts__material="Stainless A4").first().facts
        reply = self.talk(["configured", "dimensions"], f"got any {bolt['thread']} bolts in stainless A4?", script)
        body = "\n".join(b.decode() if isinstance(b, bytes) else b for b in self.bodies)
        self.assertIn("Stainless A4", body)
        self.assertIn(bolt["thread"], body)
        self.assertEqual(reply.data["worded_by"], "ai")
        leaked = [s for s in self.secrets() if s and s in body]
        self.assertEqual(leaked, [])
        for word in ("supplier product code", "supplier cost", "other names"):
            self.assertNotIn(word, body.lower())

    def test_without_the_share_no_configured_value_leaves(self):
        def script(body, outputs):
            return answer("Here they are.")
        reply = self.talk(["dimensions"], "got any M12 bolts in stainless A4?", script)
        body = "\n".join(b.decode() if isinstance(b, bytes) else b for b in self.bodies)
        self.assertNotIn("Stainless A4", body)
        self.assertNotIn("M12", body)
        self.assertEqual(reply.data["worded_by"], "local")


class WordingTruthTests(AgentFixture):
    """S18-F13 (medium, found by reading live transcripts): a shared grade typed by the employee reached the model
    as a product handle, so it denied the narrowed results it was looking at; "dusty" was hidden and misread;
    "prepared ... with the size change applied" implied an applied change."""

    def test_shared_grade_and_condition_words_reach_the_model_as_words(self):
        from .ai.projection import Mask, masked_words
        grade = next(r.facts["grade"] for r in __import__("desk.models", fromlist=["Revision"]).Revision.objects.filter(
            item__workspace=self.ws, approval__isnull=False) if r.facts.get("grade"))
        words, _numbers = masked_words(f"only the ones in {grade} for a dusty spot on friday", Mask(self.ws.pk))
        self.assertIn(grade, words)
        self.assertIn("dusty", words)
        self.assertNotIn("P1", words)

    def test_applied_wording_is_not_shown(self):
        conversation = self.start()
        reply = self.talk(conversation, "new gasket like QA-GK-1900 but 52 mm, code S18-GK-9",
                          lambda body, outputs: answer("Done - I've prepared it with the size change applied."))
        self.assertNotIn("applied", reply.text)
        self.assertEqual(reply.data["worded_by"], "local")


class ConservativeDefaultWordingTests(TestCase):
    def test_undeclared_family_explains_why_without_inventing_a_dependency(self):
        from .ai import configured, schema
        spec = {"key": "gauge", "label": "Gauge", "fields": [
            {"key": "a_mm", "label": "A (mm)", "type": "decimal", "access": "public", "required": True},
            {"key": "b_mm", "label": "B (mm)", "type": "decimal", "access": "public", "required": True}]}
        ws = Workspace.objects.create(name="Fictional Gauges")
        families.install(ws.pk, [spec])
        text = configured._withheld_text(schema.for_family("gauge"), {"b_mm"}, {"a_mm"})
        self.assertIn("doesn't record which measurements depend", text)
        self.assertNotIn("because it depends", text)


class SpreadsheetFormulaTests(TestCase):
    """S18-F14 (low): descriptive text could start with a formula character; exports write text cells (verified
    here), and such text is now refused. Identifiers keep their exact spelling (BR01)."""

    def test_formula_text_is_refused_and_exports_never_contain_formulas(self):
        import io
        import zipfile
        from . import contract
        from .workbook import write_workbook
        self.assertIsNotNone(services._field_problem("classification", "=HYPERLINK(\"x\")"))
        self.assertIsNone(services._field_problem("material_id", "=00123"))
        data = write_workbook([{f: "" for f in contract.PUBLIC_FIELDS} | {"material_id": "=00123"}],
                              contract.PUBLIC_FIELDS)
        sheet = zipfile.ZipFile(io.BytesIO(data)).read("xl/worksheets/sheet1.xml").decode()
        self.assertNotIn("<f>", sheet)
        self.assertIn("=00123", sheet)


class SavedMappingDriftTests(TestCase):
    """S18-F15 (medium): a reused mapping silently took the first of two columns with the saved heading."""

    def test_repeated_heading_refuses_instead_of_guessing(self):
        from types import SimpleNamespace
        from . import onboarding
        profile = SimpleNamespace(mapping={"headers": ["Code", "Length (mm)", "Thread"],
                                           "columns": {"0": "material_id", "1": "length_mm", "2": "thread"}})
        mapping, drift = onboarding.apply_profile(profile, ["Thread", "Code", "Length (mm)", "Notes"])
        self.assertEqual((mapping[0], mapping[1], mapping[2], mapping[3]), ("thread", "material_id", "length_mm", ""))
        self.assertEqual(drift["added"], ["Notes"])
        with self.assertRaises(ValidationError):
            onboarding.apply_profile(profile, ["Code", "Length (mm)", "Length (mm)", "Thread"])


class LearningEvidenceTests(TestCase):
    """S18-F16 (medium): duplicate records counted as independent evidence for wording and relations."""

    def test_duplicates_do_not_manufacture_a_relation(self):
        from unittest.mock import patch
        from . import learning
        base = {"thread": "M8", "material": "Stainless A4", "strength": "A4-80", "finish": "Plain"}
        rows = [{"item_id": i, "item__material_id": f"X-{i}", "item__family": "bolt", "number": 1,
                 "facts": dict(base, length_mm="30")} for i in range(6)]
        rows += [{"item_id": 10 + i, "item__material_id": f"Y-{i}", "item__family": "bolt", "number": 1,
                  "facts": dict(base, material="Steel", strength="8.8", length_mm=str(20 + i))} for i in range(6)]
        with patch("desk.learning.released_rows", return_value=rows), \
                patch("desk.learning.approved_corrections", return_value={}), \
                patch("desk.learning.categorical_fields", return_value=["material", "strength"]), \
                patch("desk.learning.wording_fields", return_value=[]):
            found = [f for f in learning.findings(0) if f["kind"] == "relation"]
        keys = {f["key"] for f in found}
        self.assertNotIn("material=Stainless A4 -> strength", keys)   # six copies of one record are one record
        self.assertIn("material=Steel -> strength", keys)          # six distinct records still count


class SupplierFamilyInferenceTests(TestCase):
    """S18-F17 (medium): one outside-diameter or width value classified a supplier row as a rod seal."""

    def test_only_positive_evidence_classifies_a_row(self):
        from . import sources
        self.assertEqual(sources.builtin_family({"values": {"nominal_mm": "50", "outer_mm": "90"}}), "")
        self.assertEqual(sources.builtin_family({"values": {"nominal_mm": "50", "outer_mm": "90"}},
                                                "acme-gaskets-2026.csv"), "gasket")
        self.assertEqual(sources.builtin_family({"values": {"nominal_mm": "20", "outer_mm": "28", "width_mm": "5"}}),
                         "rod")
        self.assertEqual(sources.builtin_family({"values": {"outer_mm": "28"}, "text": "Flat gasket 20"}), "gasket")


class BackupCipherTests(TestCase):
    """S18-F18 (medium): backups were a custom OpenSSL CBC + HMAC composition, wrote an unencrypted dump to disk
    before encrypting it, and did not authenticate the manifest. Format 2 uses AES-256-GCM (PyCA cryptography)."""

    def setUp(self):
        import importlib.util
        import tempfile
        from pathlib import Path
        from django.conf import settings
        spec = importlib.util.spec_from_file_location("backup_script", Path(settings.BASE_DIR) / "scripts" / "backup.py")
        self.backup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.backup)
        self.dir = Path(tempfile.mkdtemp())

    def encrypt(self, data, secret=b"k" * 48):
        import io
        manifest = {"database": "datadesk_synthetic_x", "created": "now", "migration": "0018", "format": "pg_dump custom"}
        sha, tag = self.backup.encrypt_stream(io.BytesIO(data), self.dir / "b.enc", secret, manifest)
        manifest.update(plain_sha256=sha, tag=tag, encrypted=True)
        return manifest

    def test_round_trip_and_every_kind_of_tampering_is_refused(self):
        import hashlib
        data = b"PGDMP" + bytes(range(256)) * 9000
        manifest = self.encrypt(data)
        self.assertNotIn(b"PGDMP", (self.dir / "b.enc").read_bytes())
        out = self.dir / "out.dump"
        self.assertEqual(self.backup.decrypt_file(self.dir / "b.enc", out, b"k" * 48, manifest),
                         hashlib.sha256(data).hexdigest())
        self.assertEqual(out.read_bytes(), data)
        self.assertIsNone(self.backup.decrypt_file(self.dir / "b.enc", out, b"x" * 48, manifest))      # wrong key
        self.assertFalse(out.exists())                                                                 # no partial file
        self.assertIsNone(self.backup.decrypt_file(self.dir / "b.enc", out, b"k" * 48,
                                                   {**manifest, "database": "datadesk_other"}))         # manifest edited
        raw = bytearray((self.dir / "b.enc").read_bytes())
        raw[100] ^= 1
        (self.dir / "b.enc").write_bytes(bytes(raw))
        self.assertIsNone(self.backup.decrypt_file(self.dir / "b.enc", out, b"k" * 48, manifest))      # file edited

    def test_each_backup_uses_a_fresh_nonce(self):
        first, second = self.encrypt(b"same"), None
        (self.dir / "b.enc").unlink()
        second = self.encrypt(b"same")
        self.assertNotEqual(first["nonce"], second["nonce"])


class LedgerDurabilityTests(TestCase):
    """S18-F19 (high, accounting): spend vanished from the combined ceiling when a database was dropped any way
    other than the reset script; a failed reset double-counted; a corrupt ledger file crashed obscurely."""

    def setUp(self):
        import importlib.util
        import tempfile
        from pathlib import Path
        from django.conf import settings
        spec = importlib.util.spec_from_file_location("pilot_s18", Path(settings.BASE_DIR) / "scripts" / "pilot.py")
        self.pilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pilot)
        self.folder = Path(tempfile.mkdtemp())
        self.pilot.STATE, self.pilot.CARRIED = self.folder, self.folder / "carried-ledgers.json"

    def total(self, present, spend, oids):
        from unittest import mock
        with mock.patch.object(self.pilot, "databases", return_value=present), \
                mock.patch.object(self.pilot, "ledger", side_effect=lambda db: spend.get(db, (0, 0))), \
                mock.patch.object(self.pilot, "identity", side_effect=lambda db: oids.get(db, "")):
            return sum(s + h for s, h in self.pilot.ledgers().values())

    def test_spend_survives_a_manual_drop_and_a_recreated_database_counts_separately(self):
        oids = {"datadesk_synthetic_a": "101"}
        self.assertEqual(self.total(["datadesk_synthetic_a"], {"datadesk_synthetic_a": (5000, 0)}, oids), 5000)
        self.assertEqual(self.total([], {}, oids), 5000)                                    # dropped by hand
        oids["datadesk_synthetic_a"] = "202"                                                # recreated, new spend
        self.assertEqual(self.total(["datadesk_synthetic_a"], {"datadesk_synthetic_a": (700, 0)}, oids), 5700)

    def test_a_failed_reset_does_not_double_count(self):
        from unittest import mock
        oids = {"datadesk_synthetic_b": "303"}
        spend = {"datadesk_synthetic_b": (900, 0)}
        self.assertEqual(self.total(["datadesk_synthetic_b"], spend, oids), 900)
        with mock.patch.object(self.pilot, "ledger", return_value=(900, 0)), \
                mock.patch.object(self.pilot, "identity", return_value="303"):
            self.pilot.carry("datadesk_synthetic_b", "reset")
            self.pilot.carry("datadesk_synthetic_b", "reset retried")                     # DROP failed twice
        self.assertEqual(self.total(["datadesk_synthetic_b"], spend, oids), 900)          # still present
        self.assertEqual(self.total([], {}, oids), 900)                                    # finally dropped

    def test_unreadable_ledger_file_stops_instead_of_guessing(self):
        self.pilot.highwater_path().write_text("{not json")
        with self.assertRaises(SystemExit):
            self.total([], {}, {})


class StartupDiagnosisTests(TestCase):
    """S18-F20 (medium, operations): the service ran the full diagnosis before start, so an uncertain AI charge
    or a stale backup would have kept DataDesk down. --startup fails only on unsafe serving conditions."""

    def run_diagnose(self, *args):
        import io
        import json
        from django.core.management import call_command
        out, code = io.StringIO(), 0
        try:
            call_command("diagnose", "--json", *args, stdout=out)
        except SystemExit as exc:
            code = exc.code
        return code, json.loads(out.getvalue())

    def test_uncertain_charge_alerts_but_does_not_block_startup(self):
        import uuid
        from django.utils import timezone
        from .models import AIProviderAttempt, AIProviderTurn, Conversation, Message
        ws = Workspace.objects.create(name="Startup Fictional Ltd")
        owner = get_user_model().objects.create_user("startup_owner")
        conv = Conversation.objects.create(workspace=ws, user=owner, provider="openai")
        message = Message.objects.create(conversation=conv, author="employee", text="hello")
        turn = AIProviderTurn.objects.create(message=message, expires_at=timezone.now())
        AIProviderAttempt.objects.create(turn=turn, request_id=uuid.uuid4(), pricing_version="t", reserved=10,
                                         input_limit=1, output_limit=1, state="uncertain")
        self.assertEqual(self.run_diagnose()[0], 1)
        code, data = self.run_diagnose("--startup")
        self.assertEqual(code, 0)
        self.assertEqual(next(r for r in data["checks"] if r["check"] == "ai uncertain attempts")["state"], "fail")

    @override_settings(DATADESK_WORKSPACE="Missing business")
    def test_unsafe_tenant_binding_still_blocks_startup(self):
        self.assertEqual(self.run_diagnose("--production", "--startup")[0], 1)


class FinalRunRepairTests(EngineFixture):
    """Defects found by the untouched final-only run (fixed afterwards; reruns are development evidence).
    S18-F21: "what about U-cups instead" was treated as small talk or answered without searching; "go back to all
    materials" dropped the family; "now same thing but gaskets" lost the size range.
    S18-F22: "take the supplier's RX row" and "1 mm narrower than the supplier says" were not understood."""

    def results(self, message):
        return message.data.get("results") or []

    def test_changing_one_criterion_widening_and_switching_family_keep_the_rest(self):
        conversation = self.start()
        self.say(conversation, "rod seals around 30 mm")
        grade = self.results(conversation.messages.filter(author="assistant").last())[0]["grade"]
        narrowed = self.say(conversation, f"only {grade} please")
        self.assertEqual(narrowed.data["search_criteria"]["exact"].get("grade"), grade)
        widened = self.say(conversation, "actually go back to all materials")
        self.assertEqual(widened.data["intent"], "search")
        self.assertEqual(widened.data["search_criteria"]["family"], "rod")
        self.assertEqual(widened.data["search_criteria"]["near"], "30")
        self.assertNotIn("grade", widened.data["search_criteria"]["exact"])
        switched = self.say(conversation, "now same thing but gaskets")
        self.assertEqual((switched.data["search_criteria"]["family"], switched.data["search_criteria"]["near"]),
                         ("gasket", "30"))
        changed = self.say(conversation, "what about the wiper ones instead")
        self.assertEqual(changed.data["intent"], "search")
        self.assertNotIn("outside what I can see", changed.text)

    def test_supplier_row_named_casually_and_relative_change_from_it(self):
        from . import sources
        doc = sources.stage(self.owner, self.ws.pk, "rows.csv",
                            "Supplier part,Nominal (mm),OD (mm),Width (mm)\nZX-2028,20,28,5.5\n".encode())
        sources.confirm(self.owner, self.ws.pk, doc.pk)
        conversation = self.start()
        first = self.say(conversation, "I need a new rod seal for a 20 mm rod. take the supplier's ZX-2028 row")
        self.assertIn("ZX-2028", first.text)
        second = self.say(conversation, "make it 1 mm narrower than the supplier says")
        self.assertIn("4.5 mm", second.text)
        self.say(conversation, "code S18-RS-50")
        self.assertEqual(self.pending(conversation)[("field", "width_mm")].value, "4.5")
        item = self.apply(conversation)
        self.assertEqual(item.revisions.get(number=item.number).facts["width_mm"], "4.5")


class ConfiguredLookupTests(TestCase):
    """S18-F22/F23: a configured supplier code wasn't found; "longer than 60" wasn't understood for configured
    families; a business without seals got the seal search with empty rows."""

    @classmethod
    def setUpTestData(cls):
        from . import datasets, sources
        User = get_user_model()
        cls.ws = Workspace.objects.create(name=datasets.FASTENER_COMPANY)
        families.install(cls.ws.pk, families.TEMPLATES["fasteners"])
        cls.owner = User.objects.create_user("c_owner")
        cls.employee = User.objects.create_user("c_employee")
        Membership.objects.create(workspace=cls.ws, user=cls.owner, role="owner")
        Membership.objects.create(workspace=cls.ws, user=cls.employee, role="employee",
                                  capabilities=["create", "edit", "verify", "submit"])
        datasets.build_fasteners(cls.ws, cls.employee, cls.owner, count=200)
        from django.conf import settings
        data = (settings.BASE_DIR / "fixtures" / "fasteners-supplier-spec.csv").read_bytes()
        doc = sources.stage(cls.owner, cls.ws.pk, "fasteners-supplier-spec.csv", data)
        sources.confirm(cls.owner, cls.ws.pk, doc.pk)

    def setUp(self):
        AIProviderBudget.objects.get_or_create(pk=1)
        with override_settings(**LOCAL):
            self.conv = orchestrator.start(self.employee, self.ws.pk)[0]

    def say(self, text):
        with override_settings(**LOCAL):
            return orchestrator.respond(self.employee, self.ws.pk, self.conv, text)

    def test_configured_supplier_code(self):
        reply = self.say("what's the supplier spec say for KWF-50155")
        self.assertIn("FICT-HB-1255G", reply.text)
        self.assertIn("55 mm", reply.text)

    def test_comparison_filters_and_follow_up(self):
        from .models import Revision
        self.say("M10 bolts")
        reply = self.say("longer than 60 only")
        codes = [r["material_id"] for r in reply.data["results"]]
        self.assertTrue(codes)
        for code in codes:
            facts = Revision.objects.filter(item__material_id=code, item__workspace=self.ws).latest("number").facts
            self.assertEqual(facts["thread"], "M10")
            self.assertGreater(float(facts["length_mm"]), 60)

    def test_no_seal_search_in_a_business_without_seals(self):
        reply = self.say("anything around 20")
        self.assertFalse(reply.data.get("results"))
        self.assertNotIn("( mm)", reply.text)


class LocalFollowUpTests(EngineFixture):
    """S18-F24 (medium, no-AI path and demonstration default): "where does its pack size come from" after "the
    second one", "compare 1 and 3", "which of those two is wider", "base it on X instead" and a two-code duplicate
    question were misread."""

    def test_positions_follow_ups_and_which_is_wider(self):
        conversation = self.start()
        first = self.say(conversation, "rod seals around 18 mm")
        shown = [r["material_id"] for r in first.data["results"]]
        compared = self.say(conversation, "compare 1 and 3")
        self.assertEqual([r["material_id"] for r in compared.data["compared"]], [shown[0], shown[2]])
        wider = self.say(conversation, "ok which of those two is wider")
        self.assertEqual(wider.data["intent"], "which_field")
        self.assertTrue(shown[0] in wider.text and shown[2] in wider.text)
        origin = self.say(conversation, "the second one - where does its width come from?")
        self.assertEqual(origin.data["intent"], "provenance")
        self.assertIn(shown[1], origin.text)

    def test_changing_the_reference_and_duplicate_pair(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S18-RS-60")
        self.say(conversation, "actually base it on QA-RS-1801 instead")
        self.assertEqual(self.pending(conversation)[("create", "create")].reference.item.material_id, "QA-RS-1801")
        reply = self.say(self.start(), "are QA-RS-6300 and QA-RS-6301 duplicates? should I just use either?")
        self.assertEqual(reply.data["intent"], "compare")
        self.assertIn("never merges", reply.text)
        self.assertIn("can't tell you which one suits", reply.text)
