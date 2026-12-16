"""Session 25 continuation (review C): one conversation drives every model-facing agent tool over products, issues,
withdrawals and supplier documents that carry canary values in each private channel, and every serialized provider
request body is scanned. Drawings, notes, issue descriptions, withdrawal notes, supplier documents, supplier names and
part numbers, and product codes (sent only as handles) must never appear."""
import json

from .test_agent import AgentFixture, answer, call_body

CANARIES = (b"REVCANARYQ", b"DRW-CANARY-Q", b"NOTE CANARY", b"ISSUE CANARY", b"QUIRKCANARY", b"QK-CAN-77", b"quirk-canary",
            b"RETIRE CANARY", b"CAN-RS-1", b"CAN-RS-2", b"CAN-NEW-9")
NO_STEP = {"reference": None, "reference_described": None, "changes": [], "new_code": None, "family": None}
NO_SEARCH = {"near_mm": None, "min_mm": None, "max_mm": None, "outer_mm": None, "width_mm": None, "words": [],
             "keep_previous": False, "configured_family": None, "filters": []}


def ref_at(body, position):
    memory = json.loads(body["input"][0]["content"]).get("memory", {})
    return next((r["ref"] for r in memory.get("results_in_order") or [] if r.get("position") == position), None)


class DisclosureSweepTests(AgentFixture):
    def setUp(self):
        super().setUp()
        from . import lifecycle, services, sources
        from .models import Item
        from .test_session23 import Reviewer
        reviewer = Reviewer.make(self.ws, "sweep_reviewer")
        w = self.ws.pk
        for code in ("CAN-RS-1", "CAN-RS-2"):
            item = services.create(self.employee, w, code, "rod")
            rev = services.save(self.employee, w, item.pk, 1, dict(
                classification="U-cup rod seal", grade="N70", nominal_mm="47.5", outer_mm="57.5", width_mm="6",
                drawing="DRW-CANARY-Q", drawing_rev="REVCANARYQ", notes="NOTE CANARY internal remark"), True)
            services.submit(self.employee, w, item.pk, rev.number, _existing_catalogue=True)
            services.review(reviewer, w, item.pk, rev.number, True)
        first = Item.objects.get(workspace_id=w, material_id="CAN-RS-1")
        lifecycle.record_issue(self.employee, w, first.pk, "inconsistent_value", "observation",
                               "ISSUE CANARY the outer diameter looks wrong", field="outer_mm")
        second = Item.objects.get(workspace_id=w, material_id="CAN-RS-2")
        request = lifecycle.request_retirement(self.employee, w, second.pk, "retire", "other",
                                               note="RETIRE CANARY superseded")
        lifecycle.decide_retirement(reviewer, w, request.pk, True)
        sheet = ("Supplier part,Description,Nominal (mm),Outer (mm),Width (mm),Supplier\n"
                 "QK-CAN-77,U-cup rod seal 47.5 (fictional),47.5,57.5,6,QUIRKCANARY Supply\n").encode()
        staged = sources.stage(self.employee, w, "quirk-canary.csv", sheet)
        sources.confirm(self.employee, w, staged.pk)

    def turn(self, conversation, text, plan):
        called = []

        def script(body, outputs):
            if not called:
                called.append(True)
                calls = plan(body)
                if calls:
                    return call_body(*calls)
            return answer("Done.")
        return self.talk(conversation, text, script, DATADESK_AI_EVERY_TURN=True)

    def test_no_private_value_reaches_the_provider_through_any_tool(self):
        conversation = self.start()
        steps = [
            ("tell me about CAN-RS-1", lambda b: [("show_product", {"ref": None})]),
            ("rod seals 47.5", lambda b: [("search_products", {"family": "rod", **NO_SEARCH})]),
            ("compare the first two", lambda b: [("compare_products", {"refs": [ref_at(b, 1), ref_at(b, 2)],
                                                                      "described": []})]),
            ("compare CAN-RS-1 and CAN-RS-2", lambda b: [("compare_products", {"refs": [], "described": []})]),
            ("is CAN-RS-2 still in use?", lambda b: [("show_product", {"ref": None})]),
            ("anything wrong with CAN-RS-1?", lambda b: [("show_product", {"ref": None})]),
            ("where did CAN-RS-1's values come from?", lambda b: [("explain_sources", {"ref": None})]),
            ("new rod seal based on CAN-RS-1, 1 mm wider, code CAN-NEW-9",
             lambda b: [("product_step", {"action": "start_or_update_product", **NO_STEP})]),
            ("what would the description be?", lambda b: [("product_step", {"action": "write_description", **NO_STEP})]),
            ("do we already have that?", lambda b: [("product_step", {"action": "check_duplicates", **NO_STEP})]),
            ("anything in the supplier files for a 47.5 rod seal?",
             lambda b: [("find_supplier_rows", {"near_mm": None, "family": "rod", "compare": None})]),
            ("use the supplier files", lambda b: [("product_step", {"action": "use_supplier_documents", **NO_STEP})]),
            ("take the nominal and outer diameter from that supplier row",
             lambda b: [("product_step", {"action": "use_supplier_documents", **NO_STEP})]),
            ("what's left?", lambda b: [("task_status", {"detail": "summary"})]),
            ("where did those values come from?", lambda b: [("explain_sources", {"ref": None})]),
        ]
        for topic in ("naming_and_terms", "family_fields", "data_issues", "supplier_conflicts", "product_lifecycle",
                      "confidentiality", "uncertainty"):
            steps.append((f"tell me about {topic.replace('_', ' ')}",
                          lambda b, t=topic: [("company_knowledge", {"topic": t})]))
        for text, plan in steps:
            reply = self.turn(conversation, text, plan)
            if text.startswith("where did those"):
                self.assertIn("supplier document quirk-canary.csv", reply.text)    # the sources were really traced
        self.assertGreater(len(self.bodies), len(steps))
        for raw in self.bodies:
            for secret in CANARIES:
                self.assertNotIn(secret, raw)


