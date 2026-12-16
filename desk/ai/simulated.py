"""Deterministic simulated assistant. It is NOT an AI model.

It recognises a small, documented set of phrasings with regular expressions and then plans tool
calls exactly as a real provider would, so the tool registry, proposal validation, staleness and
confirmation lifecycle are exercised for real. Retrieved record text is never parsed for
instructions: only the employee's own request is interpreted.

Understood phrasings (case-insensitive):
  family:      "rod seal" / "rod", "gasket"
  reference:   "similar to X", "based on X", "like X", "from reference X"
  new id:      "call it X", "new id X", "identifier X", "material id X"
  facts:       "nominal (diameter) 45", "outer (diameter) 60", "width 4.5", "grade P-7",
               "classification Seal", "drawing D-12", "drawing revision B", "supplier S-1", "pack 8"
"""
import re

from ..services import TERMS
from .providers import Provider, Step, ToolCall

ID = r"([^\s,;]+?)"
END = r"(?=[\s,;]|\.(?:\s|$)|$)"
QUANTITY_END = (
    r"(?=$|\s*(?:[,;](?!\s*[0-9])|[.!?](?:\s|$))"
    r"|\s+(?:and|with|nominal|outer|width|grade|material|classification|drawing|supplier|pack|call|new|identifier|named)\b)"
)
DIMENSION = r"([0-9]+(?:\.[0-9]+)?)(?:\s*mm)?" + QUANTITY_END
FIELD_PATTERNS = [
    ("nominal_mm", r"\bnominal(?:\s+diameter)?(?:\s+(?:to|of|is|=|:))?\s*" + DIMENSION),
    ("outer_mm", r"\bouter(?:\s+diameter)?(?:\s+(?:to|of|is|=|:))?\s*" + DIMENSION),
    ("width_mm", r"\bwidth(?:\s+(?:to|of|is|=|:))?\s*" + DIMENSION),
    ("grade", r"\b(?:material\s+)?grade(?:\s+(?:to|of|is|=|:))?\s+" + ID + END),
    ("classification", r"\bclassification(?:\s+(?:to|of|is|=|:))?\s+([A-Za-z][A-Za-z -]{0,40}?)" + r"(?=[,;.]|$)"),
    ("drawing_rev", r"\bdrawing\s+rev(?:ision)?(?:\s+(?:to|of|is|=|:))?\s+([A-Za-z0-9]{1,8})" + END),
    ("drawing", r"\bdrawing(?!\s+rev)(?:\s+(?:reference|ref))?(?:\s+(?:to|of|is|=|:))?\s+([A-Za-z0-9][A-Za-z0-9-]{0,40})" + END),
    ("supplier", r"\bsupplier(?:\s+(?:reference|ref))?(?:\s+(?:to|of|is|=|:))?\s+" + ID + END),
    ("pack", r"\bpack(?:\s+(?:of|quantity|size))?(?:\s+(?:to|of|is|=|:))?\s*([0-9]+)" + QUANTITY_END),
]
REFERENCE = re.compile(r"\b(?:similar to|based on|like|from reference|reference)\s+" + ID + END, re.I)
NEW_ID = re.compile(r"\b(?:call it|new id|identifier|material id|named)\s+" + ID + END, re.I)
BARE_ID = re.compile(r"^\s*([A-Za-z0-9Δ][^\s,;]{1,95})\s*$")


def parse(text):
    lowered = text.lower()
    family = "rod" if re.search(r"\brod\b", lowered) else "gasket" if "gasket" in lowered else ""
    facts = {}
    conflicts = []
    for name, pattern in FIELD_PATTERNS:
        values = {match.group(1).strip() for match in re.finditer(pattern, text, re.I)}
        if len(values) > 1:
            conflicts.append(name)
        elif values:
            facts[name] = values.pop()
    reference = REFERENCE.search(text)
    new_id = NEW_ID.search(text)
    return {
        "family": family,
        "reference": reference.group(1) if reference else "",
        "material_id": new_id.group(1) if new_id else "",
        "facts": facts,
        "conflicts": conflicts,
    }


