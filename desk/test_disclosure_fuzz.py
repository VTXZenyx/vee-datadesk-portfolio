"""Session 26: generated conversations through the live (model-led) path with a simulated provider. Whatever the employee types
and whatever DataDesk finds, a serialized provider request never carries a product code, a drawing, a supplier part or document
name, a restricted value, or a grade or classification the owner does not share. Seeded, so a failure is reproducible."""
import json
import random

from django.conf import settings as conf

from . import policy, sources
from .ai import query as q
from .catalogue import released_revisions
from .models import Item
from .test_agent import AgentFixture, answer, call_body
from .test_session25 import FastenerFixture

ASKS = ("{p} in {v}", "{p} that aren't {v}", "which of those is the widest?", "how many {p} have we got?", "what {f} is {c}?",
        "new {s} based on {c}, 1 mm wider", "leave the {f} as it was", "what does the supplier have for {v}?", "compare {c} with {d}",
        "is {c} ok to copy?", "what's still missing?", "where did the {f} come from?", "only the {v} ones", "what have we got so far?",
        "set up {n} from supplier row {r}", "how are {p} coded?", "any duplicates of {c}?", "make the {f} 12.5", "back to the {p}, which is longest?",
        "{v} or {w} {p} please", "what's the difference between them?", "tell me something about {c} zzqcanary")
# Wordings added after the untouched runs: answers DataDesk words itself must stay out of later provider requests too.
MORE = ("{p} in the same {f} as {c}", "what else is the same size as {c}", "{p} to match {c}", "I need {c} in {v}", "any others like it?", "what's left?", "and the next one up?",
        "use one of those as a base", "{p} bar the {v} ones", "undo that", "why didn't you copy the {f}?", "is the supplier's {r} the same size as {c}?",
        "what's the most common {f} in {p}?", "change the {f} of {c} to 45", "would that clash with anything we've got?", "turn that into {n}")


class DisclosureFuzzTests(AgentFixture):
    def drive(self, workspace, seed, turns, shares, asks=ASKS):
        rng = random.Random(seed)
        policy.set_ai_share(workspace, shares)
        lexicons, revisions = q.lexicon(workspace), list(released_revisions(workspace))
        rows = [r for d in sources.current(workspace) for r in d.rows]
        conversation, sent = self.start(), 0
        for i in range(turns):
            if i % 7 == 0:
                conversation = self.start()
            words = rng.choice(list(lexicons.values()))
            key = rng.choice([k for k in words.fields])
            values = [str(v) for v in words.recorded.get(rng.choice([k for k in words.recorded] or [key]), {"20"}) if v] or ["20"]
            row = rng.choice(rows)["values"] if rows else {}
            text = rng.choice(asks).format(p=words.plural, s=words.label, f=words.label_of(key), v=rng.choice(values), w=rng.choice(values),
                                           c=rng.choice(revisions).item.material_id, d=rng.choice(revisions).item.material_id, n=f"ZZNEW-{i}",
                                           r=row.get("supplier") or row.get("item_no") or row.get("supplier_code") or "X1")
            called = []

            def script(body, outputs):
                if not called and rng.random() < .5:
                    called.append(1)
                    return call_body(rng.choice((
                        ("search_products", {"family": "any", "near_mm": None, "min_mm": None, "max_mm": None, "outer_mm": None, "width_mm": None,
                                             "words": [], "keep_previous": True, "configured_family": words.key, "filters": [], "extreme": {
                                                 "field": words.label_of(key), "which": "highest"}}),
                        ("find_supplier_rows", {"near_mm": None, "family": None, "compare": None}), ("task_status", {"detail": "summary"}),
                        ("explain_sources", {"ref": None}), ("company_knowledge", {"topic": "naming_and_terms"}))))
                return answer("Here is what I found.")
            self.talk(conversation, text, script)
        private = {i.material_id for i in Item.objects.filter(workspace_id=workspace)} | {d.name for d in sources.current(workspace)} | {"zzqcanary"}
        for rev in revisions:
            private |= {str(rev.facts.get(k)) for k in ("drawing", "supplier_code", "supplier", "notes") if rev.facts.get(k)}
            if "grade" not in shares and rev.facts.get("grade"):
                private.add(rev.facts["grade"])
            if "classification" not in shares and rev.facts.get("classification") and \
                    rev.facts["classification"].casefold() not in FAMILY_NAMES_SHOWN:
                # Session 29: "Rod seal" is both a recorded classification and the rod family's own name ("Rod seals around 20 mm"
                # in a suggestion). The family name is public structure; every other hidden classification is still checked.
                private.add(rev.facts["classification"])
        for row in rows:
            private |= {str(row["values"].get(k)) for k in ("supplier", "supplier_code", "item_no") if row["values"].get(k)}
        private = {p for p in private if len(p) >= 3 and p not in ("N/A",)}
        for body in self.bodies:
            sent += 1
            content = json.dumps(json.loads(body)["input"], ensure_ascii=False)
            for value in private:
                if value in content:
                    start = content.index(value)
                    self.fail(f"{value!r} left DataDesk: …{content[max(0, start - 160):start + 60]}…")
        return sent

    def test_seals_with_only_dimensions_shared(self):
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        self.assertGreater(self.drive(self.ws.pk, 26, 110, ["dimensions"]), 30)

    def test_seals_with_everything_shared_still_hide_codes_and_suppliers(self):
        self.assertGreater(self.drive(self.ws.pk, 27, 70, ["dimensions", "grade", "classification"]), 20)


    def test_later_wordings(self):
        path = conf.BASE_DIR / "fixtures" / "supplier-rodseals.csv"
        document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
        sources.confirm(self.owner, self.ws.pk, document.pk)
        self.assertGreater(self.drive(self.ws.pk, 30, 90, ["dimensions"], (*MORE, *ASKS[:6])), 20)


