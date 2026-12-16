"""Conversational creation and correction for configured product families (Session 11).

One generic flow serves every configured family (bolts, nuts, washers, or any family an owner
defines): the family definition supplies the field names, aliases, types, units, allowed values,
required fields and which fields an approved reference may supply. Built-in seals and gaskets keep
their existing flow in engine.py; both store the same kinds of proposals and go through the same
apply -> verify -> submit -> independent approval -> export lifecycle.

Evidence for every proposed value is exact and re-checkable:

- "schema": the employee's message, the field and the character span, re-derived on apply by
  re-running schema.understand() on the stored message.
- "relative": a change such as "5 mm longer", with the delta, its span and the base value it was
  computed from (an earlier suggestion, the current draft revision, or the approved reference).
- identity and route bindings as for built-in families ("schema-family" when the employee named
  the family, "reference" when the family comes from the approved reference they chose).

Nothing is guessed: unplaced numbers and ambiguous words become questions. Restricted fields
(costs) are never proposed, shown or copied. The assistant never applies, verifies or approves.
"""
import re
from uuid import uuid4

from django.db import transaction

from .. import families, services
from ..catalogue import released_revisions
from ..models import Conversation, Item
from . import interpretation, proposals, schema
from .disclosure import copied_values
from .extract import extract, field_of
from .intent import _picked

CREATE_WORDS = re.compile(r"\b(?:create|new|clone|copy|duplicate|make\s+(?:a|an|me\s+a)|add\s+(?:a|an)|set\s+up|"
                          r"raise\s+(?:a|an)|based\s+on|start\s+(?:a|an)|(?:plan|build|prepare|draft|start)\s+(?:a|an|one|the|me\s+a)\s+(?:new\s+)?\w+\s+(?:from|off|using|based|like))\b", re.I)
SEARCH_WORDS = re.compile(r"\b(?:do\s+we\s+(?:have|stock|carry|sell)|got\s+any|have\s+we\s+got|find|search|"
                          r"show\s+me|list|look\s*up|any\b(?!\s+(?:of\s+)?(?:it|that)))", re.I)
CORRECT_WORDS = re.compile(r"\b(?:actually|change|correct|update|fix|instead|should\s+be|make\s+it|make\s+the|"
                           r"set\s+(?:the|it)|sorry|not\b|it'?s|its|wrong|typo|meant)\b", re.I)
REFERENCE_WORDS = re.compile(r"\b(?:like|based\s+on|same\s+as|copy|clone|use|from|similar\s+to|ref(?:erence)?)\b", re.I)
SUPPLIER_ASK = re.compile(r"\bsupplier(?:'s)?\s+(?:doc(?:ument)?s?|list|sheet|file|data|table|catalogue|catalog|rows?|"
                          r"pdf|spec(?:ification)?s?)\b|\bcheck\s+the\s+supplier\b|\bfrom\s+the\s+supplier\b|"
                          r"\b(?:the\s+)?(?:doc(?:ument)?|file|list)\s+i\s+uploaded\b", re.I)
USE_ROW = re.compile(r"\b(?:use|take|apply|fill|copy)\b", re.I)
QUESTION_ONLY = re.compile(r"^\s*(?:what|whats|what's|where|why|how|which|is|has|does|did|can|could)\b", re.I)


def _active(state):
    if state.draft:
        return state.draft["family"]
    if state.pending_create is not None:
        return state.pending_create.family
    if state.planned and state.planned.get("family"):
        return state.planned["family"]
    return None


def explicit_values(workspace, state, text):
    """Detect labelled values in the current configured product, independent of seal/gasket parsing."""
    active = _active(state)
    if not active or active in services.FAMILIES or QUESTION_ONLY.match(text) or SEARCH_WORDS.search(text):
        return False
    spec = next((s for s in schema.configured(workspace) if s.key == active), None)
    return spec is not None and bool(schema.understand(text, spec).claims)