class QueryDisclosureTests(AgentFixture):
    """Session 26: the typed query's wording (conditions, exclusions, spelling notes) reaches the model only as the workspace
    shares it, and a computed answer needs no provider request at all."""

    def share(self, *fields):
        from .models import Workspace
        workspace = Workspace.objects.get(pk=self.ws.pk)
        workspace.policy = {**workspace.policy, "ai_share": list(fields)}
        workspace.save(update_fields=["policy"])

    def grade_in_two_sizes(self):
        from .catalogue import released_revisions
        rows = [r.facts for r in released_revisions(self.ws.pk).filter(item__family="rod")]
        return next((a["nominal_mm"], a["grade"]) for a in rows if any(
            b["nominal_mm"] == a["nominal_mm"] and b["grade"] != a["grade"] for b in rows))

    def test_an_excluded_grade_is_not_sent_when_grades_are_not_shared(self):
        self.share("dimensions")
        size, grade = self.grade_in_two_sizes()
        conversation = self.start()
        reply = self.talk(conversation, f"{size} mm rod sealz, anything but {grade}", lambda b, o: answer("Here they are."),
                          DATADESK_AI_EVERY_TURN=True)
        self.assertTrue(reply.data["results"])
        self.assertTrue(all(r["grade"] != grade for r in reply.data["results"]))
        self.assertTrue(self.bodies)
        for body in self.bodies:
            for private in (grade, "sealz", *[r["grade"] for r in reply.data["results"]], *[r["material_id"] for r in reply.data["results"]]):
                self.assertNotIn(f'{private}'.encode(), body.split(b'"tools"')[0] if b'"tools"' in body else body, private)

    def test_a_computed_answer_makes_no_provider_request(self):
        conversation = self.start()
        for text in ("how many rod seals do we have?", "what's the widest rod seal we've got?", "what grade is QA-RS-1800?"):
            with self.subTest(text=text):
                reply = self.talk(conversation, text, lambda b, o: self.fail("a provider request was made"))
                self.assertEqual(reply.data["worded_by"], "local")
                self.assertNotIn("failure", reply.data)
        self.assertFalse(self.bodies)

    def test_the_models_search_can_exclude_choose_either_and_rank(self):
        size, grade = self.grade_in_two_sizes()
        search = {**NO_SEARCH, "family": "rod", "extreme": None}
        conversation = self.start()

        def excluding(body, outputs):
            if not outputs:
                # The model got the polarity wrong; the employee's own words decide.
                return call_body(("search_products", {**search, "filters": [
                    {"field": "grade", "op": "is", "value": grade, "value2": None}]}))
            return answer("Here they are.")
        reply = self.talk(conversation, f"my mate reckons we should look at rod seals that aren't {grade}", excluding)
        self.assertTrue(reply.data.get("results"), reply.data)
        self.assertTrue(all(r["grade"] != grade for r in reply.data["results"]))

        def ranking(body, outputs):
            if not outputs:
                return call_body(("search_products", {**search, "filters": [], "extreme": {"field": "width", "which": "highest"}}))
            return answer("That one.")
        from decimal import Decimal
        from .catalogue import released_revisions
        widest = max(Decimal(r.facts["width_mm"]) for r in released_revisions(self.ws.pk).filter(item__family="rod"))
        reply = self.talk(self.start(), "reckon you could dig out our chunkiest rod seal by width", ranking)
        self.assertEqual(Decimal(reply.data["results"][0]["dimensions"]["width_mm"]), widest)


class ErrorDisclosureTests(AgentFixture):
    """Session 27.1 (D-174): the text of a refused step is also something that leaves."""

    def test_a_refused_step_never_quotes_a_code_or_supplier_item(self):
        from . import sources
        sheet = b"Supplier part,Description,Nominal (mm),Outer (mm),Width (mm),Supplier\nQK-CAN-77,U-cup rod seal 47.5 (fictional),47.5,57.5,6,QUIRK\n"
        sources.confirm(self.employee, self.ws.pk, sources.stage(self.employee, self.ws.pk, "quirk-canary.csv", sheet).pk)
        for described in ("P1 seal", "P2", "P1"):
            for text in ("add the QK-CAN-77 seal as CAN-NEW-9, it's a wiper", "do something with ZZ-CANARY-4 and QK-CAN-77 for me"):
                with self.subTest(described=described, text=text):
                    self.bodies.clear()
                    self.talk(self.start(), text, lambda b, o: answer("Which one?") if len(o) > 1 else call_body(
                        ("product_step", {"action": "start_or_update_product", **NO_STEP, "reference_described": described, "changes": [
                            {"field": "supplier reference", "change": "set", "value": "P1"}], "new_code": "P2"}),
                        ("find_supplier_rows", {"family": "rod", "filters": [{"field": "supplier reference", "op": "is", "value": "P1", "value2": None}], "near_mm": None,
                                                "not_in_catalogue": False, "compare": None})), DATADESK_AI_EVERY_TURN=True)
                    self.assertTrue(self.bodies)
                    for raw in self.bodies:
                        for secret in (b"QK-CAN-77", b"CAN-NEW-9", b"ZZ-CANARY-4", b"quirk-canary"):
                            self.assertNotIn(secret, raw)
