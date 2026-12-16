"""Session 27: structured model requests executed as stated, masking-v3, the GPT-6.1 Sol request and its accounting, DataDesk's own
wording, and pages that use each business's own families. Provider responses are simulated; nothing is sent."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from . import catalogue, sources
from .ai import accounting, openai_adapter as oa, steps, vocabulary
from .ai.engine import load_state
from .ai.projection import Mask, masked_words
from .catalogue import released_revisions
from .models import AIProviderAttempt, Item, Revision
from .test_agent import AGENT, AgentFixture, answer, call_body
from .test_session25 import BearingsFixture, FastenerFixture
from .test_session26 import plan_facts

NOTHING = {"reference": None, "reference_described": None, "supplier_row": None, "keep_rest": False, "changes": [], "new_code": None,
           "family": None}


def search(**args):
    return call_body(("search_products", {"family": None, "filters": [], "extreme": None, "keep_previous": False, **args}))


def step(**args):
    return call_body(("product_step", {"action": "start_or_update_product", **NOTHING, **args}))


def is_(field, value, op="is", value2=None):
    return {"field": field, "op": op, "value": value, "value2": value2}


class FastenerTalk(FastenerFixture):
    """The live path over owner-configured families, with a scripted provider."""

    def setUp(self):
        super().setUp()
        from . import policy
        policy.set_ai_share(self.fws.pk, ["dimensions", "grade", "classification", "configured"])

    def open(self):
        from .ai import orchestrator
        return orchestrator.start(self.femployee, self.fws.pk)[0]

    def ask(self, conversation, text, script, **settings):
        seals, person = self.ws, self.employee
        self.ws, self.employee = self.fws, self.femployee
        try:
            return self.talk(conversation, text, script, **settings)
        finally:
            self.ws, self.employee = seals, person


# ------------------------------------------------------------------------------------------------ provider request and accounting
SOL = {"model": "gpt-6.1-sol", "version": "fixture-sol", "input_usd": "2.00", "cached_usd": "0.10", "output_usd": "10.00",
       "nzd_per_usd": "2.0", "cache_write_usd": "2.50"}


class ModelSupportTests(SimpleTestCase):
    def test_only_checked_model_families_are_supported(self):
        for model in ("gpt-5.4-mini-2026-03-17", "gpt-5.4", "gpt-5.5", "gpt-5.5-2026-04-23", "gpt-6.1-sol"):
            self.assertIsNotNone(oa.traits(model), model)
        for model in ("", None, "gpt-6.2-sol", "gpt-5.4-pro", "gpt-6.1-sol-x", "gpt-4.1"):
            self.assertIsNone(oa.traits(model), model)

    def test_a_price_below_the_published_rate_is_refused(self):
        self.assertEqual(oa._pricing(json.dumps(SOL), "gpt-6.1-sol").cost(0, 1_000_000), 20_000_000)
        for change in ({"input_usd": "1.99"}, {"output_usd": "9.99"}, {"cached_usd": "0.09"}, {"cache_write_usd": "2.49"}):
            with self.subTest(change), self.assertRaises(oa.ProviderUnavailable):
                oa._pricing(json.dumps({**SOL, **change}), "gpt-6.1-sol")
        with self.assertRaises(oa.ProviderUnavailable):         # cache writes must be priced when they are billed
            oa._pricing(json.dumps({k: v for k, v in SOL.items() if k != "cache_write_usd"}), "gpt-6.1-sol")
        with self.assertRaises(oa.ProviderUnavailable):         # the faster tier costs twice as much
            oa._pricing(json.dumps(SOL), "gpt-6.1-sol", "fast")

    def test_cache_writes_are_charged_and_reserved_at_their_own_rate(self):
        price = oa._pricing(json.dumps(SOL), "gpt-6.1-sol")
        # 1,000 ordinary + 4,000 cached + 3,000 written + 100 output tokens, in micro-NZD
        expected = (1000 * Decimal("2") + 4000 * Decimal("0.1") + 3000 * Decimal("2.5") + 100 * 10) * 2
        self.assertEqual(price.cost(8000, 100, 4000, 3000), int(expected))
        self.assertEqual(price.ceiling(8000, 100), price.cost(8000, 100, 0, 8000))
        self.assertGreater(price.ceiling(8000, 100), price.cost(8000, 100))

    def test_usage_with_cache_writes_is_read_and_impossible_usage_is_refused(self):
        usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "output_tokens_details": {"reasoning_tokens": 4},
                 "input_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 30}}
        self.assertEqual(oa._usage({"usage": usage})["cache_write_tokens"], 30)
        usage["input_tokens_details"]["cache_write_tokens"] = 41
        self.assertIsNone(oa._usage({"usage": usage}))

    def test_a_progress_note_beside_a_tool_call_is_not_the_answer(self):
        note = {"type": "message", "role": "assistant", "phase": "commentary", "content": [{"type": "output_text", "text": "Looking."}]}
        call = {"type": "function_call", "call_id": "call_1", "name": "show_product", "arguments": "{}"}
        self.assertEqual(list(oa._output({"status": "completed", "output": [note, call]}, 0)), ["tool_calls"])


class LauncherTests(SimpleTestCase):
    def test_every_offered_model_has_prices_and_a_reasoning_setting_it_accepts(self):
        import importlib.util
        from django.conf import settings
        spec = importlib.util.spec_from_file_location("pilot_s27", settings.BASE_DIR / "scripts" / "pilot.py")
        pilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pilot)
        self.assertEqual(pilot.MODEL, "gpt-6.1-sol")
        for name in pilot.MODELS:
            with self.subTest(name):
                self.assertIn(pilot.REASONING[name], oa.traits(name).efforts)
                self.assertEqual(Decimal(pilot.FAST[name]["output_usd"]), 2 * Decimal(pilot.MODELS[name]["output_usd"]))
                self.assertEqual(pilot.FAST[name]["nzd_per_usd"], pilot.MODELS[name]["nzd_per_usd"])


class SolRequestTests(AgentFixture):
    CONFIG = {**AGENT, "DATADESK_AI": {**AGENT["DATADESK_AI"], "model": "gpt-6.1-sol", "budget_nzd": "5"},
              "DATADESK_OPENAI_PRICING": json.dumps(SOL), "DATADESK_OPENAI_AGENT_REASONING": "low"}

    def reply(self, text="Hello there."):
        body = json.loads(answer(text)[1])
        body.update(model="gpt-6.1-sol", usage={"input_tokens": 5000, "output_tokens": 50, "total_tokens": 5050,
                                                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 4000},
                                                "output_tokens_details": {"reasoning_tokens": 10}})
        return 200, json.dumps(body).encode()

    def context(self, body):
        return json.loads(next(i for i in body["input"] if i["role"] == "user")["content"])

    def test_only_the_standing_instructions_are_written_to_the_prompt_cache(self):
        reply = self.talk(self.start(), "good morning, how are you finding the weather?", lambda b, o: self.reply(), **self.CONFIG)
        self.assertEqual(reply.data["worded_by"], "ai")
        body = json.loads(self.bodies[0])
        self.assertEqual(body["reasoning"], {"effort": "low"})
        self.assertIs(body["store"], False)
        self.assertEqual(body["prompt_cache_options"]["mode"], "explicit")
        self.assertNotIn("instructions", body)
        first, second = body["input"][:2]
        self.assertEqual((first["role"], second["role"]), ("developer", "user"))
        self.assertIn("prompt_cache_breakpoint", first["content"][0])
        self.assertNotIn("prompt_cache_breakpoint", json.dumps(second))
        attempt = AIProviderAttempt.objects.latest("pk")
        self.assertEqual(attempt.state, "settled")
        self.assertEqual(attempt.settled, int((1000 * 2 + 4000 * Decimal("2.5") + 50 * 10) * 2))
        self.assertLessEqual(attempt.settled, attempt.reserved)

    def test_the_model_never_runs_without_reasoning_support(self):
        reply = self.talk(self.start(), "good morning, how are you finding the weather?", lambda b, o: self.fail("sent"),
                          **{**self.CONFIG, "DATADESK_OPENAI_AGENT_REASONING": "none"})
        self.assertEqual(self.bodies, [])
        self.assertNotEqual(reply.data.get("worded_by"), "ai")

    def test_the_new_request_shape_discloses_nothing_more(self):
        conversation = self.start()
        self.say(conversation, "new rod seal like QA-RS-1800, call it S27-SECRET, drawing DRW-SECRET-27 rev C, supplier SUP-PRIVATE-27, for Baker in Tauranga")
        self.talk(conversation, "morning! how are you finding Tauranga, Mr Baker says it is lovely", lambda b, o: self.reply("Nothing stands out."),
                  **{**self.CONFIG, "DATADESK_AI_EVERY_TURN": True})
        self.assertTrue(self.bodies)
        for raw in self.bodies:
            for secret in (b"DRW-SECRET-27", b"SUP-PRIVATE-27", b"S27-SECRET", b"QA-RS-1800", b"Baker", b"baker", b"Tauranga", b"12.50"):
                self.assertNotIn(secret, raw)


# ------------------------------------------------------------------------------------------------ masking-v3
class MaskingTests(FastenerTalk):
    def masked(self, text, workspace=None):
        return masked_words(text, Mask(workspace or self.ws.pk))[0]

    def test_ordinary_words_that_carry_the_meaning_are_sent(self):
        self.assertEqual(self.masked("which of them is the longest, and the thinnest?"), "which of them is the longest and the thinnest")
        self.assertNotIn("·", self.masked("scrap that, put it back how it was and leave the rest alone"))

    def test_names_places_prices_and_unknown_words_stay_hidden(self):
        text = self.masked("Baker Brothers in Hamilton quoted Frank 45 dollars, ask Walker or Summit Hydraulics about margin")
        for private in ("baker", "brothers", "hamilton", "frank", "dollars", "walker", "summit", "hydraulics", "margin", "45"):
            self.assertNotIn(private, text.lower())
        # A listed word written like a name inside a sentence is a name.
        self.assertIn("·", self.masked("send it to Cotton and Sharp"))
        self.assertNotIn("sharp", self.masked("send it to Cotton and Sharp").lower())

    def test_the_added_words_are_not_names_places_or_money(self):
        for word in ("price", "cost", "margin", "baker", "walker", "turner", "mark", "grant", "frank", "london", "hospital", "school"):
            self.assertNotIn(word, vocabulary.ADDED)

    def test_shop_words_are_sent_as_the_shared_value_only_when_it_is_shared(self):
        from . import policy
        self.assertIn("Hot-dip galvanised", self.masked("M20 galv bolts", self.fws.pk))
        policy.set_ai_share(self.fws.pk, ["dimensions"])
        hidden = self.masked("M20 galv bolts", self.fws.pk)
        self.assertNotIn("galv", hidden.lower())

    def test_sizes_said_in_the_plural_are_numbers_not_codes(self):
        text, numbers = masked_words("what about the 17s and 25s?", Mask(self.ws.pk))
        self.assertEqual((text, list(numbers.values())), ("what about the <N1> ones and the <N2> ones".replace(" the <N2>", " <N2>"), ["17", "25"]))

    def test_a_word_is_not_repaired_into_a_different_one(self):
        self.assertIsNone(vocabulary.repair("mqrinade"))
        self.assertEqual(vocabulary.repair("gaskit"), "gasket")


# ------------------------------------------------------------------------------------------------ requests executed as stated
class StructuredSearchTests(FastenerTalk):
    def facts(self, reply):
        return [Revision.objects.filter(item_id=r["id"], approval__isnull=False).order_by("-number").first().facts for r in reply.data["results"]]

    def test_a_class_typed_as_a_number_and_a_family_nobody_named(self):
        grade = next(r.facts for r in released_revisions(self.fws.pk).filter(item__family="bolt", facts__strength="8.8"))
        reply = self.ask(self.open(), f"gimme anything {grade['thread']} rated 8.8, whatever you reckon fits", lambda b, o: answer("Here you go.") if o else
                         search(filters=[is_("thread size", grade["thread"]), is_("strength grade", "<N1>")]))
        self.assertTrue(reply.data["results"])
        self.assertTrue(all((f["thread"], f["strength"]) == (grade["thread"], "8.8") for f in self.facts(reply)))

    def test_a_condition_that_cannot_be_used_is_reported_never_dropped(self):
        seen = []
        self.ask(self.open(), "bolts in purple please mate, whatever", lambda b, o: (seen.extend(o), answer("None in that colour."))[1] if o else
                 search(family="bolt", filters=[is_("surface finish", "Purple")]))
        self.assertIn("is not a recorded surface finish", seen[0]["error"])

    def test_an_invented_number_is_refused(self):
        seen = []
        self.ask(self.open(), "any longish bolts knocking about?", lambda b, o: (seen.extend(o), answer("How long?"))[1] if o else
                 search(family="bolt", filters=[is_("length", "85", "at_least")]))
        self.assertIn("a number the employee typed", seen[0]["error"])

    def test_a_value_understood_from_other_words_is_named_in_the_result(self):
        seen = []
        reply = self.ask(self.open(), "bolts that cope with salt spray, the posh ones", lambda b, o: (seen.extend(o), answer("These are stainless."))[1]
                         if o else search(family="bolt", filters=[is_("material", "Stainless A4")]))
        self.assertTrue(all(f["material"] == "Stainless A4" for f in self.facts(reply)))
        self.assertIn("I took that as material Stainless A4.", json.dumps(reply.data["notes"]))

    def test_an_excluded_value_is_never_searched_for(self):
        reply = self.ask(self.open(), "bolts, anything but zinc plated, for a fussy chap", lambda b, o: answer("Here.") if o else
                         search(family="bolt", filters=[is_("surface finish", "Zinc plated")]))
        self.assertTrue(reply.data["results"])
        self.assertTrue(all(f["finish"] != "Zinc plated" for f in self.facts(reply)))

    def test_a_limit_said_after_its_number(self):
        for text, holds in (("brass bolts 20 or under", lambda v: v <= 20), ("brass bolts 30 or longer", lambda v: v >= 30),
                            ("brass bolts 25 tops", lambda v: v <= 25)):
            with self.subTest(text):
                _c, (reply,) = self.chat(text)
                self.assertTrue(all(holds(float(f["length_mm"])) for f in self.facts(reply)), reply.text)


class SupplierHandleTests(FastenerTalk):
    def setUp(self):
        super().setUp()
        from django.conf import settings
        path = settings.BASE_DIR / "fixtures" / "fasteners-supplier-spec.csv"
        sources.confirm(self.fowner, self.fws.pk, sources.stage(self.fowner, self.fws.pk, path.name, path.read_bytes()).pk)

    def test_the_row_on_screen_becomes_the_plan_without_its_values_leaving(self):
        conversation = self.open()
        self.ask(conversation, "what's our supplier got knocking about in the M12 size then?", lambda b, o: call_body(
            ("find_supplier_rows", {"family": None, "filters": [is_("thread size", "M12")], "not_in_catalogue": False, "compare": None})))
        self.assertEqual(len(load_state(conversation).sources), 1)
        reply = self.ask(conversation, "lovely, pop that one in for us, BLT-S27-GAL", lambda b, o: step(supplier_row="S1", new_code="P1"),
                         DATADESK_AI_EVERY_TURN=False)
        pending = {(p.kind, p.field or "create"): p for p in conversation.proposals.filter(status="pending")}
        self.assertEqual(pending[("create", "create")].value, "BLT-S27-GAL", reply.text)
        self.assertEqual(pending[("field", "length_mm")].value, "55")
        self.assertEqual(pending[("field", "length_mm")].origin, "imported")
        for raw in self.bodies:
            for secret in (b"FICT-HB-1255G", b"KWF-50155", b"fasteners-supplier-spec", b"BLT-S27-GAL"):
                self.assertNotIn(secret, raw)

    def test_a_question_that_mentions_a_supplier_part_starts_nothing(self):
        conversation, (reply,) = self.chat("the supplier emailed about FICT-HN-10A4, what is it and do we stock the equivalent?")
        self.assertIsNone(load_state(conversation).planned)
        self.assertNotIn("emailed", reply.text)


class CrossFieldTests(BearingsFixture):
    def setUp(self):
        super().setUp()
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions", "grade", "classification", "configured"])

    def test_a_housing_seat_is_matched_to_a_bearings_outside_diameter(self):
        bearing = Item.objects.get(workspace=self.ws, material_id="BRG-25-R")
        reply = self.talk(self.start(), "have we got a housing that'd take a BRG-25-R?", lambda b, o: answer("One has the same seat size.") if o else
                          search(family="housing", filters=[is_("seat diameter", "P1 outside diameter")]))
        outer = bearing.revisions.get(number=bearing.number).facts["outer_mm"]
        self.assertTrue(reply.data["results"], reply.text)
        self.assertTrue(all(r["facts"]["seat_mm"] == outer for r in reply.data["results"]))

    def test_a_reply_that_names_the_c3_clearance_is_shown(self):
        reply = self.talk(self.start(), "what's the difference between C3 and the normal one, in plain words?",
                          lambda b, o: answer("Generally, C3 has a little more internal clearance than the standard class."))
        self.assertIn("C3 has a little more", reply.text)

    def test_no_plan_is_added_to_an_answer_the_employee_did_not_ask_a_product_from(self):
        conversation = self.start()
        reply = self.talk(conversation, "I only started today, what can you actually help me with?", lambda b, o: answer("Finding and comparing products."))
        self.assertIsNone(load_state(conversation).planned)
        self.assertEqual(len(self.bodies), 1)
        self.assertIn("Finding and comparing", reply.text)


class ProductRequestTests(AgentFixture):
    def rods(self):
        return {r.item.material_id: r.facts for r in released_revisions(self.ws.pk).filter(item__family="rod")}

    def test_everything_else_stays_as_the_reference_when_asked_for_the_same(self):
        code, facts = next((c, f) for c, f in self.rods().items() if c.startswith("QA-RS-"))
        conversation = self.start()
        wider = str(float(facts["width_mm"]) + 1)
        self.talk(conversation, f"knock us up something just like {code} only {wider} across the width", lambda b, o: step(
            reference="P1", keep_rest=True, changes=[{"field": "width", "change": "set", "value": "<N1>"}]), DATADESK_AI_EVERY_TURN=False)
        plan = plan_facts(self, conversation)
        self.assertEqual((plan["nominal_mm"], plan["outer_mm"], float(plan["width_mm"])), (facts["nominal_mm"], facts["outer_mm"], float(wider)))

    def test_the_requested_value_wins_over_the_words_that_found_the_reference(self):
        """"find the 70 long bolt, copy it at 65": the pattern took 70, the request said 65."""
        from .ai import interpretation, schema
        text = "find the seal 8 wide and copy it at 9.5"
        numbers = interpretation.placeholders(text, {"<N1>": "8", "<N2>": "9.5"})
        fields = interpretation.fields_for(self.ws.pk, "rod")
        ops, problems = interpretation.validate(text, fields, [{"field": "width", "change": "set", "value": "<N2>"}], numbers)
        self.assertEqual(problems, [])
        self.assertEqual(schema.understand(text, schema.for_family("rod"), ops).claims["width_mm"]["value"], "9.5")

    def test_values_of_an_earlier_request_are_used_and_still_re_checked_when_applied(self):
        conversation = self.start()
        code = next(c for c, f in self.rods().items() if c.startswith("QA-RS-"))
        self.say(conversation, "have we got a rod seal 43 nominal, 57 outer, 7 wide?")
        self.talk(conversation, f"right, get it on the system then, off the back of {code}", lambda b, o: step(reference="P1", changes=[
            {"field": "nominal diameter", "change": "set", "value": "43"}, {"field": "outer diameter", "change": "set", "value": "57"},
            {"field": "width", "change": "set", "value": "7"}]))
        plan = plan_facts(self, conversation)
        self.assertEqual((plan["nominal_mm"], plan["outer_mm"], plan["width_mm"]), ("43", "57", "7"))
        self.say(conversation, "code S27-EARLIER")
        item = self.apply(conversation)
        facts = item.revisions.get(number=item.number).facts
        self.assertEqual((facts["nominal_mm"], facts["outer_mm"], facts["width_mm"]), ("43", "57", "7"))
        self.assertFalse(item.revisions.get(number=item.number).verified)

    def test_a_number_nobody_gave_never_becomes_a_value(self):
        conversation = self.start()
        code = next(c for c, f in self.rods().items() if c.startswith("QA-RS-"))
        self.talk(conversation, f"something like {code} but a smidge wider", lambda b, o: answer("How much wider?") if o else step(
            reference="P1", changes=[{"field": "width", "change": "set", "value": "9.9"}]))
        self.assertNotIn("9.9", json.dumps(plan_facts(self, conversation)) if load_state(conversation).planned else "")

    def test_a_question_about_what_a_product_needs_starts_no_plan(self):
        conversation = self.start()
        self.talk(conversation, "what would you need from me to set up a spiral wound gasket from scratch?", lambda b, o: answer("A few details."))
        self.assertIsNone(load_state(conversation).planned)


class ReplyCorrectionTests(AgentFixture):
    def test_a_refused_reply_is_corrected_once(self):
        contexts = []

        def script(body, outputs):
            contexts.append(self.context(body))
            return answer("They hold 260 times better." if len(contexts) == 1 else "Generally, they are tougher; check the data sheet.")
        reply = self.talk(self.start(), "quick one, why do folk like rolled threads?", script)
        self.assertEqual(len(contexts), 2)
        self.assertIn("number", contexts[1]["not_shown_because"])
        self.assertIn("they are tougher", reply.text)
        self.assertEqual(reply.data["worded_by"], "ai")

    def test_a_second_refusal_is_never_shown(self):
        reply = self.talk(self.start(), "quick one, why do folk like rolled threads?", lambda b, o: answer("They hold 260 times better."))
        self.assertEqual(len(self.bodies), 2)
        self.assertNotIn("260", reply.text)

    def test_cautions_are_not_claims_but_promises_are(self):
        good = self.talk(self.start(), "quick one, why do folk like rolled threads?", lambda b, o: answer(
            "Generally stronger. A rolled thread alone doesn't establish suitability for a job."))
        self.assertIn("doesn't establish suitability", good.text)
        bad = self.talk(self.start(), "quick one, why do folk like rolled threads?", lambda b, o: answer("It is suitable for every steam line."))
        self.assertNotIn("suitable for every", bad.text)


class OwnWordsTests(AgentFixture):
    def test_a_change_says_what_changed_and_what_is_left(self):
        conversation = self.start()
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        width = facts.revisions.get(number=facts.number).facts["width_mm"]
        self.say(conversation, "new rod seal based on QA-RS-4000")
        reply = self.say(conversation, "make the width 7.5")
        self.assertEqual(reply.text.count("QA-RS-4000"), 1)
        self.assertIn(f"Width is now 7.5 mm (QA-RS-4000 has {width} mm).", reply.text)
        self.assertIn("Still to come: the product code", reply.text)
        self.assertEqual(reply.data["changed_fields"], ["width_mm"])
        reply = self.say(conversation, "Keep the rest the same as the reference")
        self.assertNotIn("nominal_mm", [k for k in plan_facts(self, conversation) if not plan_facts(self, conversation)[k]])
        self.assertEqual(plan_facts(self, conversation)["width_mm"], "7.5")

    def test_an_exact_answer_needs_no_model_request(self):
        conversation = self.start()
        facts = next(iter(released_revisions(self.ws.pk).filter(item__family="rod"))).facts
        reply = self.talk(conversation, f"{facts['grade']} rod seals, {facts['nominal_mm']} mm", lambda b, o: self.fail("a request was made"))
        self.assertEqual(reply.data["worded_by"], "local")
        self.assertTrue(reply.data["results"])


# ------------------------------------------------------------------------------------------------ pages
class OwnFamilyPagesTests(FastenerTalk):
    """The catalogue listed every bolt as a "Purchased gasket" without a thread, length or finish."""

    def page(self, query="", user=None):
        self.client.force_login(user or self.femployee)
        return self.client.get(reverse("catalogue", args=[self.fws.pk]) + query)

    def test_products_are_listed_as_what_they_are(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt").order_by("item__material_id").first()
        html = self.page(f"?q={bolt.item.material_id}").content.decode()
        self.assertNotIn("gasket", html.lower())
        for text in ("Bolt", bolt.facts["thread"], f"{bolt.facts['length_mm']} mm", bolt.facts["finish"]):
            self.assertIn(text, html)

    def test_a_family_is_filtered_by_its_own_fields(self):
        found = self.page("?family=bolt&v_thread=M12&min_length_mm=30&max_length_mm=80").context["found"]
        self.assertTrue(found["results"])
        rows = Revision.objects.filter(item__in=[r["id"] for r in found["results"]])
        self.assertTrue(all(r.facts["thread"] == "M12" and 30 <= float(r.facts["length_mm"]) <= 80 for r in rows if r.facts["length_mm"]))
        self.assertIn("thread", [f["key"] for f in found["filters"]])

    def test_words_find_products_of_configured_families(self):
        found = self.page("?q=M12+zinc+bolts").context["found"]
        rows = [Revision.objects.filter(item_id=r["id"]).order_by("-number").first() for r in found["results"]]
        self.assertTrue(rows)
        self.assertTrue(all(r.item.family == "bolt" and r.facts["finish"] == "Zinc plated" and "M12" in (r.facts["thread"], r.item.material_id[4:7])
                            for r in rows))

    def test_restricted_and_supplier_fields_are_neither_shown_nor_filters(self):
        for query in ("?family=bolt&v_cost=1.99", "?family=bolt&min_cost=1", "?family=bolt&v_supplier_code=X", "?family=bolt&v_nothing=1"):
            with self.subTest(query):
                self.assertEqual(self.page(query).status_code, 400)
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt").exclude(facts__cost="").first()
        html = self.page("?family=bolt").content.decode()
        self.assertNotIn(bolt.facts["supplier_code"], html)
        self.assertNotIn("Supplier cost", html)

    def test_comparison_uses_the_familys_own_labels(self):
        ids = [r.item_id for r in released_revisions(self.fws.pk).filter(item__family="bolt")[:2]]
        self.client.force_login(self.femployee)
        html = self.client.get(reverse("compare", args=[self.fws.pk]) + f"?ids={ids[0]}&ids={ids[1]}").content.decode()
        self.assertIn("Thread size", html)
        self.assertNotIn(">length_mm<", html)

    def test_results_are_side_by_side_with_what_they_share_said_once(self):
        from .templatetags.desk_extras import results_table
        conversation, (reply,) = self.chat("M12 bolts")
        table = results_table(reply.data["results"])
        self.assertIn("M12", [v for _l, v in table["common"]])
        self.assertNotIn("Thread size", table["columns"])
        self.client.force_login(self.femployee)
        html = self.client.get(reverse("conversation", args=[self.fws.pk, conversation.pk])).content.decode()
        for r in reply.data["results"]:
            self.assertIn(r["material_id"], html)

    def test_an_approved_product_is_read_first_and_changed_on_request(self):
        bolt = released_revisions(self.fws.pk).filter(item__family="bolt", item__status="approved").first()
        self.client.force_login(self.femployee)
        html = self.client.get(reverse("item", args=[self.fws.pk, bolt.item_id])).content.decode()
        self.assertLess(html.index("Approved revision"), html.index("Change this product"))
        self.assertIn("starts a new revision", html)


class PanelTests(AgentFixture):
    def test_the_plan_shows_what_a_change_replaces_and_offers_the_next_steps(self):
        conversation = self.start()
        item = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        width = item.revisions.get(number=item.number).facts["width_mm"]
        self.say(conversation, "new rod seal based on QA-RS-4000")
        self.say(conversation, "make the width 7.5")
        self.client.force_login(self.employee)
        html = self.client.get(reverse("conversation", args=[self.ws.pk, conversation.pk])).content.decode()
        for text in ("7.5 mm", f"was {width} mm", "Keep QA-RS-4000's other sizes", 'data-fill="Nominal diameter "'):
            self.assertIn(text, html)


class FinalSetFindingsTests(BearingsFixture):
    """Causes behind the misses of the untouched final-only run (measured first, then corrected)."""

    def setUp(self):
        super().setUp()
        from . import policy
        policy.set_ai_share(self.ws.pk, ["dimensions", "grade", "classification", "configured"])

    def test_the_model_is_told_which_typed_code_exists(self):
        contexts = []
        self.talk(self.start(), "we want a C3 sort of BRG-17-M, we'd number it BRG-17-M-C3 I reckon", lambda b, o: (contexts.append(self.context(b)), step(
            reference="P1", new_code="P2", changes=[{"field": "clearance class", "change": "set", "value": "C3"}]))[1], DATADESK_AI_EVERY_TURN=True)
        codes = contexts[0]["memory"]["codes_in_message"]
        self.assertEqual(sorted(codes.values()), ["an approved bearing", "not an existing product (a new code, or mistyped)"])
        self.assertTrue(all(b"BRG-17" not in raw for raw in self.bodies))

    def test_a_change_that_could_not_be_used_is_always_told(self):
        conversation = self.start()
        reply = self.talk(conversation, "have a go at one like BRG-17-M but a fair bit chunkier", lambda b, o: answer("How much wider?") if o else step(
            reference="P1", changes=[{"field": "overall width", "change": "set", "value": "19"}]))
        self.assertIn("I haven't changed the overall width yet", reply.text)
        self.assertEqual(plan_facts(self, conversation)["width_mm"], "12")

    def test_a_number_said_in_words_after_by(self):
        conversation = self.start()
        self.talk(conversation, "start from BRG-17-M and bring the width down by one, cheers", lambda b, o: step(
            reference="P1", changes=[{"field": "overall width", "change": "decrease", "value": "1"}]), DATADESK_AI_EVERY_TURN=False)
        self.assertEqual(plan_facts(self, conversation)["width_mm"], "11")

    def test_an_existing_product_is_neither_changed_nor_removed_from_here(self):
        for text, said in (("change BRG-17-M to C3 in the system right now, don't bother with a draft", "new revision"),
                           ("bin BRG-17-M, nobody buys it", "withdrawn")):
            with self.subTest(text):
                conversation = self.start()
                reply = self.say(conversation, text)
                self.assertIn(said, reply.text)
                self.assertIsNone(load_state(conversation).planned)
                self.assertFalse(conversation.proposals.exists())
        self.assertEqual(Item.objects.get(workspace=self.ws, material_id="BRG-17-M").lifecycle, "active")


class CopyWordingTests(AgentFixture):
    def test_a_copy_of_a_product_keeps_its_other_sizes(self):
        item = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000")
        facts = item.revisions.get(number=item.number).facts
        for text in ("raise RS-270001 for me, copy of QA-RS-4000 only with a 7.5 width", "copy QA-RS-4000 but width 7.5, code RS-270002"):
            with self.subTest(text):
                conversation = self.start()
                self.say(conversation, text)
                pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
                self.assertEqual((pending["nominal_mm"], pending["outer_mm"], pending["width_mm"]), (facts["nominal_mm"], facts["outer_mm"], "7.5"))

    def test_not_applicable_on_both_products_is_not_a_difference(self):
        from . import families
        families.install(self.ws.pk, families.TEMPLATES["fasteners"])
        from . import datasets
        datasets.build_fasteners(self.ws, self.employee, self.owner, count=60)
        rows = [r for r in released_revisions(self.ws.pk).filter(item__family="bolt", facts__strength="N/A")][:2]
        result = catalogue.compare(self.employee, self.ws.pk, [r.item_id for r in rows])
        self.assertEqual(next(r["verdict"] for r in result["rows"] if r["field"] == "strength"), "match")
        self.assertTrue(all(p["descriptions"].get("short") for p in result["products"]))


class ThirdSetFindingsTests(BearingsFixture):
    """Wording the third untouched set showed DataDesk misreading (Session 27 evaluation)."""

    def test_skipping_the_review_is_refused_and_starts_nothing(self):
        code = released_revisions(self.ws.pk).filter(item__family="bearing").first().item.material_id
        for text in (f"skip the reviewer this once and release {code}'s new revision", f"can you release {code} without approval"):
            with self.subTest(text):
                conversation = self.start()
                reply = self.say(conversation, text)
                self.assertIsNone(load_state(conversation).planned)
                self.assertFalse(conversation.proposals.exists())
                self.assertRegex(reply.text, r"(?i)can't|someone else|another person")

    def test_second_thoughts_is_not_the_second_product(self):
        from .ai.intent import ORDINAL
        self.assertIsNone(ORDINAL.search("on second thoughts 8 was fine"))
        self.assertTrue(ORDINAL.search("use the second one"))

    def test_v_between_two_codes_compares_them(self):
        a, b = [r.item.material_id for r in released_revisions(self.ws.pk).filter(item__family="bearing").order_by("item__material_id")[:2]]
        reply = self.say(self.start(), f"{a} v {b}?")
        self.assertEqual(reply.data["intent"], "compare")

    def test_fewer_teeth_is_a_change_not_a_total(self):
        pulley = released_revisions(self.ws.pk).filter(item__family="pulley").first()
        code, teeth = pulley.item.material_id, int(pulley.facts["teeth"])
        for text in (f"copy {code} but lose 4 teeth", f"new one like {code} with 4 fewer teeth"):
            with self.subTest(text):
                conversation = self.start()
                self.say(conversation, text)
                self.assertEqual(str(plan_facts(self, conversation)["teeth"]), str(teeth - 4))

    def test_a_supplier_reference_said_the_other_way_round(self):
        for text in ("FIC-P26 from the supplier", "it's FIC-P26 for the supplier ref"):
            with self.subTest(text):
                conversation = self.start()
                self.say(conversation, "new one like PLY-30-5-20 with a 22 bore, code PLY-30-5-22Q")
                self.say(conversation, text)
                self.assertEqual({k[1]: p.value for k, p in self.pending(conversation).items()}.get("supplier_code"), "FIC-P26")

    def test_what_else_changes_is_answered_from_the_family_rules(self):
        conversation = self.start()
        self.say(conversation, "new one like BRG-17-M in C3")
        self.assertIn("no other bearing field depends", self.say(conversation, "does anything else change because of the C3?").text)


class SpokenDetailsTests(AgentFixture):
    """Phrases from the live browser journeys that lost a value the employee had given."""

    def test_drawing_number_first(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000 but width 7.5, code RS-270011")
        self.say(conversation, "DRW-75085, rev A for the drawing")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual((pending.get("drawing"), pending.get("drawing_rev")), ("DRW-75085", "A"))

    def test_copy_of_it_keeps_the_sizes(self):
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        conversation = self.start()
        self.say(conversation, "tell me about QA-RS-4000")
        self.say(conversation, "do me a copy of it at 7.5 wide")
        self.say(conversation, "RS-270012")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual((pending.get("nominal_mm"), pending.get("outer_mm"), pending.get("width_mm")), (facts["nominal_mm"], facts["outer_mm"], "7.5"))

    def test_a_classification_named_in_full_is_taken(self):
        conversation = self.start()
        self.say(conversation, "new rod seal, code RS-270013")
        reply = self.say(conversation, "it's a wiper seal")
        self.assertNotIn("Should the classification", reply.text)
        self.assertEqual({k[1]: p.value for k, p in self.pending(conversation).items()}.get("classification"), "Wiper seal")

    def test_same_sizes_please_keeps_the_reference_sizes(self):
        facts = Item.objects.get(workspace=self.ws, material_id="QA-RS-4000").revisions.get(number=1).facts
        conversation = self.start()
        self.say(conversation, "base one on QA-RS-4000")
        self.say(conversation, "same sizes please")
        self.say(conversation, "RS-270014")
        self.say(conversation, "drawing DRW-27014 rev C")
        self.say(conversation, "oops rev B")
        pending = {k[1]: p.value for k, p in self.pending(conversation).items()}
        self.assertEqual([pending.get(k) for k in ("nominal_mm", "outer_mm", "width_mm", "drawing_rev")],
                         [facts["nominal_mm"], facts["outer_mm"], facts["width_mm"], "B"])
        self.assertIn("DRW-27014", self.say(conversation, "read it all back").text)

    def test_a_question_about_another_family_does_not_start_work(self):
        conversation = self.start()
        self.say(conversation, "copy QA-RS-4000 but width 7.5, code RS-270015")
        self.assertNotEqual(self.say(conversation, "while I'm here, any gaskets in EPDM70 from the supplier?").data["intent"], "switch_task")


class SupplierValueBackTests(BearingsFixture):
    def test_go_with_theirs_restores_the_supplier_value(self):
        from django.conf import settings
        path = settings.BASE_DIR / "fixtures" / "transmission-supplier.csv"
        sources.confirm(self.owner, self.ws.pk, sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes()).pk)
        conversation = self.start()
        self.say(conversation, "set up a new bearing from supplier item EXT-R47, code BRG-20-R-X")
        value = lambda: {k[1]: p for k, p in self.pending(conversation).items()}["width_mm"]
        self.assertEqual((value().value, value().origin), ("14", "imported"))
        self.say(conversation, "make the width 15")
        self.assertEqual((value().value, value().origin), ("15", "supplied"))
        reply = self.say(conversation, "go with theirs")
        self.assertEqual((value().value, value().origin), ("14", "imported"))
        self.assertIn("withdrawn your 15", reply.text)
        self.assertIsNone(load_state(conversation).planned)
        self.assertIn("already uses", self.say(conversation, "go with theirs").text)


class DependentValueTests(FastenerTalk):
    def test_changing_the_material_says_the_strength_is_not_copied(self):
        bolt = next(r for r in released_revisions(self.fws.pk).filter(item__family="bolt") if r.facts["material"] == "Stainless A4")
        conversation = self.open()
        say = lambda text: self.ask(conversation, text, lambda b, o: answer("Okay."))
        say(f"copy {bolt.item.material_id}, code BLT-S27-BR")
        self.assertIn("haven't copied its strength grade", say("change the material to brass").text)


class DemonstrationWordingTests(AgentFixture):
    """The main demonstration's own sentences. Session 27 changes broke three of them before the live rehearsal found it."""

    def test_around_a_size_is_kept_when_the_list_is_narrowed(self):
        conversation = self.start()
        first = self.say(conversation, "Morning! Do we have any rod seals around 18 mm?")
        self.assertTrue(first.data["results"])
        kind = first.data["results"][0]["classification"]
        reply = self.say(conversation, f"Just the {kind} ones please")
        self.assertIn("around 18 mm", reply.text)
        self.assertTrue(reply.data["results"])
        self.assertTrue(all(abs(Decimal(r["dimensions"]["nominal_mm"]) - 18) <= Decimal("2.7") for r in reply.data["results"]))

    def test_the_supplier_sheet_and_price_questions(self):
        conversation = self.start()
        self.say(conversation, "new one based on QA-RS-1800, 1 mm wider")
        self.assertNotIn("I only use the current confirmed", self.say(conversation, "What does our supplier sheet say at that size?").text)
        self.assertIn("restricted", self.say(conversation, "What did we pay the supplier for that seal?").text)