def route(ctx, conversation, message, state, chosen=None):
    """A Result when the message creates or corrects a configured-family product, else None. `chosen` is a
    shown product the model selected as the reference for an explicit product step (Session 19.2)."""
    from .engine import Result  # noqa: F401  (imported for callers' type expectations)
    schemas = schema.configured(ctx.workspace)
    if not schemas:
        return None
    by_key = {s.key: s for s in schemas}
    active = _active(state)
    if active and active not in by_key:
        return None
    text = message.text
    if state.planned or state.pending_create:
        # Session 25 (long conversation): a withdrawn product named while planning ("can I base it on X instead?") is
        # explained instead of being silently ignored; the plan is kept.
        from ..models import Item as _Item
        claims_now = interpretation.claims_of(message)
        typed = [c["value"] for k, c in claims_now.items() if k.startswith(("reference", "mention"))]
        withdrawn = _Item.objects.filter(workspace_id=ctx.workspace, material_id__in=typed).exclude(lifecycle="active").first() \
            if typed else None
        if withdrawn is not None:
            from .engine import Result as _Result
            from ..lifecycle import retired_notice
            return _Result("create", f"{retired_notice(withdrawn)} It can't be used as a reference. Your current plan is "
                                     "unchanged.", {"local_only": True, "configured": True})
    family, _span = schema.detect_family(text, schemas)
    picked = [r for r in _picked(text, state.results) if r.get("family") in by_key]
    if not picked and chosen and chosen.get("family") in by_key and not (state.draft or state.pending_create):
        picked = [chosen]
        family = family or chosen["family"]
        if not state.planned:
            return create(ctx, conversation, message, state, by_key, family, picked, fresh=True)
    claims = interpretation.claims_of(message)
    awaiting_code = (state.last or {}).get("questions") == ["material_id"]
    bare_code = _bare_code(text, claims, schemas)
    planning = bool(state.planned) and (state.planned.get("family") in by_key or not state.planned.get("family"))
    if state.planned and not state.planned.get("family") and not (family or picked):
        planning = bool(state.planned.get("configured"))

    if state.pending_create is not None and not state.draft and active in by_key:
        # Session 25 (long conversation): "can I base it on BRG-25-O instead?" after the suggestions were prepared (not
        # applied): the plan is prepared again on that reference, keeping the code and every value the employee gave
        # since the plan started (relative changes are measured from the new reference). Before, nothing happened.
        from dataclasses import replace as _replace
        from .intent import REBASE, REFERENCE_SWITCH
        named = _named_reference(ctx, claims, by_key)
        pending = state.pending_create
        current = (pending.reference.item.material_id if pending.reference_id else "").casefold()
        if named and named[0]["family"] == active and named[0]["material_id"].casefold() != current and (
                REFERENCE_SWITCH.search(text) or REBASE.search(text)):
            start = (pending.source or {}).get("plan_start") or message.pk
            planned = {"family": active, "reference": None, "start": start, "material_id": pending.value,
                       "configured": True}
            return create(ctx, conversation, message, _replace(state, planned=planned, pending_create=None), by_key,
                          active, named, code=pending.value)

    if state.draft or state.pending_create is not None:
        if active not in by_key:
            return None
        understood = schema.understand(text, by_key[active], interpretation.ops_for(message, by_key[active]))
        if family and family != active:
            return None          # another kind of product was named: a search, not a correction
        if SUPPLIER_ASK.search(text):
            return update(ctx, conversation, message, state, by_key[active], understood)
        if SEARCH_WORDS.search(text) and not CORRECT_WORDS.search(text):
            return None
        if QUESTION_ONLY.match(text) and not understood.relative and not CORRECT_WORDS.search(text):
            return None
        if understood.claims or understood.relative or understood.ambiguous or understood.restored or (
                (understood.unplaced or understood.notes) and CORRECT_WORDS.search(text)):
            return update(ctx, conversation, message, state, by_key[active], understood)
        return None

    if planning:
        if family and family != state.planned.get("family") and state.planned.get("family"):
            # A different family named while planning: start over for that family.
            return create(ctx, conversation, message, state, by_key, family, picked, fresh=True)
        understood = (schema.understand(text, by_key[state.planned["family"]],
                                        interpretation.ops_for(message, by_key[state.planned["family"]]))
                      if state.planned.get("family") else None)
        # Session 19.2: naming another approved product of this family with a reference word moves the plan's
        # reference (the built-in path already did; here only positional picks were ever used, so "use BRG-20-O
        # instead and make it 1 mm wider" kept the old reference and measured from it).
        from .intent import REFERENCE_SWITCH
        named = _named_reference(ctx, claims, by_key)
        current = ((state.planned.get("reference") or {}).get("material_id") or "").casefold()
        if not picked and named and named[0]["material_id"].casefold() != current and REFERENCE_SWITCH.search(text) \
                and not QUESTION_ONLY.match(text) and (
                    not state.planned.get("family") or named[0]["family"] == state.planned.get("family")):
            picked = named
        # Continuation (long fastener and bearing conversations): a supplier row DataDesk listed is chosen while
        # planning ("use that row for the length", "use that row"): it becomes the plan's source for the fields named
        # (or every usable value when none are named).
        if state.sources and state.planned.get("family") and USE_ROW.search(text) and not QUESTION_ONLY.match(text):
            from .engine import _source_row
            row = _source_row(conversation, message, state, None, state.planned["family"])
            if row is not None:
                return create(ctx, conversation, message, state, by_key, state.planned["family"], picked,
                              chosen_row=row)
        # Session 21: a supplier question while planning browses rows (engine.source); filling needs a request.
        if SUPPLIER_ASK.search(text) and QUESTION_ONLY.match(text) and not USE_ROW.search(text):
            return None
        from .intent import LIST_EXTREME, WHICH_VALUE
        if (QUESTION_ONLY.match(text) and not claims.get("material_id") and not picked and not (
                understood and (understood.claims or understood.relative))) or (
                (LIST_EXTREME.search(text) or WHICH_VALUE.search(text)) and state.results):
            # Continuation (long fastener conversation): "how are our bolt codes formatted?", "what's the next free bolt
            # code?" or "what will the short description be?" while planning name the family but change nothing.
            return None
        supplier_request = SUPPLIER_ASK.search(text)
        if (claims.get("material_id") or (bare_code and awaiting_code) or family or picked or supplier_request
                or (understood and (understood.claims or understood.relative or understood.ambiguous or understood.restored
                                    or understood.notes or (understood.unplaced and CORRECT_WORDS.search(text))))
                or _named_reference(ctx, claims, by_key)):
            return create(ctx, conversation, message, state, by_key, family, picked,
                          code=bare_code if awaiting_code else None)
        return None

    from .requests import named_row
    row = named_row(ctx.workspace, text) if not QUESTION_ONLY.match(text) else None
    if row is None and len(state.sources) == 1 and (state.last or {}).get("intent") == "source" and not QUESTION_ONLY.match(text) and re.search(
            r"\b(?:that|this|the)\s+(?:supplier(?:'s)?\s+)?(?:row|line|part|item|one)\b|\b(?:from|off|with|using|use|turn|make|set|add|get|put)\s+(?:it|that|this)\b", text, re.I):
        row = state.sources[0]       # Session 26: "set up a new one from that row" with one row listed
    from .requests import STRONG as _making, WEAK as _taking
    if row is not None and not (_making.search(text) or claims.get("material_id") or (_taking.search(text) and "?" not in text)):
        row = None      # Session 27: "the supplier emailed about X, what is it?" names a row without asking for a product
    if row is not None and row["family"] in by_key and not picked and not _named_reference(ctx, claims, by_key):
        # Session 26 (S25-55): a supplier row named by its item number or supplier code is the row to use.
        return create(ctx, conversation, message, state, by_key, row["family"], [], fresh=True, chosen_row=row)
    from .requests import STRONG
    if not CREATE_WORDS.search(text) and not (picked and REFERENCE_WORDS.search(text)) and not (
            claims.get("material_id") and STRONG.search(text) and not QUESTION_ONLY.match(text)):
        return None
    reference = picked[:1] or _named_reference(ctx, claims, by_key)
    if picked and REFERENCE_WORDS.search(text) and not family:
        family = picked[0]["family"]
    if not family and reference:
        family = reference[0]["family"]
    if not family and not reference and not any(f in text.lower() for f in ("rod", "seal", "gasket")):
        from .requests import NEW_ONE, _family_in_view
        if NEW_ONE.search(text) or re.search(r"\bnew\s+one\b", text, re.I):
            family = _family_in_view(ctx, text, state) or ""
            family = family if family in by_key else ""
    if not family:
        # "create a new product" in a business that only has configured families: ask which one.
        if any(f in text.lower() for f in ("rod", "seal", "gasket")):
            return None
        if Item.objects.filter(workspace_id=ctx.workspace, family__in=services.FAMILIES).exists():
            return None
    return create(ctx, conversation, message, state, by_key, family, picked or reference, fresh=True)


def _bare_code(text, claims, schemas=()):
    """A reply that is only a product code. Short tokens and allowed values (such as "m10", a thread
    size) are never taken as a code: the employee must say "code ..." for those (held-out H56)."""
    stripped = text.strip().rstrip(".")
    mention = next((c for k, c in claims.items() if field_of(k) == "mention" and c["value"] == stripped), None)
    if not mention or not looks_like_code(stripped, schemas):
        return None
    return mention["value"]


def looks_like_code(token, schemas=()):
    if not (len(token) >= 5 or re.search(r"[-_./]", token)) or len(token) < 4:
        return False
    for s in schemas:
        if any(c.lower() == token.lower() for f in s.fields for c in f.choices):
            return False
        if schema.understand(token, s).claims:
            return False
    return True


def _named_reference(ctx, claims, by_key):
    for key, claim in claims.items():
        if field_of(key) in ("reference", "mention"):
            item = Item.objects.filter(workspace_id=ctx.workspace, material_id__iexact=claim["value"],
                                       family__in=list(by_key)).first()
            if item is not None:
                return [{"id": str(item.pk), "material_id": item.material_id, "family": item.family}]
    return []


# --------------------------------------------------------------------------------------------
# Creation


def _value_text(s, key, value):
    f = s.field(key)
    unit = " mm" if f and f.unit == "mm" else ""
    return f"{f.name if f else key} {value}{unit}"


def _join(names):
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _messages_since(conversation, message, start):
    from .engine import _plan_messages
    return _plan_messages(conversation, message, start)