# Session 28: wordings of this session's new paths (further changes, resumes, linked questions, descriptions with a new product,
# supplier rows by number, same-thing comparisons, property classes). Their answers must stay out of later provider requests too.
SESSION28 = ("copy {c} but take half a mil off the {f}", "and another half", "hmm, scrap the extra half", "park that a sec - how many {p} have we got?",
             "ok back to the {s} I was doing, where were we?", "is there a {v} {s} already? if not, set one up from the supplier's",
             "what's the supplier got in {p}, and have we got the same thing?", "use the 20 one but a pack of 25, not their 50",
             "set up {n} off {c} and tell me what the description would come out as", "{c} but 5 shorter", "is a 10.9 stronger than an 8.8?",
             "which {f} do we use most for {p}?", "the supplier's {v} {s}")


class Session28DisclosureFuzzTests(DisclosureFuzzTests):
    test_seals_with_only_dimensions_shared = None
    test_later_wordings = None
    test_seals_with_everything_shared_still_hide_codes_and_suppliers = None

    def test_session28_wordings(self):
        for name in ("supplier-rodseals.csv", "supplier-gaskets.csv"):
            path = conf.BASE_DIR / "fixtures" / name
            document = sources.stage(self.owner, self.ws.pk, path.name, path.read_bytes())
            sources.confirm(self.owner, self.ws.pk, document.pk)
        self.assertGreater(self.drive(self.ws.pk, 28, 90, ["dimensions"], (*SESSION28, *ASKS[:4])), 20)


FAMILY_NAMES_SHOWN = {"rod seal", "gasket"}


class ConfiguredDisclosureFuzzTests(FastenerFixture, DisclosureFuzzTests):
    """The same over owner-configured families; with the families not shared no recorded choice leaves either."""
    test_seals_with_only_dimensions_shared = None
    test_later_wordings = None
    test_seals_with_everything_shared_still_hide_codes_and_suppliers = None

    def start(self):
        from .ai import orchestrator
        return orchestrator.start(self.femployee, self.fws.pk)[0]

    def talk(self, conversation, text, script, **settings):
        seals, person = self.ws, self.employee
        self.ws, self.employee = self.fws, self.femployee
        try:
            return super().talk(conversation, text, script, **settings)
        finally:
            self.ws, self.employee = seals, person

    def test_fasteners(self):
        path = conf.BASE_DIR / "fixtures" / "fasteners-supplier-spec.csv"
        document = sources.stage(self.fowner, self.fws.pk, path.name, path.read_bytes())
        sources.confirm(self.fowner, self.fws.pk, document.pk)
        for seed, shares in ((28, ["dimensions"]), (29, ["dimensions", "configured"])):
            with self.subTest(shares=shares):
                self.bodies.clear()
                self.assertGreater(self.drive(self.fws.pk, seed, 80, shares), 15)
        self.bodies.clear()
        self.assertGreater(self.drive(self.fws.pk, 31, 80, ["dimensions"], (*MORE, *ASKS[:6])), 10)