class SimulatedProvider(Provider):
    name = "simulated"
    label = "Simulated assistant · deterministic rules, no AI model"
    simulated = True

    def next_step(self, state):
        intent = parse(state.request)
        draft = state.draft
        if not draft and not intent["material_id"] and self._awaiting_identifier(state):
            bare = BARE_ID.match(state.request)
            if bare:
                intent = {**self._previous_intent(state), "material_id": bare.group(1)}
        done = {call.name for call, _ in state.results}
        results = {call.name: result for call, result in state.results}

        if draft:
            if "get_draft_issues" not in done:
                calls = [ToolCall("get_draft_issues", {"product_id": draft["id"]})]
                if intent["facts"]:
                    calls.append(ToolCall("propose_draft_updates", {
                        "product_id": draft["id"],
                        "updates": [{"field": k, "value": v, "origin": "supplied"} for k, v in intent["facts"].items()]}))
                return Step(tool_calls=calls)
            return self._finish_draft(intent, results)

        if not any(intent.values()):
            return Step(reply=(
                "The simulated assistant could not find product facts in that request. It understands "
                "phrases such as \"rod seal similar to DEMO-REF-01, nominal diameter 45 mm, call it DEMO-NEW-02\". "
                "You can always use Create product instead."))

        if intent["reference"] and "search_products" not in done:
            return Step(tool_calls=[ToolCall("search_products", {"q": intent["reference"], "limit": 3})])
        reference = self._resolve_reference(intent, results.get("search_products"))
        family = intent["family"] or (reference or {}).get("family", "")
        if not family:
            return Step(reply="\n".join([*self._conflict_questions(intent),
                                         "Which product family is this: a manufactured rod seal or a purchased gasket?"]),
                        questions=["family"])
        if "get_family_schema" not in done:
            calls = [ToolCall("get_family_schema", {"family": family})]
            if intent["facts"]:
                calls.append(ToolCall("propose_draft_updates", {
                    "family": family,
                    "updates": [{"field": k, "value": v, "origin": "supplied"} for k, v in intent["facts"].items()]}))
            if not reference and intent["facts"].get("nominal_mm"):
                target = {k: v for k, v in intent["facts"].items() if k != "notes"}
                calls.append(ToolCall("find_similar_products", {"family": family, "facts": target, "limit": 3}))
            return Step(tool_calls=calls)
        return self._finish_new(intent, family, reference, results)

    @staticmethod
    def _awaiting_identifier(state):
        return bool(state.history) and state.history[-1]["author"] == "assistant" and \
            "material identifier" in state.history[-1]["text"]

    @staticmethod
    def _previous_intent(state):
        for message in reversed(state.history):
            if message["author"] == "employee":
                return parse(message["text"])
        return parse("")

    @staticmethod
    def _resolve_reference(intent, search):
        if not intent["reference"] or not search or "results" not in search:
            return None
        for row in search["results"]:
            if row["material_id"] == intent["reference"]:
                return row
        return None

    def _finish_new(self, intent, family, reference, results):
        lines = self._conflict_questions(intent)
        if intent["reference"] and not reference:
            lines.append(f"I could not find {intent['reference']} as an exact material identifier you can open, "
                         "so no reference is used.")
        if reference:
            lines.append(f"Reference: {reference['material_id']}. Classification and material grade can be copied "
                         "from its approved revision with provenance. Dimensions, drawing, notes and cost are not copied.")
        similar = (results.get("find_similar_products") or {}).get("candidates", [])
        if similar:
            names = ", ".join(f"{c['material_id']} (revision {c['number']}, matches {', '.join(c['matches']) or 'none'})"
                              for c in similar)
            lines.append(f"Possible references from the approved catalogue: {names}. Similarity is not proof of equivalence.")
        proposed = (results.get("propose_draft_updates") or {}).get("candidates", [])
        rejected = [c for c in proposed if not c["ok"]]
        for c in rejected:
            lines.append(f"Not proposed — {c['field']}: {c['problem']}")
        create = None
        questions = []
        if intent["material_id"]:
            create = {"material_id": intent["material_id"], "family": family,
                      "reference_product_id": reference["id"] if reference else ""}
            lines.append(f"Proposed: create draft {intent['material_id']} ({'rod seal' if family == 'rod' else 'gasket'}). "
                         "Review the suggestions below and accept the ones you want.")
        else:
            questions.append("material_id")
            lines.append("What material identifier should the new product use? Reply with the exact identifier.")
        schema = (results.get("get_family_schema") or {}).get("fields", [])
        supplied = {c["field"] for c in proposed if c["ok"]}
        reused = {"classification", "grade"} if reference else set()
        still = [f["field"] for f in schema if f["required_for_release"]
                 and f["field"] not in supplied | reused | {"material_id", "family"}]
        if still:
            lines.append("Still needed before review: " + ", ".join(s.replace("_mm", "").replace("_", " ") for s in still) + ".")
        return Step(reply="\n".join(lines), create=create,
                    updates_from="propose_draft_updates" if proposed else "", questions=questions)

    @staticmethod
    def _conflict_questions(intent):
        return [f"Which {TERMS[field]} is correct?" for field in intent["conflicts"]]

    @staticmethod
    def _finish_draft(intent, results):
        issues = (results.get("get_draft_issues") or {}).get("issues", [])
        proposed = (results.get("propose_draft_updates") or {}).get("candidates", [])
        lines = SimulatedProvider._conflict_questions(intent)
        good = [c for c in proposed if c["ok"]]
        if good:
            lines.append("Suggested updates: " + ", ".join(f"{c['field'].replace('_mm', '')} = {c['value']}" for c in good)
                         + ". Accept the ones you want; they are saved unverified.")
        for c in proposed:
            if not c["ok"]:
                lines.append(f"Not proposed — {c['field']}: {c['problem']}")
        open_issues = [i["message"] for i in issues if i["kind"] != "unverified"]
        if open_issues:
            lines.append("Open items on the draft: " + " ".join(open_issues[:6]))
        elif not good:
            lines.append("No missing or conflicting information is recorded on this draft. Verify the facts and submit for review.")
        if not intent["facts"] and not open_issues:
            pass
        return Step(reply="\n".join(lines), updates_from="propose_draft_updates" if proposed else "")