def resolve_reference_choice(understood, text, reference_facts):
    """Session 21: "the zinc plated one ... but with a black oxide finish": one value describes the chosen reference
    (it already has it), the other is the change. Any other ambiguity stays a question."""
    for amb in list(understood.ambiguous):
        current = reference_facts.get(amb["field"])
        others = [(value, span) for value, span in amb.get("hits", []) if value != current]
        if current in amb["options"] and len(amb["options"]) == 2 and len({v for v, _s in others}) == 1:
            value, span = others[0]
            # Session 25 (D-137): marked so the evidence binding records which approved reference resolved it.
            understood.claims[amb["field"]] = {"value": value, "span": span, "raw": text[span[0]:span[1]],
                                               "reference_choice": True}
            understood.ambiguous.remove(amb)
    return understood


def _reference_phrases(text):
    """Spans of "from/on/like/copy/use the ... one" descriptions of a reference product."""
    spans = []
    for match in interpretation.DESCRIBED_PHRASE.finditer(text):
        if match[0].lower().endswith("s"):
            continue           # "like the zinc-plated ones we normally sell" states the new product's values
        if re.search(r"\b(?:from|off|on|copy|copying|use|using|of)\s+$", text[:match.start()], re.I):
            spans.append(match.span())
    return spans


def _collect(conversation, message, start, s, reference_facts=None, row_values=None):
    """Claims from the messages since the plan started; newer values replace older ones."""
    merged, relative, questions, notes = {}, [], [], []
    for candidate in _messages_since(conversation, message, start):
        understood = schema.understand(candidate.text, s, interpretation.ops_for(candidate, s))
        if reference_facts:
            resolve_reference_choice(understood, candidate.text, reference_facts)
        described = _reference_phrases(candidate.text)
        for key in understood.restored:
            merged.pop(key, None)
        wanted = (candidate.data or {}).get("carried_request") if candidate.pk != message.pk else None
        if wanted:
            understood.relative = []
        for key, claim in understood.claims.items():
            if wanted and key not in wanted:
                continue                # Session 27: of an earlier request only the values asked for again
            span = claim.get("span") or (None, None)
            if span[0] is not None and any(a <= span[0] and span[1] <= b for a, b in described):
                # Session 25 (long conversation): "start a new bearing from the rubber sealed one" describes the
                # reference; the words inside that description are never a value for the new product (after the
                # reference changed, "rubber sealed" had become a requested change).
                continue
            if claim.get("conflict"):
                merged.pop(key, None)
                continue
            merged[key] = (candidate, claim)
        for change in understood.relative:
            if change.get("anchor") == "reference" and not change.get("rest"):
                # Session 26 (S26-10): "keep the thickness as it was" withdraws the value given before it for good; a later "up by
                # 0.5" starts from the reference, not from the withdrawn value.
                merged.pop(change["field"], None)
        relative += [(candidate, r) for r in understood.relative]
        if candidate.pk == message.pk:
            if reference_facts or row_values:
                # Cycle 2 (D25-18): "from the 30 tooth one": a number equal to one of the chosen reference's recorded
                # values described the reference; it is not a value the employee left unexplained. Session 28: the same for
                # the supplier row chosen ("the supplier's 62 housing").
                recorded = {str(v) for v in {**(reference_facts or {}), **(row_values or {})}.values()}
                understood.unplaced = [u for u in understood.unplaced if u["value"].split()[0] not in recorded]
            questions = _questions(s, understood, merged)
            notes = understood.notes
    return merged, relative, questions, notes


def _questions(s, understood, merged=None):
    asks = []
    for amb in understood.ambiguous:
        if merged is not None and amb["field"] in merged:
            continue
        asks.append(f"“{amb['word']}” could mean {_join(amb['options']).replace(' and ', ' or ')} for the "
                    f"{s.field(amb['field']).name}. Which one?")
    for rel in understood.relative:
        if not rel["field"]:
            numeric = [f.name for f in s.fields if f.type in ("decimal", "integer") and f.access != "restricted"]
            asks.append(f"Which detail should change for “{rel['raw']}”: {_join(numeric).replace(' and ', ' or ')}?")
    if understood.unplaced:
        numeric = [f.name for f in s.fields if f.type in ("decimal", "integer") and f.access != "restricted"
                   and (merged is None or f.key not in merged)]
        values = _join(u["value"] for u in understood.unplaced[:3])
        rest = sorted(understood.unplaced, key=lambda u: u["span"][0])
        ahead = next((c for k, c in understood.claims.items() if s.field(k) and s.field(k).type in ("decimal", "integer")
                      and 0 < rest[0]["span"][0] - c["span"][1] <= 6), None)
        if ahead and all(0 < b["span"][0] - a["span"][1] <= 6 for a, b in zip(rest, rest[1:])):
            # Session 27.1: "in 45, 55 and 65": three products, not one product with three unexplained numbers.
            asks.append(f"I prepare one product at a time, so this one is {ahead['value']}. Once it has its code, ask for {values} next.")
        elif numeric:
            asks.append(f"I couldn't tell which detail {values} is for, so I didn't use it. Say it with the name, "
                        f"for example “{numeric[0]} {understood.unplaced[0]['value']}”.")
    return asks


def _choice_suggestions(s, understood, known):
    return [f"{s.field(amb['field']).name.capitalize()} {option}"
            for amb in understood.ambiguous if amb["field"] not in known
            for option in amb["options"]][:4]


def _candidates(ctx, s, values):
    """Approved products of the family that share every allowed value the employee gave."""
    choices = {k: c["value"] for k, (_m, c) in values.items() if s.field(k) and s.field(k).type == "choice"}
    numbers = {k: c["value"] for k, (_m, c) in values.items() if s.field(k) and s.field(k).type != "choice"}
    if not choices:
        return []
    rows = released_revisions(ctx.workspace).filter(item__family=s.key)
    for key, value in choices.items():
        rows = rows.filter(**{f"facts__{key}": value})
    found = []
    for rev in rows.order_by("item__material_id")[:40]:
        shared = sum(1 for k, v in numbers.items() if rev.facts.get(k) == v)
        found.append((-shared, rev))
    found.sort(key=lambda pair: (pair[0], pair[1].item.material_id))
    out = []
    public = [f for f in s.fields if f.access == "public" and f.key != "alt_names"]
    for _score, rev in found[:3]:
        out.append({"id": str(rev.item_id), "material_id": rev.item.material_id, "family": s.key,
                    "number": rev.number, "classification": s.label, "grade": "", "dimensions": {},
                    "summary": " · ".join(rev.facts.get(f.key, "") for f in public if rev.facts.get(f.key)),
                    "facts": {f.key: rev.facts.get(f.key, "") for f in public},
                    "labels": {f.key: re.sub(r"\s*\(.*?\)", "", f.label) for f in public},
                    "reasons": [f"Same {_join(s.field(k).name for k in choices)}"], "cautions": [
                        "Shares the details you gave; check the rest before reusing it."], "distance": 0})
    return out


def _reference(ctx, target, family):
    from .engine import _approved_reference
    return _approved_reference(ctx, target, family)


def _row_named_fields(s, text):
    return [f.key for f in s.fields if f.access != "restricted" and any(
        re.search(rf"\b{re.escape(a)}\b", text, re.I) for a in f.aliases if len(a) >= 3)]


def create(ctx, conversation, message, state, by_key, family, picked, fresh=False, code=None, chosen_row=None):
    from .engine import Result, _identity_problem
    if state.planned and not state.planned.get("family") and picked:
        # Session 26 (S26-08): a plan without a product type holds nothing a newly chosen reference may inherit (a pulley's
        # code and supplier reference ended up on a bearing).
        fresh = True
    planned = {} if fresh else dict(state.planned or {})
    from .engine import kept_start
    start = planned.get("start") or kept_start(state) or message.pk
    family = family or planned.get("family", "")
    claims = interpretation.claims_of(message)
    reference, notes = None, []
    target = picked[0] if picked else None
    if target:
        family = family or target.get("family", "")
        reference, problem = _reference(ctx, target, family)
        if problem:
            return Result("create", problem, {"planned": planned or None, "results": state.results,
                                              "configured": True})
    elif planned.get("reference"):
        reference, problem = _reference(ctx, planned["reference"], family)
        if problem:
            return Result("create", problem, {"planned": planned, "configured": True})
    family = family or (reference.item.family if reference else "")
    identity = (claims.get("material_id") or {}).get("value") or code or planned.get("material_id", "")
    ref_summary = ({"id": str(reference.item_id), "material_id": reference.item.material_id,
                    "number": reference.number, "family": reference.item.family} if reference else None)
    plan = {"family": family, "reference": ref_summary, "start": start, "material_id": identity, "configured": True}
    if chosen_row is not None and family in by_key:
        named = _row_named_fields(by_key[family], message.text)
        if fresh and not re.search(r"\b(?:just|only)\b", message.text, re.I):
            # Session 26 (S25-55): "set up a bearing from supplier row X" starts from the whole row; the words "supplier" and
            # "bearing" do not name the one field wanted.
            named = []
        plan["source"] = {"document": chosen_row["document"], "row": chosen_row["row"], "name": chosen_row["name"],
                          "chosen": True, "at": message.pk, **({"fields": named} if named else {})}
    elif (planned.get("source") or {}).get("chosen") and not (picked and re.search(r"\b(?:instead|rather)\b", message.text, re.I)):
        plan["source"] = planned["source"]      # "base it on our own one instead" replaces the supplier row as the source
    if not family:
        names = [s.label.lower() for s in by_key.values()]
        return Result("create", f"What kind of product is it: {_join(names).replace(' and ', ' or ')}?",
                      {"planned": plan, "results": state.results, "configured": True,
                       "suggestions": [f"A new {n}" for n in names[:4]]})
    s = by_key[family]
    values, relative, questions, value_notes = _collect(conversation, message, start, s,
                                                        reference.facts if reference else None,
                                                        chosen_row["values"] if chosen_row is not None else None)
    from .engine import _row_fields
    chosen_source = plan.get("source") if (plan.get("source") or {}).get("chosen") else None
    row_only, row_over = _row_fields(chosen_source, values)
    if chosen_source and row_only:
        # A later "use that row for the length" replaces an earlier length (and a relative change of it).
        values = {k: v for k, v in values.items() if k not in row_over}
        relative = [(m, r) for m, r in relative if not (r["field"] in row_only and m.pk < chosen_source["at"])]
    notes += value_notes
    suggestions = _choice_suggestions(s, schema.understand(message.text, s, interpretation.ops_for(message, s)), values)
    copied = copied_values(ctx, reference) if reference else {}
    # Continuation: the newest instruction per field decides, as on the seals path (engine._planned_relative): a
    # relative change newer than a stated value starts from it, a stated value newer than a change replaces it, and
    # "keep the length from the reference" (anchored) restores the reference's own value.
    latest = {}
    for source_message, rel in relative:
        key = rel["field"]
        if key and (key not in values or values[key][0].pk <= source_message.pk):
            latest[key] = (source_message, rel)
    kept = {k for k, (_m, rel) in latest.items() if rel.get("anchor") == "reference"}
    values = {k: v for k, v in values.items() if k not in kept}
    # A value the employee gave (or a relative change) replaces the reference's value: the reply never lists both.
    overridden = {k for k, (_m, c) in values.items() if copied.get(k) != c["value"]} | {
        k for k, (_m, rel) in latest.items() if k not in kept}
    if chosen_source:
        from .. import sources as _sources
        chosen_values = (_sources.confirmed_row(ctx.workspace, chosen_source["document"], chosen_source["row"]) or {}).get(
            "values", {})
        overridden |= {k for k, v in chosen_values.items() if _usable(s, k) and copied.get(k) not in (None, v)
                       and (row_only is None or k in row_only) and k not in values}
    # Values that depend on something the employee changes are never copied (D-75).
    dependent = families.dependents(s.key, overridden) & set(copied)
    # Session 26 (S26-14): a dependent size the employee states is theirs, also when it equals the reference's ("OD 50, width 14").
    withheld = dependent - set(values)
    if not identity:
        lead = f"Okay, a new {s.label.lower()}"
        if reference:
            kept = [k for k in copied if k not in overridden and k not in dependent]
            lead += (f" based on {reference.item.material_id} (approved revision {services.revision_no(reference.item_id, reference.number)}). I'll copy its "
                     + _join(_value_text(s, k, copied[k]) for k in kept) + "." if kept else
                     f" based on {reference.item.material_id} (approved revision {services.revision_no(reference.item_id, reference.number)}).")
            lead += _withheld_text(s, withheld, overridden)
        else:
            lead += "."
        own = {k: c["value"] for k, (_m, c) in values.items() if copied.get(k) != c["value"] or k in dependent}
        calculated = []
        for key, (_m, rel) in latest.items():
            if key in kept:
                continue
            base = own.get(key) or copied.get(key)
            changed = schema.apply_delta(base, rel["delta"]) if base else None
            if changed:
                origin = "your " + base if key in own else f"{reference.item.material_id}'s {base}" if reference else base
                sign = "−" if rel["delta"].startswith("-") else "+"
                unit = " mm" if s.field(key) and s.field(key).unit else ""
                calculated.append(f"{_value_text(s, key, changed)} (calculated from {origin}{unit} {sign} "
                                  f"{rel['delta'].lstrip('-')}{unit})")
                own.pop(key, None)
        if own:
            lead += " Noted from you: " + _join(_value_text(s, k, v) for k, v in own.items()) + "."
        if calculated:
            lead += " Planned: " + _join(calculated) + "."
        results, shown = state.results, False
        if not reference and not chosen_source:      # Session 28: a product started from a supplier row is not offered catalogue references
            candidates = _candidates(ctx, s, values)
            if candidates:
                results, shown = candidates, True
                lead += (" These approved " + s.plural + " share those details; say “use the first one” to copy "
                         "its details from the approved record, or carry on without a reference.")
        if chosen_source:
            from .. import sources
            row = sources.confirmed_row(ctx.workspace, chosen_source["document"], chosen_source["row"])
            given = {k: v for k, v in (row or {}).get("values", {}).items()
                     if _usable(s, k) and (k in (row_only or ()) or (row_only is None and k not in own))}
            if given:
                lead += (f" Supplier document {chosen_source.get('name', '')} row {chosen_source['row']} gives "
                         + _join(_value_text(s, k, v) for k, v in given.items())
                         + "; I'll suggest " + ("that" if len(given) == 1 else "those")
                         + " once you give the code, for you to verify.")
            elif row_only:
                lead += f" That supplier row doesn't give the {_join(s.field(k).name for k in row_only)}."
        elif _asked_supplier(conversation, message, start):
            wanted = {**copied, **own}
            row, conflicts, choices = _supplier_match(ctx, s, wanted, message.text)
            if row:
                extra = {k: v for k, v in row["values"].items() if k not in wanted and _usable(s, k)}
                lead += (f" Supplier document {row['name']} {_where(row)} matches"
                         + (": it adds " + _join(_value_text(s, k, v) for k, v in extra.items()) if extra else "")
                         + ". I'll suggest those values once you give the code; they still need your verification.")
                plan["source"] = {"document": row["document"], "row": row["row"]}
            else:
                lead += " " + _supplier_miss(s, conflicts, choices)
        text = " ".join([lead, *questions, "What product code should the new " + s.label.lower() + " have?"])
        open_sizes = [k for k in withheld if s.field(k).type in ("decimal", "integer") and k not in values]
        return Result("create", text, {"planned": plan, "results": results, "questions": ["material_id"],
                                       # Session 26: "44.6" straight after "please give the new outside diameter" is that value.
                                       **({"field_focus": open_sizes[0]} if len(open_sizes) == 1 else {}),
                                       "notes": notes, "configured": True, "candidates": shown, "suggestions": suggestions})
    problem = _identity_problem(ctx, identity, reference)
    if problem:
        plan["material_id"] = ""
        return Result("create", problem, {"planned": plan, "results": state.results, "questions": ["material_id"],
                                          "configured": True})
    if chosen_source:
        from dataclasses import replace as _with
        state = _with(state, planned=plan)       # the row chosen in this same message is the source of its values
    return _propose(ctx, conversation, message, state, s, identity, reference, start, values,
                    sorted(latest.values(), key=lambda pair: pair[0].pk), questions, notes, suggestions)


def _withheld_text(s, withheld, changed):
    if not withheld:
        return ""
    basis = sorted({b for k in withheld for b in families.dependencies(s.key).get(k, ()) if b in changed})
    names = _join(s.field(k).name for k in sorted(withheld))
    if not families.declared(s.key):
        # S18-F13: the conservative default must not invent a technical reason.
        return (f" I haven't copied its {names}: this family doesn't record which measurements depend on each "
                f"other, so with the {_join(s.field(b).name for b in basis)} changing, please confirm "
                + ("it." if len(withheld) == 1 else "them."))
    return (f" I haven't copied its {names}, because "
            + ("it depends" if len(withheld) == 1 else "they depend")
            + f" on the {_join(s.field(b).name for b in basis)} you're changing. Please give the new "
            + ("value." if len(withheld) == 1 else "values."))


def _identity_binding(conversation, identity, upto):
    for candidate in conversation.messages.filter(author="employee", pk__lte=upto).order_by("-pk")[:20]:
        claims = interpretation.claims_of(candidate)
        claim = claims.get("material_id")
        if claim and claim["value"] == identity:
            return {"kind": "employee", "message": candidate.pk, "field": "material_id", "span": claim["span"],
                    "value": identity}
        if _bare_code(candidate.text, claims, schema.configured(conversation.workspace_id)) == identity:
            span = next(c["span"] for k, c in claims.items() if field_of(k) == "mention" and c["value"] == identity)
            return {"kind": "employee", "message": candidate.pk, "field": "material_id", "span": span,
                    "value": identity}
    return None


def shown_family(conversation, start, family):
    """Family evidence for "a new one" under a list: the last products shown before the plan started are all of that family
    (re-read when the suggestion is applied, evidence._check_shown_family)."""
    for earlier in conversation.messages.filter(author="assistant", pk__lt=start or 0).order_by("-pk")[:6]:
        rows = (earlier.data or {}).get("results")
        if rows:
            return {"kind": "shown-family", "message": earlier.pk, "choice": start, "family": family} if {
                r.get("family") for r in rows} == {family} else None
    return None


def _family_binding(conversation, family, start, upto):
    by_key = {s.key: s for s in schema.configured(conversation.workspace_id)}
    query = conversation.messages.filter(author="employee", pk__lte=upto)
    if start:
        query = query.filter(pk__gte=start)
    for candidate in query.order_by("-pk")[:20]:
        found, span = schema.detect_family(candidate.text, list(by_key.values()))
        if found == family:
            return {"kind": "schema-family", "message": candidate.pk, "span": span, "family": family}
    return None


def _propose(ctx, conversation, message, state, s, identity, reference, start, values, relative, questions, notes, suggestions):
    from .engine import Result, _bind
    identity_binding = _identity_binding(conversation, identity, message.pk)
    if identity_binding is None:
        return Result("create", "Please type the new product code so I can record it exactly as you wrote it.",
                      {"questions": ["material_id"], "configured": True})
    route = _family_binding(conversation, s.key, start, message.pk)
    if route is None and reference is not None:
        route = {"kind": "reference", "product": str(reference.item_id), "revision": reference.number,
                 "family": s.key}
    row_source = (state.planned or {}).get("source") or {}
    if route is None and row_source.get("chosen"):
        # Session 26: the family is the one the chosen supplier row states (re-read when the suggestion is applied).
        route = {"kind": "source-family", "document": row_source["document"], "row": row_source["row"], "family": s.key}
    if route is None:
        shown = shown_family(conversation, start, s.key)
        if shown is not None:
            route = shown
    if route is None:
        return Result("create", f"Is the new product a {s.label.lower()}? Say the product type so I can record it.",
                      {"planned": {"family": s.key, "material_id": identity, "start": start, "reference": None,
                                   "configured": True}, "configured": True})
    evidence = {"identity": identity_binding, "route": route}
    source = {}
    copied = copied_values(ctx, reference) if reference else {}
    if reference is not None:
        evidence["reference"] = {"kind": "approved", "product": str(reference.item_id), "revision": reference.number,
                                 "family": s.key, "facts": copied, "material_id": reference.item.material_id,
                                 "result": uuid4().hex}
        claim = _bind(conversation, "reference", reference.item.material_id, message.pk)
        if claim:
            evidence["reference_claim"] = claim
        else:
            evidence["reference_basis"] = "selected by employee"
            evidence["reference_choice"] = message.pk
        source = {"material_id": reference.item.material_id, "revision": reference.number}
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        if locked.item_id:
            return Result("create", "A draft was created in this conversation meanwhile. Reload the page.",
                          {"configured": True})
        older = conversation.proposals.filter(kind="create", status="pending")
        conversation.proposals.filter(kind="field", status="pending", draft_proposal__in=older).update(status="stale")
        older.update(status="stale")
        parent = proposals.store(conversation, "create", value=identity, family=s.key, reference=reference,
                                 origin="reused" if reference else "supplied",
                                 source={"boundary": evidence, "plan_start": start, **source})
        stored, skipped = _store(ctx, conversation, s, None, parent, values, copied)
        derived, more = _store_relative(ctx, conversation, s, None, parent, relative, stored, copied, reference)
        skipped += more
        supplier_text = ""
        chosen_source = (state.planned or {}).get("source") if ((state.planned or {}).get("source") or {}).get("chosen") \
            else None
        if chosen_source:
            supplier_text = _store_chosen_row(ctx, conversation, s, parent, chosen_source,
                                              {**stored, **{k: v for k, (v, _b) in derived.items()}})
        elif _asked_supplier(conversation, message, start):
            supplier_text = _store_supplier(ctx, conversation, s, None, parent,
                                            {**copied, **stored, **{k: v for k, (v, _b) in derived.items()}})
    text = f"I've prepared a new {s.label.lower()}, {identity}"
    imported_now = {p.field: p.value for p in conversation.proposals.filter(
        status="pending", kind="field", draft_proposal=parent, origin="imported")}
    changed = set(stored) | set(derived) | {k for k, v in imported_now.items() if copied.get(k) != v}
    withheld = families.dependents(s.key, changed) & set(copied)
    if reference:
        text += f", based on {reference.item.material_id} (approved revision {services.revision_no(reference.item_id, reference.number)})"
        if copied:
            kept = {k: v for k, v in copied.items() if k not in stored and k not in derived and k not in withheld
                    and imported_now.get(k, v) == v}
            if kept:
                text += ". It copies " + _join(_value_text(s, k, v) for k, v in kept.items())
    text += "."
    if withheld:
        text += _withheld_text(s, withheld, changed)
    copied = {k: v for k, v in copied.items() if k not in withheld}
    if stored:
        text += " From your messages: " + _join(_value_text(s, k, v) for k, v in stored.items()) + "."
    for key, (value, base) in derived.items():
        text += f" {_value_text(s, key, value).capitalize()} (calculated from {base})."
    if supplier_text:
        text += " " + supplier_text
    text += " Review the suggestions under Suggested changes and apply them to create the draft."
    supplied = set(conversation.proposals.filter(status="pending", draft_proposal=parent).values_list("field", flat=True))
    remaining = [f for f in s.required if f not in stored and f not in copied and f not in derived and f not in supplied]
    if remaining:
        text += f" I still need the {_join(s.field(k).name for k in remaining)}."
    if questions:
        text += " " + " ".join(questions)
    from .. import knowledge
    hint = knowledge.code_hint(ctx.workspace, s.key, identity)
    if hint:
        notes.append(hint)
    return Result("create", text, {"planned": None, "proposed": [parent.pk], "results": state.results,
                                   "notes": notes + skipped, "missing": remaining, "configured": True,
                                   "suggestions": suggestions,
                                   "private": [v for k, v in stored.items() if s.field(k).access != "public"],
                                   "focus": ({"id": str(reference.item_id), "material_id": reference.item.material_id,
                                              "number": reference.number, "family": s.key} if reference else None)})


def _store(ctx, conversation, s, item, parent, values, copied=None):
    stored, notes = {}, []
    base = item.number if item else None
    changing = {k for k, (_m, c) in values.items() if copied and copied.get(k) != c["value"]}
    if copied and parent is not None:
        changing |= {p.field for p in conversation.proposals.filter(kind="field", status="pending", draft_proposal=parent) if copied.get(p.field) != p.value}
    dependent = families.dependents(s.key, changing) if changing else set()
    for key, (source_message, claim) in values.items():
        f = s.field(key)
        value = claim["value"]
        if f is None or f.access == "restricted":
            notes.append("Costs and other restricted values can't be entered through the assistant.")
            continue
        if copied and copied.get(key) == value and item is None and key not in dependent:
            continue
        checked = proposals.check_update(ctx, s.key, item, {"field": key, "value": value, "origin": "supplied"})
        if not checked["ok"]:
            if "already holds" not in checked["problem"]:
                notes.append(f"I couldn't suggest the {f.name}: {checked['problem']}")
            continue
        binding = {"kind": "schema", "message": source_message.pk, "field": key, "span": claim["span"],
                   "value": value, "family": s.key}
        if claim.get("reference_choice") and parent is not None and parent.reference_id:
            # Session 25 (D-137): "the metal shielded one but rubber sealed" reads as a change only against the
            # chosen reference's recorded value. The apply re-check repeats that reading with the same approved
            # revision, re-read from DataDesk's records, so a valid suggestion is no longer refused.
            binding["reference_choice"] = {"product": str(parent.reference.item_id),
                                           "revision": parent.reference.number}
        extra = {"interpreted": True} if claim.get("interpreted") else {}
        if claim.get("converted"):
            binding["converted"] = claim["converted"]
            extra["converted"] = f"{claim['converted']['raw']} {claim['converted']['unit']}".replace(' "', '"')
        conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                      base_number=base).update(status="stale")
        proposals.store(conversation, "field", field=key, value=value, family=s.key, origin="supplied",
                        draft_proposal=parent, base_number=base,
                        source={"boundary": binding, **extra, **({"local": True} if f.access != "public" else {})})
        stored[key] = value
    return stored, notes


def _base_value(conversation, s, key, item, parent, stored, copied, reference, *, correction=False, supplier=True,
                anchor=None):
    """(value, base evidence, description) the relative change starts from, or (None, None, None)."""
    if anchor == "reference":
        # Continuation: "keep the outer diameter from the reference" starts from the reference's own recorded value,
        # whatever the employee or a supplier row said before.
        if reference is None and item is not None and item.reference_id:
            reference = item.reference
        value = reference.facts.get(key) if reference is not None else None
        field = s.field(key)
        if value not in (None, "", "?", "N/A") and (key in families.reuse_fields(s.key) or (
                field is not None and field.access == "public")):
            return value, {"kind": "reference", "product": str(reference.item_id), "revision": reference.number,
                           "value": value}, f"{reference.item.material_id}'s {value}"
        return None, None, None
    pending = conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                            base_number=item.number if item else None).order_by("-pk").first()
    if pending is not None and pending.origin == "imported" and not supplier and reference is not None \
            and key not in stored:
        # Session 20: "based on the first one, but 1 mm wider" was said about the reference. A supplier row chosen
        # later does not become the base; "1 mm narrower than the supplier says" still starts from the row (S18-F22).
        pending = None
    if key in stored and pending is not None:
        return stored[key], {"kind": "proposal", "proposal": pending.pk, "value": stored[key]}, f"your {stored[key]}"
    if pending is not None and correction:
        binding = pending.source.get("boundary", {})
        if binding.get("kind") == "relative" and binding.get("base", {}).get("value"):
            base = binding["base"]
            return base["value"], base, f"the original {base['value']}"
    if pending is not None:
        return pending.value, {"kind": "proposal", "proposal": pending.pk, "value": pending.value}, \
            f"the suggested {pending.value}"
    if item is not None:
        head = item.revisions.get(number=item.number)
        if head.facts.get(key, "") not in services.EMPTY:
            return head.facts[key], {"kind": "draft", "item": str(item.pk), "revision": item.number,
                                     "value": head.facts[key]}, f"the draft's {head.facts[key]}"
        if item.reference_id:
            reference = item.reference
    if reference is not None and (copied or {}).get(key, reference.facts.get(key)) not in (None, "", "?", "N/A"):
        value = reference.facts.get(key)
        field = s.field(key)
        if value and (key in families.reuse_fields(s.key) or (field is not None and field.access == "public")):
            return value, {"kind": "reference", "product": str(reference.item_id), "revision": reference.number,
                           "value": value}, f"{reference.item.material_id}'s {value}"
    return None, None, None


SUPPLIER_SAID = re.compile(r"\b(?:supplier|vendor|row|sheet|spec(?:ification)?|data\s*sheet)", re.I)


def _store_relative(ctx, conversation, s, item, parent, relative, stored, copied, reference, *, correction=False):
    derived, notes = {}, []
    for source_message, rel in relative:
        if not rel["field"]:
            continue
        f = s.field(rel["field"])
        value, base, said = _base_value(conversation, s, f.key, item, parent, stored, copied, reference,
                                        correction=correction, supplier=bool(SUPPLIER_SAID.search(source_message.text)),
                                        anchor=rel.get("anchor"))
        if value is None:
            notes.append(f"I can't keep the reference's {f.name}: there is no reference with a recorded {f.name}. "
                         f"Give the exact {f.name}." if rel.get("anchor") else
                         f"I can't work out “{rel['raw']}” because there's no current {f.name} yet. "
                         f"Give the exact {f.name}.")
            continue
        result = schema.apply_delta(value, rel["delta"])
        if result is None:
            notes.append(f"“{rel['raw']}” from {value} doesn't give a valid {f.name}. Give the exact value.")
            continue
        checked = proposals.check_update(ctx, s.key, item, {"field": f.key, "value": result, "origin": "supplied"})
        if not checked["ok"]:
            notes.append(f"I couldn't suggest the {f.name}: {checked['problem']}")
            continue
        binding = {"kind": "relative", "message": source_message.pk, "field": f.key, "span": rel["span"],
                   "delta": rel["delta"], "base": base, "value": result, "family": s.key}
        conversation.proposals.filter(kind="field", status="pending", field=f.key, draft_proposal=parent,
                                      base_number=item.number if item else None).update(status="stale")
        sign = "+" if not rel["delta"].startswith("-") else "−"
        proposals.store(conversation, "field", field=f.key, value=result, family=s.key, origin="supplied",
                        draft_proposal=parent, base_number=item.number if item else None,
                        source={"boundary": binding,
                                "relative": f"{value} {sign} {rel['delta'].lstrip('-')}{' mm' if f.unit else ''}",
                                **({"interpreted": True} if rel.get("interpreted") else {}),
                                **({"kept_from": said.rsplit("'s ", 1)[0]} if rel.get("anchor") else {})})
        unit = " mm" if f.unit else ""
        derived[f.key] = (result, f"the same as {said}{unit}" if rel.get("anchor") else
                          f"{said}{unit} {sign} {rel['delta'].lstrip('-')}{unit}")
        stored.pop(f.key, None)
    return derived, notes


# --------------------------------------------------------------------------------------------
# Corrections to a suggested or existing draft


def update(ctx, conversation, message, state, s, understood):
    from .engine import Result, load_state, outstanding
    values = {k: (message, c) for k, c in understood.claims.items() if not c.get("conflict")}
    questions = _questions(s, understood, values)
    suggestions = _choice_suggestions(s, understood, values)
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        item = services._lock(ctx.workspace, locked.item_id) if locked.item_id else None
        if state.draft and (item is None or item.number != state.draft["number"]):
            return Result("update", "The draft changed while I was working. Reload the page and try again.",
                          {"configured": True})
        parent = None if item else state.pending_create
        if item is None and parent is None:
            return None
        if item is not None and item.status in ("review", "approved"):
            return Result("update", f"{item.material_id} is {'in review' if item.status == 'review' else 'approved'}, "
                                    "so I can't suggest changes to it here. Ask the reviewer to return it, or start a "
                                    "new product.", {"configured": True})
        reference = item.reference if item else (parent.reference if parent and parent.reference_id else None)
        copied = copied_values(ctx, reference) if reference and item is None else {}
        replaced = set(conversation.proposals.filter(kind="field", status="pending", draft_proposal=parent,
                                                     base_number=item.number if item else None,
                                                     field__in=list(values)).values_list("field", flat=True))
        stored, skipped = _store(ctx, conversation, s, item, parent, values)
        back = [k for k in understood.restored if k not in values and copied.get(k)] if parent is not None else []
        withdrawn = [k for k in back if conversation.proposals.filter(
            kind="field", status="pending", draft_proposal=parent, base_number=None, field=k).update(status="stale")]
        supplier_text = ""
        if SUPPLIER_ASK.search(message.text):
            known = dict(copied)
            if item is not None:
                known.update({k: v for k, v in item.revisions.get(number=item.number).facts.items()
                              if v not in services.EMPTY})
            known.update({p.field: p.value for p in conversation.proposals.filter(
                kind="field", status="pending", draft_proposal=parent, base_number=item.number if item else None)})
            supplier_text = _store_supplier(ctx, conversation, s, item, parent, known)
        derived, more = _store_relative(ctx, conversation, s, item, parent,
                                        [(message, r) for r in understood.relative], dict(stored), copied, reference,
                                        correction=bool(re.search(r"\b(?:meant|instead|actually)\b", message.text, re.I)))
        skipped += more
    if supplier_text and not stored and not derived:
        info = outstanding(ctx, conversation, load_state(conversation))
        more = f" Still needed: {_join(s.field(k).name if s.field(k) else k for k in info['needed'])}." if info and info["needed"] else ""
        return Result("update", supplier_text + more, {"configured": True, "missing": info["needed"] if info else []})
    if back and not stored and not derived:
        kept = _join(_value_text(s, k, copied[k]) for k in back)
        return Result("update", (f"Okay, I've withdrawn that change: the new {s.label.lower()} keeps {kept} from "
                                 f"{reference.item.material_id}." if withdrawn else
                                 f"The new {s.label.lower()} already keeps {kept} from {reference.item.material_id}."),
                      {"configured": True})
    if not stored and not derived:
        said = [n[0].upper() + n[1:] + "." for n in understood.notes]
        text = " ".join(said + skipped + questions) or "Those values are already in the draft."
        return Result("update", text, {"notes": understood.notes, "configured": True, "suggestions": suggestions})
    parts = []
    if stored:
        parts.append(("Updated suggestion: " if replaced & stored.keys() else "Suggested: ")
                     + _join(_value_text(s, k, v) for k, v in stored.items()) + ".")
    for key, (value, base) in derived.items():
        parts.append(f"Suggested: {_value_text(s, key, value)} (calculated from {base}).")
    if parent is not None and copied:
        pending = {p.field: p.value for p in conversation.proposals.filter(kind="field", status="pending", draft_proposal=parent)}
        changed = {k for k, v in pending.items() if copied.get(k) != v}
        withheld = (families.dependents(s.key, changed & set(stored)) & set(copied)) - set(pending)
        if withheld:            # Session 27: "change it to brass": the stainless strength is not copied, and that is said now
            parts.append(_withheld_text(s, withheld, changed).strip())
    parts.append("Apply it under Suggested changes when you're ready.")
    info = outstanding(ctx, conversation, load_state(conversation))
    if info and info["needed"]:
        parts.append(f"Still needed: {_join(s.field(k).name if s.field(k) else k for k in info['needed'])}.")
    parts += questions
    return Result("update", " ".join(parts), {"notes": understood.notes + skipped, "configured": True,
                                              "missing": info["needed"] if info else [],
                                              "suggestions": suggestions})


# --------------------------------------------------------------------------------------------
# Supplier documents for configured families (Session 12)


def _asked_supplier(conversation, message, start):
    return any(SUPPLIER_ASK.search(m.text) for m in _messages_since(conversation, message, start))


def _usable(s, key):
    f = s.field(key)
    return f is not None and f.access != "restricted"


def _where(row):
    return f"page {row['page']}" if row.get("page") else f"row {row['row']}"


def _rejected_in(text, row, keys):
    """Session 29 (D-192): "60 long instead of 50", "not their 50": the employee's own words reject the row's value of every
    differing field. That row still gives the other values; the difference is recorded at apply (D-182)."""
    return bool(text) and all(re.search(
        rf"\b(?:not|instead\s+of|rather\s+than)\s+(?:the\s+|their\s+|the\s+supplier'?s\s+|the\s+sheet'?s\s+)?"
        rf"{re.escape(str(row['values'].get(k, '')))}(?![\d.])", text, re.I) for k in keys if row["values"].get(k))


def _supplier_match(ctx, s, wanted, text=""):
    """(row, conflicts, choices): the single confirmed supplier row that agrees with everything known,
    or the conflicts of the closest row, or several equally good rows to choose between."""
    from .. import sources
    rows = sources.configured_rows(ctx.workspace, s.key, {k: v for k, v in wanted.items() if _usable(s, k)},
                                   supplier=wanted.get("supplier_code", ""))
    if not rows:
        return None, [], []
    overridden = [r for r in rows if r["differ"] and r["agree"] and _rejected_in(text, r, r["differ"])]
    if len(overridden) == 1 and not any(not r["differ"] and r["agree"] for r in rows):
        return overridden[0], [], []
    agreeing = [r for r in rows if not r["differ"] and r["agree"]]
    conflicts = [r for r in rows if r["differ"]]
    if conflicts and (wanted.get("supplier_code") or not agreeing):
        return None, [(conflicts[0], k) for k in conflicts[0]["differ"]], []
    if not agreeing:
        # Session 29: "a new housing from the supplier's flange one" before any value is known: nothing can agree yet. The single
        # row of this family that does not disagree (and whose values carry every describing word) is the one meant.
        open_rows = [r for r in rows if not r["differ"]]
        described = re.search(r"\bthe\s+supplier'?s\s+((?:[\w-]+\s+){0,2}?[\w-]+)\s+(?:one|row|line)\b", text or "", re.I)
        words = {w.casefold() for w in re.findall(r"[A-Za-z]{3,}", described[1])} if described else set()
        if words:
            open_rows = [r for r in open_rows if all(w in " ".join(map(str, r["values"].values())).casefold() for w in words)]
        if len(open_rows) == 1 and re.search(r"\bsupplier", text or "", re.I):
            return open_rows[0], [], []
        return None, [], []
    best = agreeing if wanted.get("supplier_code") else [r for r in agreeing
                                                        if len(r["agree"]) == len(agreeing[0]["agree"])]
    fields = [f.key for f in s.fields if _usable(s, f.key)]
    if len(sources.distinct_values(best, fields)) > 1:
        first = best[0]
        second = next(r for r in best[1:] if len(sources.distinct_values([first, r], fields)) > 1)
        return None, [], [first, second]
    return best[0], [], []


def _supplier_miss(s, conflicts, choices):
    if choices:
        codes = {r["values"].get("supplier_code", "") for r in choices}
        where = _join(f"{row['name']} {_where(row)}" for row in choices)
        guidance = "Tell me the supplier code." if len(codes - {""}) > 1 else "Check the sources before using either."
        return f"Matching supplier rows disagree ({where}). {guidance}"
    if conflicts:
        row = conflicts[0][0]
        diffs = [f"{s.field(k).name} {row['values'][k]}" for _r, k in conflicts if s.field(k)]
        return (f"The closest supplier row ({row['name']} {_where(row)}) disagrees on {_join(diffs)}, so I didn't use it. "
                "Check which is right.")
    return f"No confirmed supplier document has a {s.label.lower()} row matching these details."


def _store_chosen_row(ctx, conversation, s, parent, source, known):
    """Continuation: values from the supplier row the employee chose while planning; only the named fields when any
    were named (they replace an earlier value), otherwise every usable value not already given."""
    from .. import sources
    found = sources.confirmed_row(ctx.workspace, source["document"], source["row"])
    if found is None:
        return "The supplier row chosen earlier is no longer a current confirmed row, so nothing was taken from it."
    row = {**found, "document": source["document"], "row": source["row"], "name": source.get("name", "")}
    only = source.get("fields")
    imported = {}
    for key, value in row["values"].items():
        if not _usable(s, key) or (only is not None and key not in only) or (only is None and key in known):
            continue
        checked = proposals.check_update(ctx, s.key, None, {"field": key, "value": value, "origin": "imported"})
        if not checked["ok"]:
            continue
        binding = {"kind": "source", "document": row["document"], "row": row["row"], "field": key, "value": value,
                   "family": s.key}
        conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                      base_number=None).update(status="stale")
        proposals.store(conversation, "field", field=key, value=value, family=s.key, origin="imported",
                        draft_proposal=parent, base_number=None,
                        source={"boundary": binding, "document": row["name"], "row": row["row"],
                                **({"local": True} if s.field(key).access != "public" else {})})
        imported[key] = value
    if not imported:
        return f"Supplier document {row['name']} {_where(row)} adds nothing new."
    return (f"From supplier document {row['name']} {_where(row)}: " + _join(_value_text(s, k, v) for k, v in imported.items())
            + ". Supplier values are suggestions until you verify them.")


def _store_supplier(ctx, conversation, s, item, parent, known):
    """Suggest values from the matching supplier row for fields not already known. Returns a sentence."""
    latest = conversation.messages.filter(author="employee").order_by("-pk").first()
    row, conflicts, choices = _supplier_match(ctx, s, known, latest.text if latest else "")
    if row is None:
        return _supplier_miss(s, conflicts, choices)
    imported = {}
    for key, value in row["values"].items():
        if key in known or not _usable(s, key):
            continue
        checked = proposals.check_update(ctx, s.key, item, {"field": key, "value": value, "origin": "imported"})
        if not checked["ok"]:
            continue
        binding = {"kind": "source", "document": row["document"], "row": row["row"], "field": key, "value": value,
                   "family": s.key}
        conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                      base_number=item.number if item else None).update(status="stale")
        proposals.store(conversation, "field", field=key, value=value, family=s.key, origin="imported",
                        draft_proposal=parent, base_number=item.number if item else None,
                        source={"boundary": binding, "document": row["name"], "row": row["row"],
                                **({"local": True} if s.field(key).access != "public" else {})})
        imported[key] = value
    agreed = [s.field(k).name for k in row["agree"] if s.field(k)]
    if not imported:
        return f"Supplier document {row['name']} {_where(row)} agrees with what's already there but adds nothing new."
    return (f"From supplier document {row['name']} {_where(row)}"
            + (f" (it matches the {_join(agreed)})" if agreed else "") + ": "
            + _join(_value_text(s, k, v) for k, v in imported.items())
            + ". Supplier values are suggestions until you verify them.")
