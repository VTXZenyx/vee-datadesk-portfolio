"""Catalogue questions answered from one typed query (Session 26, D-153).

`answer` is the only entry point. It reads the message with the business's own vocabulary (`desk/ai/query.py`), joins it
to the active search when the employee is refining one, runs the query over approved records and words the result. It
returns None whenever the reading is incomplete or the message belongs to another task, so no other path changes.
Read-only: nothing here creates, changes or selects a product.
"""
import re
from dataclasses import replace
from decimal import Decimal

from .. import finder
from . import query as q

SUPERLATIVE_OF = {"longer": "longest", "shorter": "shortest", "wider": "widest", "narrower": "narrowest", "thicker": "thickest",
                  "thinner": "thinnest", "bigger": "biggest", "larger": "largest", "smaller": "smallest", "max": "maximum",
                  "min": "minimum", "more": "highest", "higher": "highest", "fewer": "lowest", "less": "lowest", "lower": "lowest", "most": "highest",
                  "fewest": "lowest", "least": "lowest"}
CODE = re.compile(r"(?<![\w./-])(?=[\w./-]*\d)[A-Za-z0-9][\w./-]{3,}")
BACK = re.compile(r"^\W*(?:(?:ok(?:ay)?|right|now|so|and|actually|let'?s|can\s+(?:we|you))[\s,]+)*(?:go(?:ing)?\s+|get\s+|jump\s+|switch\s+)?"
                  r"back\s+to\s+(?P<list>[^,;:?]+?)(?:\s*[,;:]\s*|\s+[–-]+\s+|\s+(?:and|then)\s+)(?P<rest>.+)$", re.I | re.S)


IN_HAND = re.compile(r"\b(?:(?:i|we)\s*(?:was|were|'?d\s+been|had\s+been)\s+(?:doing|making|preparing|working\s+on|setting\s+up|creating|on|planning)|"
                     r"(?:i'?m|we'?re)\s+(?:doing|making|preparing|working\s+on|setting\s+up)|the\s+(?:new|draft)\s+(?:one|\w+)|"
                     r"the\s+(?:plan|product)|(?:my|our)\s+(?:new\s+)?\w+|where\s+(?:we|i)\s+(?:were|was|left\s+off))\b", re.I)


LIST_INTENTS = {"search", "closest", "list_extreme", "lookup", "previous_results", "compare", "which_field"}


def named_products(ctx, text, lexicons):
    """(items, unknown) for the product codes typed in the message. A grade or size is never a code."""
    from ..models import Item
    found, unknown = [], []
    for match in CODE.finditer(text):
        token = match[0].rstrip("./-")
        if any(q.squash(token) in w.values for w in lexicons.values()) or re.fullmatch(
                r"\d+(?:\.\d+)?(?:mm|cm|in)?|[mM]?\d+(?:\.\d+)?[xX]\d.*|\d+(?:\.\d+)?-\d+(?:\.\d+)?|\d+(?:\.\d+)?'?s", token):
            if not (token.isdigit() and len(token) >= 5):
                continue
        item = Item.objects.filter(workspace_id=ctx.workspace, material_id__iexact=token).first()
        if item is None:
            unknown.append(token)
        elif item not in found:
            found.append(item)
    return found, unknown


def _readings(text, lexicons, codes):
    readings = {k: q.read(text, w, codes) for k, w in lexicons.items()}
    if any(r.complete for r in readings.values()):
        return readings, text, {}
    shared = set.intersection(*(set(r.leftover) for r in readings.values())) if readings else set()
    fixed, repaired = q.repair(text, list(lexicons.values()), sorted(shared)) if shared else (text, {})
    if not repaired:
        return readings, text, {}
    return {k: q.read(fixed, w, codes) for k, w in lexicons.items()}, fixed, repaired


def interpret(ctx, text, state, only=None):
    """(reading, lexicons, merged query, kept conditions, repaired, scope) or None when the reading is not complete."""
    if len(text) > 400 or finder.approximate_in(text):
        return None
    lexicons = q.lexicon(ctx.workspace)
    if not lexicons:
        return None
    text = _other_family(_goes_with(ctx, _same_value(ctx, text, lexicons), lexicons), lexicons)
    items, unknown = named_products(ctx, text, lexicons)
    if unknown:
        return None
    codes = [i.material_id for i in items]
    if len(items) > 1:
        text = COMPARING.sub(" ", text)         # "X against Y - which is thicker?"
        text = re.sub(r"\b([a-z]+er)\s+than\b", r"\1", text, flags=re.I)       # "is X wider than Y?"
    pool = {k: w for k, w in lexicons.items() if not items or k in {i.family for i in items}}
    if len(pool) > 1 and items:
        return None
    matching = finder.MATCHING.search(text) if (state.configured_search and not items) else None
    if matching and re.search(r"match|go\s+with|suit", matching[0], re.I):
        text = text[:matching.start()] + " " + text[matching.end():]
    else:
        matching = None
    readings, text, repaired = _readings(text, pool, codes)
    complete = {k: r for k, r in readings.items() if r.complete}
    if not complete:
        return None
    previous = None if items else q.from_legacy(state.criteria, state.configured_search, lexicons)
    named = [k for k, r in complete.items() if r.family_named]
    if named:
        # "bearing housings": the family whose whole name was said. Another family named but not understood is not ours.
        if any(r.family_named and not r.complete and len(r.leftover) == 0 for r in readings.values()):
            return None
        chosen = named
    elif items:
        chosen = list(complete)
    elif previous and all(f in complete for f in previous.families):
        chosen = list(previous.families)
    else:
        chosen = [k for k, r in complete.items() if r.query.conditions or r.query.extreme or r.query.ask]
    if not chosen:
        return None
    reading = complete[chosen[0]]
    if any(complete[k].query.conditions != reading.query.conditions or complete[k].query.extreme != reading.query.extreme
           for k in chosen):
        # The same words mean different fields in different families: only a named family can settle that.
        usable = [k for k in chosen if complete[k].query.conditions]
        if len(usable) != 1:
            return None
        chosen, reading = usable, complete[usable[0]]
    query, kept = replace(reading.query, families=tuple(chosen)), []
    words = lexicons[chosen[0]]
    if previous and not items:
        lead = next(iter(q.leading_sizes(chosen[0])), None)
        stated = {c.field for c in reading.query.conditions}
        same_family = set(chosen) <= set(previous.families)
        asked_field = (state.last or {}).get("asked_field")
        if reading.bare and asked_field in words.fields and asked_field != lead and same_family and not reading.family_named and lead in stated:
            # "the 12.5s" straight after "what widths have we got?": the number is a width.
            conditions = tuple(replace(c, field=asked_field) if c.field == lead else c for c in reading.query.conditions)
            reading = replace(reading, query=replace(reading.query, conditions=conditions))
            query, stated = replace(query, conditions=conditions), {c.field for c in conditions}
        if matching and reading.family_named and not same_family:
            # "nuts to go with it": the choices both families record (thread, material, finish) are carried over.
            carried = [c for c in previous.conditions if c.op == "in" and c.field in words.fields and c.field not in stated and c.values
                       and isinstance(c.values[0], str) and set(c.values) <= words.recorded.get(c.field, set())]
            query, kept = replace(query, conditions=(*carried, *query.conditions)), carried
        fresh = lead in stated and len(stated) > 1 and not reading.refers_shown and not re.search(
            r"\bsame\b", text, re.I)         # Session 27.1: "now the same for 40, PT-B" keeps the type
        if reading.carries:
            carried = [c for c in previous.conditions if c.field in reading.carries and c.field in words.fields and (
                not c.values or isinstance(c.values[0], Decimal) or set(c.values) <= words.recorded.get(c.field, set()))]
            if len({c.field for c in carried}) != len(set(reading.carries)):
                return None
            query, kept = replace(query, conditions=(*carried, *query.conditions)), carried
        elif (same_family and not reading.family_named and not fresh) or (
                same_family and len(previous.families) > 1 and re.search(r"\b(?:just|only)\b", text, re.I)):
            # "just bolts" after a search over several families narrows it; the other conditions stay.
            query, kept = q.merge(previous, replace(reading, query=query), words)
            reading = replace(reading, merged=True)
    elif reading.carries:
        return None
    return reading, lexicons, replace(query, conditions=q.simplified(query.conditions)), kept, repaired, items


SAME_VALUE = re.compile(r"\b(?:the\s+)?same\s+(?P<field>[a-z]+(?:\s+[a-z]+){0,2})\s+as\s+(?P<code>(?=[\w./-]*\d)[A-Za-z0-9][\w./-]{3,})", re.I)
NEXT_ONE = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?|then|what(?:'s|\s+is|\s+about)?)[\s,]+)*(?:the\s+)?(?:next|second|one\s+after(?:\s+that)?)(?:\s+(?:one|longest|shortest|widest|narrowest|"
                      r"thickest|thinnest|biggest|largest|smallest|up|down|after\s+that))*\W*$", re.I)


def _next_in_order(ctx, ranked):
    """"and the next one up?" after the shortest: the next recorded value in the same direction, from the same search."""
    from .engine import Result
    lexicons, query = q.lexicon(ctx.workspace), q.load(ranked["query"])
    if query is None or any(f not in lexicons for f in query.families):
        return None
    words, key, sign, at = lexicons[query.families[0]], ranked["field"], ranked["sign"], Decimal(ranked["at"])
    if key not in words.fields:
        return None
    rest = [(q.decimal(r.facts.get(key)), r) for r in q.select(ctx.workspace, query)]
    rest = [(v, r) for v, r in rest if v is not None and (v < at if sign > 0 else v > at)]
    label = words.label_of(key)
    if not rest:
        return Result("list_extreme", f"That was the last one: no other recorded {label} in that search.", {"local_only": True, "ranked": ranked})
    best = (max if sign > 0 else min)(v for v, _r in rest)
    winners = [r for v, r in rest if v == best]
    codes = [r.item.material_id for r in winners]
    shown = "M" + q.plain(best) if key == "thread" else q.plain(best) + _unit(words, key)
    return Result("list_extreme", f"Next is {label} {shown}: {join(codes[:q.SHOWN])}" + (f" and {len(codes) - q.SHOWN} more" if len(codes) > q.SHOWN else "") + ".", {
        "results": [q.card(r, query.conditions) for r in winners[:q.SHOWN]], "subjects": [_focus(r) for r in winners[:q.SHOWN]],
        **({"focus": _focus(winners[0])} if len(winners) == 1 else {}), "ranked": {**ranked, "at": q.plain(best)}, "extreme_field": key,
        **q.to_legacy(query, lexicons)})


SHOW_THEM = re.compile(r"^\W*(?:(?:ok(?:ay)?|right|so|and|now|then|can\s+you|please|yes|yeah)[\s,]+)*(?:show|list|see|display|give)\s+(?:me\s+)?(?:them|those|these|the\s+list|the\s+results?)"
                       r"(?:\s+(?:all|to\s+me|then|again|please))*\W*$", re.I)
OTHER_END = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?|now|what(?:'s|\s+is|\s+about)?)[\s,]+)*(?:the\s+)?(?P<word>biggest|largest|smallest|highest|lowest)(?:\s+(?:one|then))*\W*$", re.I)
OTHERS_LIKE = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?)[\s,]+)*(?:(?:do|have|are|is|got)\s+(?:we|there|you)?\s*(?:have|got)?\s*)?(?:any(?:thing)?|some(?:thing)?|what|which)?\s*(?:others?|else|more|similar)?\s*"
                         r"(?:ones?|products?)?\s*(?:is|are)?\s*(?:like|similar\s+to|the\s+same\s+(?:size\s+)?as)\s+(?:it|that|this)(?:\s+one)?\W*$", re.I)
LEFT = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?|now|then)[\s,]+)*(?:how\s+many|what|which(?:\s+ones)?)(?:'s|\s+is|\s+are|\s+does\s+that|\s+do\s+we|\s+have\s+we|\s+have)?"
                  r"(?:\s+(?:that|we|there|got|have))*\s+(?:left|remain(?:s|ing)?|leave[sd]?)(?:\s+(?:now|then|over))?\W*$", re.I)


def _other_family(text, lexicons):
    """"nuts for M8 bolts", "a washer to fit an M16 bolt": the second family only says what the first one goes with; the value stays."""
    names = {n: k for k, w in lexicons.items() for n in (*w.names, w.plural)}
    any_name = "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True))
    match = re.search(rf"\b(?P<a>{any_name})s?\b[^,;?]*?\b(?P<link>for|fits?|suits?|on|onto|with)\s+(?:(?:an?|the|our|my|some)\s+)?(?P<value>[\w.]+)\s+(?P<b>{any_name})s?\b", text, re.I)
    if not match or names.get(match["a"].lower()) == names.get(match["b"].lower()):
        return text
    words = lexicons[names[match["a"].lower()]]
    if not any(words.fields[n][1] == "choice" for n, _v in words.values.get(q.squash(match["value"]), ())):
        return text
    return text[:match.start("b")] + text[match.end("b"):].lstrip("s")


GOES_WITH = re.compile(r"\b(?:to\s+)?(?P<link>match(?:es|ing)?|go(?:es)?\s+with|for|fits?|suits?)\s+(?:(?:a|an|the|our)\s+)?(?P<code>(?=[\w./-]*\d)[A-Za-z0-9][\w./-]{3,})", re.I)


def _goes_with(ctx, text, lexicons):
    """"a washer to match BLT-1": the choices both families record (the thread; for "match", also material and finish) come from the
    named product. Nothing is said about fit beyond those recorded values."""
    match = GOES_WITH.search(text)
    rev = q.released_revisions(ctx.workspace).filter(item__material_id__iexact=match["code"].rstrip(".")).first() if match else None
    if rev is None or rev.item.family not in lexicons:
        return text
    named = [w for k, w in lexicons.items() if k != rev.item.family and q.read(text[:match.start()], w).family_named]
    if len(named) != 1:
        return text
    shared = [rev.facts[k] for k, (_l, type_, _u, _a) in named[0].fields.items() if type_ == "choice" and rev.facts.get(k) in named[0].recorded.get(k, ())
              and k in lexicons[rev.item.family].fields]
    if not shared:
        return text
    if not re.match(r"match|go", match["link"], re.I):
        shared = shared[:1]
    return f"{text[:match.start()]} in {', '.join(shared)} {text[match.end():]}"


def _same_value(ctx, text, lexicons):
    """"nuts in the same finish as BLT-1": the named product's own recorded value is the condition."""
    match = SAME_VALUE.search(text)
    rev = q.released_revisions(ctx.workspace).filter(item__material_id__iexact=match["code"].rstrip(".")).first() if match else None
    words = lexicons.get(rev.item.family) if rev is not None else None
    key = words.aliases.get(tuple(match["field"].lower().split())) if words is not None else None
    value = rev.facts.get(key) if key else ""
    if words is not None and match["field"].lower() in ("size", "sizes", "dimensions"):
        # "what else is the same size as X": every recorded dimension of X.
        sizes = [f"{words.label_of(k)} {rev.facts[k]}" for k in words.leading if words.fields[k][1] == "decimal" and q.decimal(rev.facts.get(k)) is not None]
        return f"{text[:match.start()]}{', '.join(sizes)}{text[match.end():]}" if sizes else text
    if value in (None, "", "?", "N/A"):
        return text
    said = value if words.fields[key][1] not in ("decimal", "integer") else f"{words.label_of(key)} {value}"
    return f"{text[:match.start()]}{said}{text[match.end():]}"


# Session 27: wording whose every word DataDesk knows but whose sense it can miss. With live AI the model reads these: two separate
# "which" questions, a general question about kinds of thing ("is a set screw the same as a bolt?"), and "which ones" when the
# talk was about something and no list is on screen.
TWO_QUESTIONS = re.compile(r"\b(which|who|where|why)\b.+\b(?:and|or)\s+\1\b", re.I)
GENERAL_KIND = re.compile(r"^\W*(?:(?:so|and|ok(?:ay)?|hey)[\s,]+)*(?:is|are|does|do|can)\s+(?:an?\s+)?[a-z][a-z -]{2,40}\s+(?:the\s+same|just|actually|really|basically|like|better|"
                          r"a\s+(?:type|kind|sort))\b", re.I)
THOSE_TALKED_OF = re.compile(r"\b(?:which|what|any|some|those|these|them|the)\s+ones?\b|\bthose\b|\bthem\b|\bone\b", re.I)


ELLIPTICAL = re.compile(r"^\W*(?:(?:ok(?:ay)?|and|right|so|cool|thanks|ta)[\s,]+)*(?:what|how)\s+about\b|^\W*and\s+(?:for|what|the|how)\b", re.I)


MEANING = re.compile(r"\bwhat(?:'s|\s+is|\s+are|\s+would)\s+(?:an?\s+|the\s+)?[a-z][a-z -]{2,40}?\s+(?:(?:actually|really|even|exactly)\s+)*(?:(?:used\s+)?for|do|good\s+for)\W*$|"
                     r"\bwhat(?:'s|\s+does|\s+do|\s+is)\s+(?:an?\s+|the\s+)?\S+(?:\s+\S+)?\s+(?:(?:actually|really|even|exactly)\s+)*(?:mean|tell\s+(?:me|us|you)|stand\s+for|indicate|"
                     r"signify|refer\s+to)\b", re.I)


TRUSTED = re.compile(r"\bhow\b.{0,15}\b(?:know|sure|certain|trust)\b.*\b(?:right|correct|true|trust|rely|accurate)\b|\bhow\s+(?:sure|certain)\b", re.I)
ANY_VALUE = re.compile(r"^\W*(?:(?:actually|ok(?:ay)?|no|well|or|right|hmm+|sorry|and|then)[\s,]+)*(?:in\s+)?(?:any|all|every|whatever)\s+(?P<what>[a-z]+)s?(?:\s+(?:is\s+fine|will\s+do|then|please|would\s+do|is\s+ok))?\W*$", re.I)
KINDS_APART = re.compile(r"\bdifference\s+between\s+(?:an?\s+)?(?!(?:our|the|these|those|them|my)\b)[a-z][a-z -]+\s+and\s+(?:an?\s+)?[a-z][a-z -]+\W*$", re.I)


def needs_reading(text, state, conversation):
    if KINDS_APART.search(text) and not re.search(r"\d", text) and not state.results:
        return True             # "what's the difference between open and sealed bearings?" asks about the kinds, not two records
    if MEANING.search(text):
        return True             # "what does A4-80 actually tell me?" asks what the value means, not which products have it
    last = conversation.messages.filter(author="assistant").order_by("-pk").first()
    said = (last.data or {}) if last is not None else {}
    if said.get("worded_by") == "ai" and (ELLIPTICAL.search(text) or ("?" in last.text and len(text.split()) <= 5)):
        return True             # "what about for the 17s?" continues what the model worked out, not only its last filter
    talked = said.get("intent") == "conversation"
    if re.match(r"\W*(?:any|all|every)\s+(?:length|size|thread|finish|material|grade|bore|width|type|colou?r)s?\W*$", text, re.I):
        return True             # "any length" takes a condition away
    return bool(TWO_QUESTIONS.search(text) or (GENERAL_KIND.search(text) and not re.search(r"\d", text))
                or (talked and THOSE_TALKED_OF.search(text)))


def answer(ctx, conversation, message, state, u, led=False):
    """A Result for a catalogue question DataDesk fully understood, or None."""
    from .engine import Result
    text = message.text
    if u is not None and u.intent == "restricted":
        return None             # "what did we pay the supplier for that?" is refused, not looked up
    from .intent import CORRECTION_PAIR
    if (state.planned or state.pending_create or state.draft) and CORRECTION_PAIR.search(text) and "?" not in text:
        return None             # Session 29: "actually make it 7, not 6.5" corrects the plan; it is not a search for "not 6.5"
    if re.search(r"\b(?:remove|drop|clear|reset|take\s+off)\b.{0,30}\bfilters?\W*$", text, re.I) and not (state.criteria or state.configured_search):
        return None             # nothing to remove; "remove the zinc filter" is not a search for everything but zinc
    if state.focus and state.focus.get("id") and not (state.planned or state.pending_create or state.draft) and re.match(
            r"^\W*(?:(?:ok(?:ay)?|right|and|so|then|yeah|yes)[\s,]+)*(?:the\s+)?same\s+\w+\s+(?:again\s+)?but\b", text, re.I) and "?" not in text:
        return None             # "ok same bearing but C3": the product on screen with one change, not a search
    if TRUSTED.search(text):
        return None             # "how do I know the 8 mm on X is right?" is about trust, not a value to look up
    freed = ANY_VALUE.match(text)
    if freed and (state.criteria or state.configured_search) and not (state.draft or state.pending_create or state.planned):
        lexicons = q.lexicon(ctx.workspace)
        active = q.from_legacy(state.criteria, state.configured_search, lexicons)
        words = lexicons.get(active.families[0]) if active is not None and len(active.families) == 1 else None
        said = q.squash(freed["what"])
        fields = {c.field for c in active.conditions if said in q.squash(words.label_of(c.field)) or said in {q.squash(" ".join(a) if isinstance(a, tuple) else a) for a in words.fields[
            c.field][3]}} if words is not None else set()
        if len(fields) == 1:
            return run_conditions(ctx, state, words.key, [], None, True, fields)      # Session 27.1: "actually any material"
    if led and needs_reading(text, state, conversation):
        return None
    if state.focus is None and len(state.results) == 1 and state.results[0].get("id") and not (state.draft or state.pending_create or state.planned):
        state = replace(state, focus={k: state.results[0].get(k) for k in ("id", "material_id", "family", "number")})      # the one product on screen
    previous = (state.last or {}).get("extreme_field")
    if previous and (state.last or {}).get("intent") == "list_extreme" and OTHER_END.match(text) and (state.criteria or state.configured_search):
        # "and the smallest?" right after "the biggest rod size": the same recorded value, the other end.
        words = next((w for w in q.lexicon(ctx.workspace).values() if previous in w.fields and w.key == ((state.results or [{}])[0].get("family"))), None)
        if words is not None:
            found = _answer(ctx, conversation, message, state, f"{OTHER_END.match(text)['word']} {words.fields[previous][3][0]}")
            if found is not None:
                return found
    if state.focus and state.focus.get("material_id") and not (state.draft or state.pending_create or state.planned) and OTHERS_LIKE.match(text):
        # "any others like it?": the approved products with every recorded size of the one on screen.
        text = f"which others are the same size as {state.focus['material_id']}"
        found = _answer(ctx, conversation, message, state, text)
        if found is not None:
            return found
    if LEFT.match(text) and not (state.draft or state.pending_create or state.planned) and (state.criteria or state.configured_search):
        return _answer(ctx, conversation, message, state, "how many are those?")     # "what's left?" after narrowing a list
    ranked = (state.last or {}).get("ranked")
    if ranked and NEXT_ONE.match(text):
        found = _next_in_order(ctx, ranked)
        if found is not None:
            return found
    if SHOW_THEM.match(text) and not (state.draft or state.pending_create or state.planned):
        lexicons = q.lexicon(ctx.workspace)
        active = q.from_legacy(state.criteria, state.configured_search, lexicons)
        rows = q.select(ctx.workspace, active) if active is not None and active.conditions else []
        if rows:
            return _compose(q.Reading(active), active, lexicons[active.families[0]], rows, [], lexicons, Result)
    back = BACK.match(text)
    from .requests import RECAP
    if back and (state.planned or state.pending_create) and RECAP.search(back["rest"]):
        return None             # "back to the bolt, what have we got so far?": the product in progress, not a list
    if back and (state.planned or state.pending_create or state.draft) and IN_HAND.search(back["list"]):
        return None             # Session 28: "back to the seal I was doing, where were we?" is the product in progress
    if back:
        restored = _restore(ctx, back["list"], state)
        if restored is not None:
            rest = _answer(ctx, conversation, message, replace_state(state, restored), back["rest"])
            if rest is not None:
                source, rows, criteria, configured = restored
                rest.data.setdefault("results", rows)
                if not ({"search_criteria", "configured_search"} & set(rest.data)):
                    rest.data.update({"results": rows, "restored_search": source, "search_criteria": criteria,
                                      "configured_search": configured})
                return rest
        else:
            # The list named is not one of the lists kept with this conversation: it is searched for again, then asked about.
            again = _answer(ctx, conversation, message, replace(state, criteria=None, configured_search=None, results=[], focus=None, compared=[],
                                                               planned=None, pending_create=None, last={}), back["list"], browse=True)
            if again is not None and again.data.get("results"):
                asked = replace(state, criteria=again.data.get("search_criteria"), configured_search=again.data.get("configured_search"),
                                results=again.data["results"], focus=None, compared=[], last={"intent": "search"})
                rest = _answer(ctx, conversation, message, asked, back["rest"])
                if rest is not None:
                    rest.data.setdefault("results", again.data["results"])
                    for key in ("search_criteria", "configured_search"):
                        if key in again.data and not ({"search_criteria", "configured_search"} & set(rest.data)):
                            rest.data[key] = again.data[key]
                    return rest
        from .requests import asks_only
        if asks_only(back["rest"]):
            return None if not (state.planned or state.pending_create) else Result(
                "clarify", "I couldn't place that list. Say what to look for again, for example the size and the type, and I'll answer from it. Your "
                           "current work is unchanged.", {"aside": True, "local_only": True})
        return None
    result = property_classes(message) or total_count(ctx, message) or common_value(ctx, message, state) or several(ctx, conversation, message, state, u) or export_request(ctx, message, state) or wording_question(ctx, message, state)
    if result is not None:
        return result
    in_use = documents_in_use(ctx, message)
    if in_use is not None:
        return in_use
    item = supplier_item_question(ctx, message)
    if item is not None:
        return item
    against = against_supplier(ctx, message, state)
    if against is not None:
        return against
    if SUPPLIER.search(text):
        from .requests import asks_only
        if (state.draft or state.pending_create or state.planned) and (state.last or {}).get("intent") not in LIST_INTENTS and not asks_only(text):
            return None
        active = q.from_legacy(state.criteria, state.configured_search, q.lexicon(ctx.workspace))
        shared = tuple(c for c in active.conditions if c.op != "not_in") if active else ()
        found = supplier_question(ctx, message, state)
        if found is None and shared and not USING.search(text) and re.search(r"\b(?:one|ones|any|that|those|these|them|it|same|some)\b", SUPPLIER.sub(" ", text), re.I):
            # "does the supplier have one?" after a search: the same conditions, in the supplier documents.
            found = supplier_question(ctx, message, state, text="supplier", shared=shared, families=active.families)
        return found
    if re.search(r"\b(?:separat\w+|apart|differ\w*|compar\w+|versus|vs?|between)\b", text, re.I) and not SUPPLIER.search(text):
        items, unknown = named_products(ctx, text, q.lexicon(ctx.workspace))
        if len(items) == 2 and not unknown and not re.search(r"\b(?:" + "|".join(q.EXTREMES) + r")\b", text, re.I):
            # "what separates X from Y?": two typed codes and any word of comparing.
            from .engine import compare
            return compare(ctx, conversation, message, state, replace(u, intent="compare", reason="comparison phrase", targets=[
                {"id": str(i.pk), "material_id": i.material_id, "family": i.family, "number": i.number} for i in items]))
    across = differences_across(ctx, message, state) or None
    if across is not None:
        return across
    pair = compared_products(ctx, message, state)
    if isinstance(pair, Result):
        return pair
    if pair:
        from .engine import compare
        return compare(ctx, conversation, message, state, replace(u, intent="compare", targets=pair, reason="described comparison"))
    return _answer(ctx, conversation, message, state, text, led=led) or _partly(ctx, message, state, u, led)


OTHER_TASK = re.compile(r"\b(?:price\w*|cost\w*|cheap\w*|expensive|margin|discount|approv\w*|verif\w*|submit\w*|export\w*|delet\w*|suitab\w*|suit|"
                        r"compatible|equivalent|interchangeable|replace\w*|compare\w*|differ\w*|versus|issues?|problems?|convention\w*|missing|"
                        r"description|drawing|notes?|revision|history|why|where|who|when|explain|email|order)\b", re.I)


# An unknown word that may turn a condition round ("leave", "avoid", "sick of"): the list is never guessed.
TURNING = re.compile(r"\b(?:out|leave|avoid|hate|never|stop|against|rid|away|forget|sick|tired|off|unless|rather|opposite|reverse|instead)\b", re.I)


# Words about the employee's situation, never about the product.
AROUND_WORK = frozenset("""customer customers client clients job jobs order urgent urgently soon wants want wanted asking asked after boss workshop guy guys person
someone somebody quote full complete today tomorrow please hoping hope think thinking guess believe suppose handy around possible possibly preferably ideally
one two three four five six couple few""".split())


ABOUT_RECORDS = re.compile(r"\b(?:info|information|details?|data|fields?|columns?|attributes?)\b", re.I)


def _partly(ctx, message, state, u, led=False):
    """A search with a condition the older searches can't hold (an exclusion, either/or, an extreme) and a word DataDesk does
    not know. The understood conditions are applied as said and the unknown words are named: an exclusion never falls
    through to a search that would apply it the wrong way round."""
    from .engine import Result
    from .requests import STRONG
    text = message.text
    if led:
        return None             # Session 27: a message DataDesk only partly understands is the model's to read
    if u.intent not in ("search", "closest", "unclear", "lookup", "general", "off_topic", "casual") or len(text) > 300 or STRONG.search(text) \
            or OTHER_TASK.search(text) or state.draft or state.pending_create or state.planned or finder.approximate_in(text):
        return None
    lexicons = q.lexicon(ctx.workspace)
    items, unknown = named_products(ctx, text, lexicons)
    if items or unknown:
        return None
    readings = {k: q.read(text, w) for k, w in lexicons.items()}
    previous = q.from_legacy(state.criteria, state.configured_search, lexicons)
    chosen = [k for k, r in readings.items() if r.family_named] or (list(previous.families) if previous else []) or [
        k for k, r in readings.items() if r.query.conditions]
    if len(chosen) > 1:         # the family whose vocabulary explains most of the message
        fewest = min(len(readings[k].leftover) for k in chosen)
        chosen = [k for k in chosen if len(readings[k].leftover) == fewest]
    if len(chosen) != 1:
        return None
    family = chosen[0]
    reading, words = readings[family], lexicons[family]
    said = reading.query
    if sum(1 for r in readings.values() if r.family_named) > 1:
        return None             # "which housing suits a 25 bore bearing?": two product types, and the size belongs to one of them
    if reading.bare and family not in q.BUILT_IN and not led and u.intent in ("search", "unclear"):
        number = re.search(r"(?<![\w.-])(\d+(?:\.\d+)?)\s*(?:mm\s+)?([a-z]+)", q.normalise(text))
        if number and number[2] in reading.leftover:
            # "a housing for a 20 shaft": the number measures something housings don't record; it is never taken for another size.
            sizes = [words.label_of(k) for k in words.leading]
            return Result("clarify", f"I can't tell which {words.label} size “{number[1]} {number[2]}” is. {words.plural.capitalize()} record "
                                     f"{join(sizes)}. Which one do you mean?", {"local_only": True, "suggestions": [
                                         f"{words.plural.capitalize()} with {s} {number[1]}" for s in sizes[:3]]})
    beyond = any(c.op == "not_in" or (c.op == "in" and len(_values(c.values)) > 1) for c in said.conditions)
    unknown_words = [w for w in reading.leftover if w not in AROUND_WORK]
    # Session 26: an ordinary search with a word DataDesk doesn't record ("bearings with brass cages") listed everything as if the word
    # had been used. The list is still shown, with the words it was not filtered by.
    # With live AI the model reads such a message instead.
    unclear_list = previous is None and bool(state.criteria or state.configured_search)
    plain_search = not led and not unclear_list and (previous is None or said.conditions) and u.intent in ("search", "unclear") and not ABOUT_RECORDS.search(text) and reading.family_named and not said.ask and not said.count and unknown_words and all(
        w.isalpha() for w in reading.leftover) and len(unknown_words) <= 4 and not TURNING.search(" ".join(reading.leftover)) and not reading.carries
    if plain_search:
        before = next((m for m in re.finditer(r"\b([a-z]+)\s+(?:(?:me|us|you|the|any|those|all|of|on|for|with)\s+){1,3}([a-z0-9.-]+)\s*(?:ones?|stuff|type)?\b", q.normalise(text)) if m[1] in unknown_words
                       and (words.values.get(q.squash(m[2])) or words.words.get(m[2]))), None)
        if before:
            # "steel washers bar the black ones": an unknown word directly in front of a value may mean "not". Asked, never guessed.
            return Result("clarify", f"Do you want only {before[2]}, or everything except {before[2]}? I don't know “{before[1]}” here.",
                          {"local_only": True, "suggestions": [f"{words.plural.capitalize()} in {before[2]}", f"{words.plural.capitalize()} but not {before[2]}"]})
    if reading.complete or said.extreme or not (plain_search or (beyond and said.conditions)):
        return None
    ignored = [w for w in reading.leftover if w.isalpha()]
    if len(ignored) != len(reading.leftover) or len(ignored) > 4 or TURNING.search(" ".join(ignored)):
        excluded = [c for c in said.conditions if c.op == "not_in"]
        return Result("clarify", f"I want to get that right: you don't want {describe(excluded, words).replace(' not ', ' ')}, but I couldn't read the "
                                 f"rest. Could you give the {words.label} details on their own, for example the size and the material?",
                      {"local_only": True}) if excluded else (Result(
                          "clarify", f"I'm not sure whether you want {describe(said.conditions, words)} or everything else. Could you say it another way, "
                                     f"for example “only” or “not”?", {"local_only": True}) if TURNING.search(" ".join(reading.leftover)) else None)
    query = said
    if previous is not None and previous.families == (family,) and not reading.family_named:
        query, _kept = q.merge(previous, reading, words)
    revisions = q.select(ctx.workspace, query)
    ignored = [w for w in ignored if w not in AROUND_WORK]
    note = f" I didn't use {join([f'“{w}”' for w in ignored])}: {'that isn’t' if len(ignored) == 1 else 'those aren’t'} recorded for {words.plural}." \
        if ignored else ""
    result = _compose(reading, query, words, revisions, [], lexicons, Result) if revisions else _nothing(
        ctx, reading, query, words, [], Result)
    result.text += note
    result.data.pop("plain_list", None)
    return result


SPOKEN_CHANGE = re.compile(r"\b(?:(?:by\s+)?(?:a\s+)?(?:half|quarter|third)(?:\s+(?:an?|of\s+an?))?(?:\s+(?:mil|mm|millimet\w+|inch))?|twice(?:\s+as\s+\w+)?|double(?:\s+the\s+\w+)?|"
                           r"(?:two|three|four|five|six|seven|eight|nine|ten)\s+(?:mil|mm|millimet\w+)?\s*(?:less|more|longer|shorter|wider|narrower|thicker|thinner|bigger|smaller))\b", re.I)


def disclose_change(message, text, data):
    """A change said in words ("half a mil less", "twice as long") that DataDesk did not calculate is named, never left out silently."""
    match = SPOKEN_CHANGE.search(message.text)
    if not match or data.get("intent") not in ("create", "update") or data.get("worded_by") == "ai" or re.search(r"calculated|How much|couldn't", text):
        return text, data
    return f"{text} I didn't use “{match[0].strip()}”: give the new size or the change as a number, for example “width 0.5 mm less”.", data


def guard_refinement(ctx, message, before, text, data):
    """A short follow-up DataDesk could not fully read never silently loosens the search it refines ("only the 78 ODs" had dropped the
    grade). If the new list breaks an earlier condition the message doesn't restate, the employee is asked and the list stays."""
    if data.get("intent") not in ("search", "closest") or data.get("worded_by") == "ai" or before.draft or before.planned \
            or before.pending_create or len(message.text.split()) > 8:
        return text, data
    lexicons = q.lexicon(ctx.workspace)
    previous = q.from_legacy(before.criteria, before.configured_search, lexicons)
    if previous is None or len(previous.families) != 1 or not previous.conditions or previous.families[0] not in lexicons:
        return text, data
    family = previous.families[0]
    reading = q.read(message.text, lexicons[family])
    rows = data.get("results") or []
    if reading.complete or reading.family_named or (not rows and reading.query.conditions) or {r.get("family") for r in rows} - {family} or any(
            q.read(message.text, w).family_named for w in lexicons.values()) or not re.search(r"\b(?:only|just|ones?|those|them|these|also|and|with)\b", message.text, re.I):
        return text, data
    stated = {c.field for c in reading.query.conditions} | set(reading.query.ask)
    kept = [c for c in previous.conditions if c.field not in stated]
    facts = {str(r.item_id): r.facts for r in q.rows_of(ctx.workspace, family).filter(item_id__in=[r["id"] for r in rows])}
    if rows and all(c.holds(facts.get(str(r["id"]), {}).get(c.field)) for r in rows for c in kept):
        return text, data
    return (f"I couldn't read that well enough to narrow your list, so it is unchanged: {lexicons[family].plural} with {describe(previous.conditions, lexicons[family])}. "
            f"Say the detail with its name, for example “{lexicons[family].label_of(lexicons[family].leading[-1])} 10”.",
            {"intent": "clarify", "results": before.results, "worded_by": "local", "local_only": True, "guard": "refinement",
             **({"search_criteria": before.criteria} if before.criteria else {}), **({"configured_search": before.configured_search} if before.configured_search else {})})


def disclose_unused(ctx, message, text, data):
    """The last check on a list DataDesk worded itself: a size the employee typed that the reply neither used nor mentioned is named."""
    if data.get("intent") in ("search", "closest", "lookup") and data.get("worded_by") == "ai" and data.get("results") and len(message.text.split()) <= 5 \
            and re.match(r"\W*\S*\d", message.text):
        # Session 27.1: "m10x40 8.8 zn": the model never saw "zn" (an unknown word stays private) and presented a galvanised bolt as the answer.
        from . import vocabulary
        readings = [q.read(message.text, w) for w in q.lexicon(ctx.workspace).values()]
        unread = [w for w in dict.fromkeys(readings[0].leftover if readings else ()) if all(w in r.leftover for r in readings) and w.isalpha() and 1 < len(w) < 12
                  and w not in AROUND_WORK and w not in vocabulary.WORDS and w not in text.lower()]
        if unread and any(r.query.conditions for r in readings):
            return f"{text}\n\nI don't know {join([f'“{w}”' for w in unread])}, so it isn't part of this search.", data
        return text, data
    if data.get("intent") not in ("search", "closest") or data.get("worded_by") == "ai" or not data.get("results"):
        return text, data
    said = re.sub(r"(?<![\w-])(?=[\w./-]*[A-Za-z])[\w./-]*\d[\w./-]*", " ", q.normalise(message.text))
    numbers = [n for n in dict.fromkeys(re.findall(r"(?<![\w.-])\d+(?:\.\d+)?(?![\w-])", said)) if not re.search(
        rf"(?<![\d.]){re.escape(n)}(?![\d])", text) and not re.search(rf"\b(?:first|top|last)\s+{re.escape(n)}\b", said)]
    if re.search(r"\b(?:inch|inches|cm|m)\b|\"", said):
        numbers = []
    if not numbers:
        from . import vocabulary
        lexicons = q.lexicon(ctx.workspace)
        readings = [q.read(message.text, w) for w in lexicons.values()]
        if any(r.family_named for r in readings) or not any(r.query.conditions for r in readings) or any(r.complete for r in readings):
            return text, data
        words = [w for w in dict.fromkeys(readings[0].leftover) if all(w in r.leftover for r in readings) and w.isalpha() and len(w) > 3
                 and w not in AROUND_WORK and w not in vocabulary.WORDS and w not in text.lower()]
        return (f"{text} I didn't use {join([f'“{w}”' for w in words])}: it isn't a product type or value recorded here." if words else text), data
    return (f"I couldn't tell which detail {join([f'“{n}”' for n in numbers])} is, so this list isn't filtered by it. Say it with its name, for example "
            f"“length {numbers[0]}”. {text}", data)


def guard_exclusions(ctx, message, text, data):
    """The last check on every path, live or local: a list that answers the employee's search never contains a value the
    employee excluded. If one does, DataDesk asks instead of showing it."""
    from .criteria import negated_values
    rows = data.get("results") or []
    if data.get("intent") not in ("search", "closest") or not rows or not q.NEGATIONS.search(q.normalise(message.text)):
        return text, data
    for family in {r.get("family") for r in rows} - {None, ""}:
        for key, values in negated_values(message.text, ctx.workspace, family).items():
            folded = {v.casefold() for v in values}
            shown = [r for r in rows if r.get("family") == family and str(
                (r.get("facts") or {}).get(key) or (r.get("dimensions") or {}).get(key) or r.get(key) or "").casefold() in folded]
            if shown:
                kept = {k: v for k, v in data.items() if k not in ("results", "search_criteria", "configured_search", "ranking",
                                                                  "suggestions", "focus", "plain_list", "total")}
                return (f"You asked me to leave out {join(sorted(values))}, and I couldn't read the rest of that well enough to be sure of "
                        "the list. Could you give just the product, its size and what to leave out?",
                        {**kept, "intent": "clarify", "worded_by": "local", "local_only": True, "guard": "exclusion"})
    return text, data


KINDS = re.compile(r"\b(?:what|which)\s+(?:all\s+)?(?:(?:product\s+)?(?:types?|kinds?|sorts?|families|categories|lines?)(?:\s+of\s+(?:products?|things?|parts?|items?|stuff))?|products?)\b"
                   r"(?!\s+(?:is|are|was|has|have)\s+(?:it|that|this|the|a)\b)")


BOLT_CLASSES = ("4.6", "4.8", "5.6", "5.8", "6.8", "8.8", "9.8", "10.9", "12.9")
CLASS_QUESTION = re.compile(r"(?<![\d.])(?P<a>\d{1,2}\.\d)(?![\d.]).{0,40}?\b(?:stronger|weaker|higher|lower|harder|better|tougher|than|versus|vs|or|"
                            r"compared?\s+(?:to|with)|differ\w*)\b.{0,20}?(?<![\d.])(?P<b>\d{1,2}\.\d)(?![\d.])", re.I)


def property_classes(message):
    """Session 28: "is a 10.9 stronger than an 8.8?" is trade knowledge with fixed nominal figures (ISO 898-1): the first number times
    100 is the tensile strength in MPa, and the second is the yield ratio. The model cannot see the numbers (they are masked)."""
    from .engine import Result
    found = CLASS_QUESTION.search(message.text)
    if not found or found["a"] not in BOLT_CLASSES or found["b"] not in BOLT_CLASSES or found["a"] == found["b"]:
        return None
    if not re.search(r"\b(?:strong\w*|weak\w*|strength|tensile|yield|harder|tougher|better|higher|lower|differ\w*|compare\w*|versus|vs)\b",
                     message.text, re.I):
        return None
    def figures(c):
        whole, ratio = c.split(".")
        tensile = int(whole) * 100
        return tensile, tensile * int(ratio) // 10
    (ta, ya), (tb, yb) = figures(found["a"]), figures(found["b"])
    stronger = found["a"] if ta > tb else found["b"]
    return Result("general", f"General background (not company data): property class {found['a']} means a nominal tensile strength of {ta} MPa "
                             f"and a yield strength of {ya} MPa; {found['b']} means {tb} MPa and {yb} MPa. So {stronger} is the stronger class. "
                             "Whether a class suits a joint depends on its design and the standard or drawing that applies.",
                  {"local_only": True, "aside": True})


def total_count(ctx, message):
    """"how many products have we got altogether?": every family with its number of approved products."""
    from .engine import Result
    text = q.normalise(message.text)
    kinds = KINDS.search(text)
    if not kinds and (not q.COUNT.search(text) or not re.search(r"\b(?:products?|items?|parts?|things?)\b", text)):
        return None
    rest = [t for t in q.TOKEN.findall(KINDS.sub(" ", q.COUNT.sub(" ", text))) if t not in q.FUNCTION_WORDS]
    if rest:
        return None
    lexicons = q.lexicon(ctx.workspace)
    counts = [(w, q.rows_of(ctx.workspace, k).count()) for k, w in lexicons.items()]
    total = sum(n for _w, n in counts)
    return Result("search", f"There are {total} approved products in use: {join([f'{n} {w.label if n == 1 else w.plural}' for w, n in counts])}.",
                  {"local_only": True})


COMMON = re.compile(r"\b(?:commonest|most\s+(?:common|popular|usual|typical)|(?:use|used|have|stock|sell)\s+(?:the\s+)?most(?:\s+often)?|most\s+(?:used|often)|normal|normally|usual|usually|common|commonly|typical|typically|standard|popular|unusual|odd|rare)\b", re.I)


def common_value(ctx, message, state):
    """"is 8.5 a normal width for us?", "what's the usual pack for ring gaskets?": how often approved records use a value. An
    observation from the records with its numbers, never a rule."""
    from .engine import Result
    text = message.text
    if not COMMON.search(text) or not (re.match(r"\W*(?:(?:and|so|ok)\s+)?(?:is|are|what|which|how)\b", q.normalise(text), re.I) or "?" in text):
        return None
    if re.search(r"\b(?:code[ds]?|number\w*|name[ds]?|call\w*|describ\w*|description\w*|word\w*|write|spell\w*|term\w*)\b", text, re.I):
        return None
    lexicons = q.lexicon(ctx.workspace)
    items, unknown = named_products(ctx, text, lexicons)
    if items or unknown:
        return None
    rest = COMMON.sub(" ", text)
    readings = {k: q.read(rest, w) for k, w in lexicons.items()}
    usable = {k: r for k, r in readings.items() if r.complete and not r.query.extreme and not r.query.count and (r.query.ask or r.query.conditions)}
    plan = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "") or (state.draft or {}).get("family")
    active = (state.criteria or {}).get("family") or (state.configured_search or {}).get("family")
    chosen = [k for k, r in usable.items() if r.family_named] or [k for k in (plan, active) if k in usable][:1] or (
        list(usable) if len(usable) == 1 else [])
    if len(chosen) != 1:
        return None
    family, reading = chosen[0], usable[chosen[0]]
    words, said = lexicons[family], reading.query
    asked = list(said.ask)
    value = None
    if not asked:
        value = said.conditions[-1] if len(said.conditions) == 1 else None
        asked = [value.field] if value is not None else []
    elif len(asked) == 1 and any(c.field == asked[0] for c in said.conditions):
        value = next(c for c in said.conditions if c.field == asked[0])
    if len(asked) != 1:
        return None
    key = asked[0]
    if value is None and len(said.conditions) == 1 and said.conditions[0].numeric_equal and said.conditions[0].field in q.leading_sizes(family)[:1] \
            and key != said.conditions[0].field and re.match(r"\W*(?:is|are)\s+\d", rest, re.I):
        value = replace(said.conditions[0], field=key)         # "is 8.5 a normal width": the number is a width
        said = replace(said, conditions=())
    group = tuple(c for c in said.conditions if c.field != key)
    rows = q.select(ctx.workspace, q.Query((family,), group))
    counts, shown = {}, {}
    for rev in rows:
        recorded = rev.facts.get(key)
        if recorded not in (None, "", "?", "N/A"):
            k = q.decimal(recorded) if words.fields[key][1] in ("decimal", "integer") else q.squash(recorded)
            counts[k] = counts.get(k, 0) + 1
            shown.setdefault(k, words.display.get(k, recorded) if not isinstance(k, Decimal) else q.plain(k))
    if not counts:
        return None
    label, unit, total = words.label_of(key), _unit(words, key), sum(counts.values())
    ordered = sorted(counts, key=lambda k: (-counts[k], str(shown[k])))
    top = join([f"{shown[k]}{unit} ({counts[k]})" for k in ordered[:4]])
    scope = f"{total} approved {words.plural}" + (f" with {describe(group, words)}" if group else "")
    if value is not None:
        wanted = value.values[0] if isinstance(value.values[0], Decimal) else q.squash(value.values[0])
        n = counts.get(wanted, 0)
        lead = (f"Not in your records: none of the {scope} has {label} {q.plain(value.values[0])}{unit}." if not n else
                f"{n} of the {scope} {'has' if n == 1 else 'have'} {label} {q.plain(value.values[0])}{unit} ({100 * n / total:.0f}%).")
        text = f"{lead} The most used are {top}."
    elif len(ordered) > 1 and counts[ordered[1]] == counts[ordered[0]]:
        # Session 28: a tie names every value with that count; none is called the most used.
        tied = [k for k in ordered if counts[k] == counts[ordered[0]]]
        rest = [k for k in ordered if k not in tied][:3]
        text = (f"Across the {scope}, no single {label} is the most used: {join([f'{shown[k]}{unit}' for k in tied])} are level at "
                f"{counts[tied[0]]} each." + (f" Then {join([f'{shown[k]}{unit} ({counts[k]})' for k in rest])}." if rest else ""))
    else:
        text = f"Across the {scope}, the most used {label} is {shown[ordered[0]]}{unit} ({counts[ordered[0]]} of {total})." + (
            f" Then {join([f'{shown[k]}{unit} ({counts[k]})' for k in ordered[1:4]])}." if len(ordered) > 1 else "")
    return Result("observed", text + " That is what the records show, not an approved rule.", {"aside": True, "local_only": True})


def is_list(result):
    """True for a plain list of products that meet the stated conditions (nothing computed beyond the selection)."""
    return result.intent == "search" and bool(result.data.get("results")) and bool(result.data.get("plain_list"))


def from_model(ctx, state, family, found, extreme, keep_previous):
    """The model's validated conditions (criteria.validate) executed by the same query as DataDesk's own reading."""
    lexicons = q.lexicon(ctx.workspace)
    words = lexicons.get(family)
    if words is None:
        return None
    conditions = [q.Condition(k, "in", (v,)) for k, v in found["equals"].items()]
    conditions += [q.Condition(k, "in", tuple(v)) for k, v in found["any_of"].items()]
    conditions += [q.Condition(k, "not_in", tuple(dict.fromkeys(v))) for k, v in found["excludes"].items()]
    limits = {}
    for key, (op, value) in found["ranges"].items():
        side = "low" if op[0] == ">" else "high"
        limits.setdefault(key.split("__")[0], {}).update({side: value, side + "_open": len(op) == 1})
    conditions += [q.Condition(k, "range", **v) for k, v in limits.items()]
    # One spelling of a term stands for every recorded spelling of it ("U-cup rod seal", "Ucup rod seal").
    conditions = [replace(c, values=tuple(sorted({v for value in c.values for n, v in words.values.get(q.squash(value), {(c.field, value)})
                                                 if n == c.field}))) if c.values and isinstance(c.values[0], str) else c
                  for c in conditions]
    ranked = None
    if extreme:
        reader = q._Reader(str(extreme.get("field") or ""), words)
        key = next((n for n in (reader.span_alias(i)[0] for i in range(len(reader.tokens))) if n), None)
        if key is None or not reader.sortable(key):
            return None
        ranked = (key, 1 if extreme.get("which") == "highest" else -1, "highest" if extreme.get("which") == "highest" else "lowest")
    return run_conditions(ctx, state, family, conditions, ranked, keep_previous)


def run_conditions(ctx, state, family, conditions, ranked=None, keep_previous=False, dropped=()):
    """Typed conditions executed by the catalogue query, optionally on top of the active search of the same family."""
    from .engine import Result
    lexicons = q.lexicon(ctx.workspace)
    words = lexicons[family]
    query = q.Query((family,), tuple(conditions), ranked)
    previous = q.from_legacy(state.criteria, state.configured_search, lexicons) if keep_previous else None
    if previous is not None and previous.families == (family,):
        stated = {c.field for c in conditions if c.op != "not_in"}
        query = replace(query, conditions=(*[c for c in previous.conditions if c.field not in stated and c.field not in dropped], *conditions))
    reading = q.Reading(query)
    revisions = q.select(ctx.workspace, query)
    if not revisions:
        return _nothing(ctx, reading, query, words, [], Result)
    return _compose(reading, query, words, revisions, [], lexicons, Result)


def replace_state(state, restored):
    _source, rows, criteria, configured = restored
    return replace(state, results=rows, criteria=criteria, configured_search=configured, focus=None, compared=[])


def _restore(ctx, words, state):
    """The earlier list the employee names ("the housings", "the 25s"): every product in it fits the words, read with the
    vocabulary of that list's own family."""
    lexicons = q.lexicon(ctx.workspace)
    items, unknown = named_products(ctx, words, lexicons)
    if items or unknown:
        return None
    current = [r.get("material_id") for r in state.results]
    for source, rows, criteria, configured in state.searches:
        families_ = {r.get("family") for r in rows or []}
        if not rows or len(families_) != 1 or [r.get("material_id") for r in rows] == current:
            continue
        lexicon = lexicons.get(next(iter(families_)))
        reading = q.read(words, lexicon) if lexicon is not None else None
        if reading is None or not reading.complete or not (reading.query.conditions or reading.family_named):
            continue
        ids = {str(rev.item_id) for rev in q.select(ctx.workspace, replace(reading.query, extreme=None), only=[r["id"] for r in rows])}
        if all(r["id"] in ids for r in rows):
            return source, rows, criteria, configured
    return None


def _answer(ctx, conversation, message, state, text, browse=False, led=False):
    from .engine import Result, _plan_preview
    found = interpret(ctx, text, state)
    if found is None:
        return None
    reading, lexicons, query, kept, repaired, items = found
    words = lexicons[query.families[0]]
    in_progress = bool(state.draft or state.pending_create or state.planned)
    said = reading.query
    notes = [f"I read “{typed}” as “{meant}”." for typed, meant in repaired.items()]
    notes += [f"“{word}” could be {join(_values(values), 'or')}, so {'both' if len(_values(values)) == 2 else 'all'} are included. "
              "Say which one to narrow it down." for word, values in reading.broad]
    plan_family = (state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "") or (
        state.planned or {}).get("family") or (state.reference or {}).get("family")
    if not (said.conditions or said.extreme or said.count or said.ask) and not (reading.family_named and (
            browse or (kept and not in_progress) or reading.merged or (in_progress and plan_family not in query.families))):
        return None             # "pulleys please" while a bearing is being prepared is a search; otherwise a family alone is not ours
    from .requests import FROM_SCREEN, STRONG, asks_only
    if items:
        wanted = not reading.question and not in_progress and not re.search(r"\bagain\b", text, re.I) and not STRONG.search(text)
        if led and (any(c.op == "not_in" for c in said.conditions) or re.search(r"\b(?:come|comes|available|get|do)\b.{0,20}\b(?:in|with)\b", text, re.I)):
            return None         # "does X come in anything other than PT-B?" asks about other products, not about X's own grade
        return _about_products(ctx, reading, query, words, items, notes, wanted, text, led)
    if state.focus and state.focus.get("id") and not in_progress and said.conditions and not said.ask and not said.extreme and not reading.family_named and re.match(
            r"\W*(?:(?:and|so|ok(?:ay)?)[\s,]+)*(?:is|does|has)\s+(?:it|that|this)(?:\s+one)?\b", text, re.I):
        # "is it stainless?" about the one product on screen.
        from ..models import Item
        item = Item.objects.filter(pk=state.focus["id"], workspace_id=ctx.workspace).first()
        if item is not None and item.family in lexicons:
            own = q.read(text, lexicons[item.family])
            if own.complete and own.query.conditions:
                return _about_products(ctx, replace(own, question=True, varies=False), own.query, lexicons[item.family], [item], notes)
    looks = reading.question or re.search(r"\b(?:show|find|list|search|look|any|need|got|see)\b", text, re.I)
    last = state.last or {}
    # While a product is in progress, the newest of the two (the list or the plan) is what an elliptical message is about.
    list_newer = last.get("intent") in LIST_INTENTS and bool(state.results or last.get("results") == [])
    named = [r for r in last.get("subjects") or [] if r.get("id")]
    if FROM_SCREEN.search(text) and not asks_only(text) and not in_progress and (state.focus or len(state.results) == 1 or len(named) == 1):
        return None             # "I need that with 28 teeth": a new product from the one on screen, not a search
    if in_progress and plan_family and not asks_only(text):
        from . import schema
        view = schema.for_family(plan_family)
        change = schema.understand(text, view) if view is not None else None
        if change is not None and (change.relative or change.restored):
            return None         # "keep the length as it was" changes the plan, also right after a question about a list
    about_list = list_newer and (reading.refers_shown or reading.question or said.extreme or (
        said.conditions and all(c.op == "not_in" for c in said.conditions)))
    other_family = reading.family_named and plan_family not in query.families and not STRONG.search(q.INTERJECTION.sub(" ", text))
    if in_progress and not (reading.family_named and looks) and not other_family and not said.count and not (about_list and not (
            said.ask and not said.conditions and not said.extreme and not reading.refers_shown)):
        # A value, correction or question about the product being prepared belongs to the plan.
        if said.ask and not said.conditions and not said.extreme and not said.count and not reading.family_named and reading.question:
            return _about_plan(ctx, conversation, message, state, said, lexicons, Result, _plan_preview)
        return None
    if (last.get("clarification") or last.get("intent") in ("clarify", "choose_reference")) and not reading.family_named \
            and not reading.question:
        return None
    unclear_list = bool(state.criteria or state.configured_search) and q.from_legacy(
        state.criteria, state.configured_search, lexicons) is None
    if unclear_list and said.conditions and not reading.family_named:
        return None             # refining a search this module can't restate exactly (an approximate size): not ours
    scope, over_list = None, False
    if not said.conditions and not reading.family_named and (said.extreme or said.ask) and not said.count:
        over_list = True
        pair = [r["id"] for r in state.compared or [] if r.get("id")]
        if len(pair) >= 2 and said.extreme:
            scope = pair
        elif said.ask and not said.extreme and state.focus and state.focus.get("id") and re.search(
                r"\b(?:it|its|it's|that|this)\b", text, re.I):
            scope = [state.focus["id"]]
        elif said.ask and not said.extreme and last.get("subjects") and re.search(r"\b(?:it|its|that|this|those|them|they|these)\b", text, re.I):
            scope = [r["id"] for r in last["subjects"]]        # "what's the width on that one?" after a tie: each of the tied products
        elif unclear_list or (not kept and not (state.criteria or state.configured_search)):
            scope = [r["id"] for r in state.results if r.get("id")]
            if not scope and not re.search(r"\b(?:we|you|us|our)\b", text, re.I):
                return None
            # "which closures do we use?" with nothing on screen: the one family that records it, all approved products.
            scope, over_list = scope or None, bool(scope)
    if scope and len({r.get("family") for r in (*state.results, *state.compared, *(last.get("subjects") or []), state.focus or {}) if r and r.get("id") in scope}) > 1:
        return None
    if scope:
        family = next((r.get("family") for r in (*state.results, *state.compared, *(last.get("subjects") or []), state.focus or {}) if r and r.get("id") in scope), None)
        if family != query.families[0]:
            return None
        query = replace(query, conditions=(), families=(family,))
    revisions = q.select(ctx.workspace, query, only=scope)
    if kept and not over_list:
        notes.insert(0, "I kept your earlier search: " + describe(kept, words) + ".")
    if not revisions:
        return _nothing(ctx, reading, query, words, notes, Result)
    if reading.merged and said.conditions and not (said.extreme or said.ask or said.count) and reading.refers_shown and re.search(
            r"\bwhich\s+(?:one|of)\b", text, re.I):
        # "which one is open?" points at products on the list; it does not start another search.
        cards = [q.card(r, said.conditions) for r in revisions[:q.SHOWN]]
        described = describe(said.conditions, words)
        return Result("lookup", f"{join([c['material_id'] for c in cards])} {'is the one' if len(revisions) == 1 else 'are the ones'}"
                      f" with {described}: {', '.join(_card_text(c) for c in cards[:3])}.",
                      {"results": cards, "notes": notes, **({"focus": _focus(revisions[0])} if len(revisions) == 1 else {})})
    result = _compose(reading, query, words, revisions, notes, lexicons, Result)
    if (over_list or (reading.merged and (said.ask or said.extreme) and not said.count)) and state.results:
        # The question is about the list on screen: the list stays and stays the active search.
        for key in ("search_criteria", "configured_search"):
            result.data.pop(key, None)
        shown = {r["material_id"] for r in state.results}
        if said.extreme and not scope and len(revisions) > len(shown):
            onscreen = [r for r in revisions if r.item.material_id in shown]
            key, sign, word = said.extreme
            values = [q.decimal(r.facts.get(key)) for r in onscreen if q.decimal(r.facts.get(key)) is not None]
            best = (max if sign > 0 else min)(values) if values else None
            codes = [r.item.material_id for r in onscreen if q.decimal(r.facts.get(key)) == best] if values else []
            if codes and not any(c in result.text for c in codes):
                result.text += f" Of the {len(shown)} shown, the {SUPERLATIVE_OF.get(word, word)} is {q.plain(best)}{_unit(words, key)} ({join(codes)})."
        result.data["results"] = state.results
    return result


# ------------------------------------------------------------------------------------------------ wording
def _unit(words, key):
    if words.fields[key][2] == "mm" or key.endswith("_mm"):
        return " mm"
    return ""


def _values(values, words=None):
    """Recorded spellings of one term ("U-cup rod seal", "Ucup rod seal") are one value to an employee: the approved
    spelling, or the one most records use."""
    unique = {}
    for v in values:
        key = q.squash(v) if not isinstance(v, Decimal) else v
        unique.setdefault(key, words.display.get(key, v) if words is not None and not isinstance(v, Decimal) else v)
    return [q.plain(v) for v in unique.values()]


def join(parts, word="and"):
    parts = list(parts)
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f" {word} " + parts[-1] if parts else ""


def describe(conditions, words):
    parts = []
    for c in conditions:
        label, unit = words.label_of(c.field), _unit(words, c.field)
        if c.op == "blank":
            parts.append(f"no {label} recorded")
            continue
        if c.op == "near":
            parts.append(f"{label} around {q.plain(c.values[0])}{unit}")
            continue
        if c.op == "range" and c.field == "thread":
            low = f"{'over' if c.low_open else 'at least'} M{q.plain(c.low)}" if c.low is not None else ""
            high = f"{'under' if c.high_open else 'up to'} M{q.plain(c.high)}" if c.high is not None else ""
            parts.append(f"{label} M{q.plain(c.low)} to M{q.plain(c.high)}" if low and high and not c.low_open and not c.high_open else
                         f"{label} {' and '.join(x for x in (low, high) if x)}")
            continue
        if c.field == "nominal_mm" and c.op == "in":
            parts.append(f"{join(_values(c.values), 'or')} mm nominal")
            continue
        if c.op == "range":
            low = f"{'over' if c.low_open else 'at least'} {q.plain(c.low)}" if c.low is not None else ""
            high = f"{'under' if c.high_open else 'up to'} {q.plain(c.high)}" if c.high is not None else ""
            if low and high and not c.low_open and not c.high_open:
                parts.append(f"{label} {q.plain(c.low)} to {q.plain(c.high)}{unit}")
            else:
                parts.append(f"{label} {' and '.join(x for x in (low, high) if x)}{unit}")
        elif c.op == "in":
            parts.append(f"{label} {join(_values(c.values, words), 'or')}{unit}")
        else:
            parts.append(f"{label} not {join(_values(c.values, words), 'or')}{unit}")
    return ", ".join(parts)


def _noun(query, lexicons, count):
    if len(query.families) == 1:
        words = lexicons[query.families[0]]
        return words.label if count == 1 else words.plural
    return "product" if count == 1 else "products"


def _card_text(card):
    if card["family"] in q.BUILT_IN:
        from .engine import _brief
        return _brief(card)
    return f"{card['material_id']} ({card['summary']})"


def _fact(words, key, value):
    from ..services import EMPTY
    if value in EMPTY:
        return f"no {words.label_of(key)} recorded"
    return f"{words.label_of(key)} {value}{_unit(words, key)}"


def _compose(reading, query, words, revisions, notes, lexicons, Result):
    total = len(revisions)
    what = _noun(query, lexicons, total)
    described = describe(query.conditions, words)
    with_ = f" with {described}" if described else ""
    data = {"notes": notes, "ranking": "exact", **q.to_legacy(query, lexicons)}
    if query.extreme:
        key, sign, word = query.extreme
        known = [(q.decimal(rev.facts.get(key)), rev) for rev in revisions]
        known = [(v, rev) for v, rev in known if v is not None]
        if not known:
            return Result("search", f"None of the {total} approved {what}{with_} records the {words.label_of(key)}.",
                          {**data, "results": [q.card(r) for r in revisions[:q.SHOWN]]})
        known.sort(key=lambda p: (-sign * p[0], p[1].item.material_id))
        best = known[0][0]
        winners = [rev for v, rev in known if v == best]
        unit, label = _unit(words, key), words.label_of(key)
        shown = "M" + q.plain(best) if key == "thread" else q.plain(best) + unit
        superlative = SUPERLATIVE_OF.get(word, word)
        codes = [rev.item.material_id for rev in winners]
        if len(winners) == len(known) and len(known) > 1:
            text = f"They are all the same: the {total} approved {what}{with_} record {label} {shown}."
        elif len(known) == 2 and not query.conditions:
            counted = {"fewer": "lower", "less": "lower", "fewest": "lower", "least": "lower", "more": "higher", "most": "higher"}.get(word)
            lead = f"has the {counted} {label}: {shown}" if counted else f"is the {word}: {label} {shown}"
            text = f"{codes[0]} {lead}, against {q.plain(known[1][0])}{unit} for {known[1][1].item.material_id}."
        else:
            named = join(codes[:q.SHOWN]) + (f" and {len(codes) - q.SHOWN} more" if len(codes) > q.SHOWN else "")
            place = f" of the {total} approved {what}{with_}" if total > 1 else f" (the only approved {what}{with_})"
            text = f"{named} {'has' if len(codes) == 1 else 'share'} the {superlative} {label}{place}: {shown}."
            rest = next((v for v, _r in known if v != best), None)
            if rest is not None and len(codes) == 1:
                text += f" The next is {q.plain(rest)}{unit}."
        asks = [k for k in query.ask if k != key]
        if asks:
            for rev in winners[:3]:
                text += f" {rev.item.material_id}: {join([_fact(words, k, rev.facts.get(k, '')) for k in asks])}."
        ordered = [rev for _v, rev in known]
        data.update({"results": [q.card(r, query.conditions) for r in ordered[:q.SHOWN]], "extreme_field": key})
        if len(winners) == 1:
            data["focus"] = _focus(winners[0])
        data["subjects"] = [_focus(r) for r in winners[:q.SHOWN]]
        data["ranked"] = {"query": q.dump(replace(query, extreme=None)), "field": key, "sign": sign, "at": q.plain(best)}
        return Result("list_extreme", text, data)
    cards = [q.card(r, query.conditions) for r in revisions[:q.SHOWN]]
    data["results"] = cards
    if query.ask:
        text = _asked(query, words, revisions, what, with_)
        if len(query.ask) == 1:
            data["asked_field"] = query.ask[0]
        if total == 1:
            data["focus"] = _focus(revisions[0])
        return Result("search", text, data)
    if query.count:
        lead = f"There {'is' if total == 1 else 'are'} {total} approved {what}{with_}"
        text = f"{lead}: {join([c['material_id'] for c in cards])}." if total <= q.SHOWN else f"{lead}. The first five: " \
            + join([c["material_id"] for c in cards]) + "."
    else:
        from .telling import found
        text = found(total, what, query.conditions, words, cards, _card_text)
        data["plain_list"] = True
    data["suggestions"] = (["Compare the first two"] if total > 1 else []) + [
        f"Create a new product based on {cards[0]['material_id']}"]
    data["total"] = total
    return Result("search", text, data)


def _asked(query, words, revisions, what, with_):
    total, parts = len(revisions), []
    if total == 1:
        rev = revisions[0]
        return f"{rev.item.material_id} has {join([_fact(words, k, rev.facts.get(k, '')) for k in query.ask])}."
    for key in query.ask:
        groups = {}
        for rev in revisions:
            groups.setdefault(rev.facts.get(key, "") or "", []).append(rev.item.material_id)
        merged = {}
        for value, codes in groups.items():
            merged.setdefault(q.squash(value), [value, []])[1].extend(codes)
        ordered = sorted(merged.values(), key=lambda g: (q.decimal(g[0]) is None, q.decimal(g[0]) or 0, str(g[0])))
        unit, label = _unit(words, key), words.label_of(key)
        if len(ordered) == 1:
            parts.append(f"all {total} record {_fact(words, key, ordered[0][0])}")
        elif total <= q.SHOWN:
            parts.append(f"{label} " + "; ".join(f"{v or 'not recorded'}{unit if v else ''} ({join(codes)})" for v, codes in ordered))
        elif len(ordered) > 12 and all(q.decimal(v) is not None for v, _c in ordered):
            parts.append(f"{len(ordered)} different {label} values, {join([v for v, _c in ordered[:60]])}{unit}" + (
                f" and {len(ordered) - 60} more" if len(ordered) > 60 else ""))
        else:
            parts.append(f"{label} " + join([f"{v or 'not recorded'}{unit if v else ''} ({len(codes)})" for v, codes in ordered[:12]])
                         + (f" and {len(ordered) - 12} other values" if len(ordered) > 12 else ""))
    return f"For the {total} approved {what}{with_}: {'. '.join(p[0].upper() + p[1:] if i else p for i, p in enumerate(parts))}."


def _focus(rev):
    return {"id": str(rev.item_id), "material_id": rev.item.material_id, "family": rev.item.family, "number": rev.number}


def _nothing(ctx, reading, query, words, notes, Result):
    """Nothing satisfies every condition: say so, then offer the nearest sizes as alternatives, never as matches."""
    lexicons = {words.key: words}
    described = describe(query.conditions, words)
    plural = words.plural if len(query.families) == 1 else "products"
    data = {"results": [], "notes": notes, **q.to_legacy(query, lexicons)}
    sizes = [c for c in query.conditions if c.numeric_equal]
    rest = tuple(c for c in query.conditions if c not in sizes)
    if sizes:
        near = []
        order = q.leading_sizes(query.families[0])
        lead = next((i for i, c in enumerate(sizes) if order and c.field == order[0]), None)
        for rev in q.select(ctx.workspace, replace(query, conditions=rest)):
            gaps = [finder._gap(rev.facts.get(c.field), c.values[0]) for c in sizes]
            if all(g <= finder._tolerance(c.values[0]) for g, c in zip(gaps, sizes)):
                # The fewest sizes changed first, the family's leading size kept whenever possible.
                near.append(((sum(1 for g in gaps if g), bool(gaps[lead]) if lead is not None else 0, sum(gaps)),
                             rev.item.material_id, rev))
        near.sort(key=lambda n: n[:2])
        others = f" with {describe(rest, words)}" if rest else ""
        exact = join([describe([c], words) for c in sizes])
        if near:
            cards = [q.card(rev) for _g, _m, rev in near[:q.SHOWN]]
            text = (f"None of the approved {plural}{others} has exactly {exact}. The nearest, shown as alternatives rather than "
                    f"matches: {', '.join(_card_text(c) for c in cards[:3])}.")
            return Result("search", text, {**data, "results": cards, "exact_missing": True, "ranking": "near"})
    text = f"I couldn't find any approved {plural}{' with ' + described if described else ''}."
    if len(query.conditions) == 1 and query.conditions[0].op in ("in", "not_in") and isinstance(query.conditions[0].values[0], str) and len(query.families) == 1:
        recorded = {q.squash(v): v for v in q.rows_of(ctx.workspace, query.families[0]).order_by().values_list(
            f"facts__{query.conditions[0].field}", flat=True).distinct()[:40] if v not in (None, "", "?", "N/A")}
        listed = sorted(recorded.values(), key=lambda v: (q.decimal(v) is None, q.decimal(v) or 0, v))
        if 0 < len(listed) <= 12:
            text += f" Recorded: {join(listed)}."
    if len(query.conditions) > 1:
        # Which single condition stands in the way? Say it; the employee decides.
        # The least telling condition is given up first: a name, then a range, then a material or finish, the main size last.
        lead = set(words.leading[:1]) | {"thread"}
        weight = lambda c: (c.field in lead, 0 if words.fields[c.field][1] == "text" else 1 if c.op == "range" else 2 if c.op == "in" else 3)
        for c in sorted(query.conditions, key=weight):
            without = q.select(ctx.workspace, replace(query, conditions=tuple(x for x in query.conditions if x is not c)))
            if without:
                values = {}
                for rev in without:
                    values.setdefault(q.squash(rev.facts.get(c.field, "")), str(rev.facts.get(c.field, "") or "not recorded"))
                listed = sorted(values.values(), key=lambda v: (q.decimal(v) is None, q.decimal(v) or 0, v))
                if len(without) <= q.SHOWN:
                    # Session 27: the few products that miss one condition are shown, as alternatives, instead of only counted.
                    data = {**data, "results": [q.card(rev) for rev in without], "exact_missing": True, "ranking": "near"}
                text += (f" {len(without)} match{'es' if len(without) == 1 else ''} everything except the {words.label_of(c.field)}"
                         f" (recorded: {join(listed[:6], 'and') if len(listed) <= 6 else ', '.join(listed[:6]) + ' …'}).")
                break
    return Result("search", text, data)


def _about_products(ctx, reading, query, words, items, notes, wanted=False, message_text="", led=False):
    """Questions about products named by code: their values, a yes/no check, which is wider, the same in another value."""
    from ..catalogue import released_revisions
    from .engine import Result
    revisions = {rev.item_id: rev for rev in released_revisions(ctx.workspace).filter(item_id__in=[i.pk for i in items])}
    if len(revisions) != len(items):
        return None             # a draft or withdrawn product: the lifecycle and lookup answers explain that
    ordered = [revisions[i.pk] for i in items]
    said = reading.query
    cards = [q.card(r) for r in ordered]
    if len(ordered) == 1 and said.conditions and not said.ask and not said.extreme and ((reading.varies and reading.question) or wanted):
        # "is there X in black?", "I need X in 10.9": the same product with another value, from the records first.
        rev = ordered[0]
        # "we have X in class 8 - is there the same in class 10?": X's own value is not the variant asked for.
        variants = [replace(c, values=tuple(v for v in c.values if not replace(c, values=(v,)).holds(rev.facts.get(c.field)))) if c.op == "in"
                    and len(c.values) > 1 else c for c in said.conditions]
        said = replace(said, conditions=tuple(c for c in variants if c.op != "in" or c.values))
        stated = {c.field for c in said.conditions}
        base = []
        for key, (_label, type_, _u, _a) in words.fields.items():
            value = rev.facts.get(key, "")
            if key in stated or type_ == "text" or value in ("", "?", "N/A"):
                continue
            number = q.decimal(value) if type_ in ("decimal", "integer") else None
            base.append(q.Condition(key, "in", (number if number is not None else value,)))
        wanted = q.Query((words.key,), (*base, *said.conditions))
        found = [r for r in q.select(ctx.workspace, wanted) if r.item_id != rev.item_id]
        change = describe(said.conditions, words)
        data = {"notes": notes, **q.to_legacy(wanted, {words.key: words})}
        if found:
            hits = [q.card(r, said.conditions) for r in found[:q.SHOWN]]
            lead = "Yes: " if reading.question else "It already exists: "
            return Result("search", f"{lead}{join([c['material_id'] for c in hits])} {'records' if len(found) == 1 else 'record'} the same "
                                    f"values as {rev.item.material_id} but with {change}. Matching recorded values don't prove that "
                                    "they are interchangeable.", {**data, "results": hits})
        if led or (not reading.question and re.search(r"\b(?:want|need|like|do|make|instead|but|except)\b", message_text, re.I)):
            return None         # "I want X but in 8.8" and there is none: the request itself starts the plan (requests.refine)
        if not reading.question:
            request = f"New {words.label} based on {rev.item.material_id}, {change}"
            return Result("search", f"No approved {words.label} has the same values as {rev.item.material_id} with {change}. To prepare one, say "
                                    f"“{request}”.", {**data, "results": cards, "suggestions": [request]})
        return Result("search", f"No: no approved {words.label} has the same values as {rev.item.material_id} with {change}.",
                      {**data, "results": cards, "suggestions": [f"Plan a new {words.label} based on {rev.item.material_id}"]})
    if reading.varies or said.count:
        return None
    if said.conditions and not said.ask and not said.extreme and reading.question and len(ordered) == 1:
        rev = ordered[0]
        wrong = [c for c in said.conditions if not c.holds(rev.facts.get(c.field))]
        facts = join([_fact(words, c.field, rev.facts.get(c.field, "")) for c in (wrong or said.conditions)])
        return Result("lookup", f"{'No' if wrong else 'Yes'}: {rev.item.material_id} records {facts}.",
                      {"results": cards, "focus": _focus(rev), "notes": notes})
    if said.extreme and len(ordered) > 1 and not said.conditions:
        key, sign, word = said.extreme
        known = [(q.decimal(r.facts.get(key)), r) for r in ordered]
        if any(v is None for v, _r in known):
            return None
        known.sort(key=lambda p: -sign * p[0])
        listed = join([f"{r.item.material_id} {words.label_of(key)} {q.plain(v)}{_unit(words, key)}" for v, r in known])
        if known[0][0] == known[-1][0]:
            lead = "They are the same"
        elif known[0][0] == known[1][0]:
            lead = f"{join([r.item.material_id for v, r in known if v == known[0][0]])} tie"
        else:
            lead = f"{known[0][1].item.material_id} is the {word if len(known) == 2 else SUPERLATIVE_OF.get(word, word)}"
        return Result("which_field", f"{lead}: {listed}.", {"results": cards, "compared": [_focus(r) for r in ordered], "notes": notes})
    if said.ask and not said.conditions and not said.extreme:
        parts = [f"{r.item.material_id} has {join([_fact(words, k, r.facts.get(k, '')) for k in said.ask])}" for r in ordered]
        return Result("lookup", ". ".join(parts) + ".", {"results": cards, "notes": notes,
                                                         **({"focus": _focus(ordered[0])} if len(ordered) == 1 else {})})
    return None


def _about_plan(ctx, conversation, message, state, said, lexicons, Result, preview):
    """"hang on, what grade is that?" while a product is being prepared: the planned value and where it comes from."""
    family = (state.draft or {}).get("family") or (state.planned or {}).get("family") or (state.reference or {}).get("family")
    if state.pending_create is not None:
        family = state.pending_create.family or family
    words = lexicons.get(family)
    if words is None or state.draft or not all(k in words.fields for k in said.ask):
        return None
    if state.pending_create is not None:
        facts = dict(state.pending_create.reference.facts) if state.pending_create.reference_id else {}
        own = {p.field: p.value for p in conversation.proposals.filter(kind="field", status="pending")}
        copied = {k: v for k, v in facts.items() if k in said.ask} if state.pending_create.reference_id else {}
        facts = {**copied, **own}
    else:
        facts, _workings, _problem = preview(ctx, conversation, message, state, family)
    reference = (state.reference or {}).get("material_id")
    parts = []
    for key in said.ask:
        value = facts.get(key, "")
        if value:
            parts.append(f"the {words.label_of(key)} is {value}{_unit(words, key)}")
        else:
            recorded = None
            if state.reference:
                rev = q.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first()
                recorded = rev.facts.get(key) if rev else None
            parts.append(f"the {words.label_of(key)} isn't set yet" + (
                f" ({reference} records {recorded}{_unit(words, key)})" if recorded else ""))
    lead = f"For the new {words.label}" + (f" based on {reference}" if reference else "")
    return Result("plan_value", f"{lead}, {join(parts)}.", {"aside": True, "local_only": True})


# ------------------------------------------------------------------------------------------------ described comparison
COMPARING = re.compile(r"\b(?:compare|comparing|comparison|differences?|differ|different|changes|between|versus|vs\.?|against|side\s+by\s+side|"
                       r"next\s+to|separates?|set\s+apart|same\s+as)\b", re.I)


def compared_products(ctx, message, state):
    """[product, product] for "how do the open and shielded 17 mm bearings differ?", a Result when one side is missing or
    several products fit it, or None. Two values of one field are the two sides; everything else applies to both."""
    from .engine import Result
    if not re.search(r"\b(?:compar\w+|differ\w*|versus|vs|side\s+by\s+side|separates?|chang(?:es|ed)\s+between)\b", message.text, re.I):
        return None
    pair = re.search(r"\b(?:our|the|those|both)\s+(?:(?:two|2)\s+)?(?P<what>[a-z][a-z ]+?)\s*(?:together|side\s+by\s+side|please)?\W*$", message.text, re.I)
    if pair and not re.search(r"\d", message.text):
        lexicons = q.lexicon(ctx.workspace)
        family = next((k for k, w in lexicons.items() if pair["what"].lower() in (w.plural, *(n + "s" for n in w.names))), None)
        rows = q.select(ctx.workspace, q.Query((family,))) if family else []
        if len(rows) == 2:
            return [{**q.card(r), **_focus(r)} for r in rows]       # "compare our two pulleys" where there are exactly two
    top = re.search(r"\b(?:the\s+)?(?P<n>two|2)\s+(?P<word>" + "|".join(w for w in q.EXTREMES if w.endswith("est")) + r")\b", message.text, re.I)
    if top:
        # "compare the two shortest": the first two of the active search by that recorded value.
        wanted = interpret(ctx, "the " + top["word"], state)
        if wanted is not None and wanted[2].extreme:
            key, sign, _w = wanted[2].extreme
            ranked = sorted((-sign * q.decimal(r.facts.get(key)), r.item.material_id, r) for r in q.select(
                ctx.workspace, wanted[2]) if q.decimal(r.facts.get(key)) is not None)
            if len(ranked) >= 2 and (wanted[0].merged or wanted[0].family_named):
                return [{**q.card(r), **_focus(r)} for _v, _m, r in ranked[:2]]
    sides = re.match(r".*?\b(?:compare|between|difference\s+between)?\s*(?P<a>the\s+.+?\bone)\s+(?:with|and|to|against|from|vs\.?|versus)\s+(?P<b>the\s+.+?)"
                     r"(?:\s+one)?[?.!]*$", message.text, re.I)
    if sides and (state.criteria or state.configured_search):
        # "the galv one with the zinc one": each side is its own description within the active search.
        picked = []
        for side in (sides["a"], sides["b"]):
            found = interpret(ctx, re.sub(r"\bones?\b", " ", side, flags=re.I) + " one", state)
            rows = q.select(ctx.workspace, found[2]) if found and found[0].query.conditions and not found[5] and found[0].merged else []
            picked.append(rows)
        if all(len(rows) == 1 for rows in picked) and picked[0][0].item_id != picked[1][0].item_id:
            return [{**q.card(rows[0]), **_focus(rows[0])} for rows in picked]
        if sorted(len(rows) for rows in picked)[0] == 1 and max(len(rows) for rows in picked) > 1:
            from .followup import record
            several_rows = max(picked, key=len)
            unique = min(picked, key=len)[0].item.material_id
            words_said = (sides["a"], sides["b"])[picked.index(several_rows)]
            cards = [q.card(r) for r in several_rows[:5]]
            clarification = record("reference", message, cards, "compare", message.text)
            clarification["other"] = unique
            return Result("clarify", f"{len(several_rows)} products fit “{words_said}”: {join([c['material_id'] for c in cards])}"
                          f"{' and more' if len(several_rows) > 5 else ''}. Which one should I compare with {unique}?",
                          {"results": cards, "local_only": True, "clarification": clarification,
                           "suggestions": [f"Compare {c['material_id']} with {unique}" for c in cards[:3]]})
    group = re.search(r"\b(?:those|these|them|they)\b.*\b(?:with|to|against|and|from)\s+(?P<other>.+?)[?.!]*$", message.text, re.I)
    if group and state.results:
        other = interpret(ctx, group["other"], state)
        if other is not None and other[2].conditions and not other[5]:
            found = _answer(ctx, None, message, state, group["other"])
            if found is not None and found.data.get("results"):
                found.text = "I compare products one against another rather than whole lists. " + found.text + " Tell me one from each list."
                found.data.pop("plain_list", None)
                return found
    if len(re.findall(r"\bone\b", message.text, re.I)) > 1:
        return None             # "the PU93 one with the 5 mm wide PT-B one": each side has its own description
    text = re.sub(r"(?<![\w.-])(\d+(?:\.\d+)?)\s+and\s+(\d+(?:\.\d+)?)(?![\w.-])", r"\1 or \2", COMPARING.sub(" ", message.text))     # the two sides
    active = bool(state.criteria or state.configured_search)
    shown = active and re.search(r"\b(?:ones?|those|these|them|two)\b", text, re.I)     # sides described within the active search
    found = interpret(ctx, text, state if shown else replace(state, criteria=None, configured_search=None))
    if found is None:
        return None
    if not shown and not found[0].family_named and not any(c.numeric_equal for c in found[2].conditions):
        return None             # "the difference between PU93 and N70" asks about materials, not two products
    reading, lexicons, query, _kept, _repaired, items = found
    if items or reading.query.extreme or reading.query.count or len(query.families) != 1:
        return None
    words = lexicons[query.families[0]]
    paired = [c for c in query.conditions if c.op == "in" and len({q.squash(q.plain(v)) for v in c.values}) == 2]
    if len(paired) != 1:
        return None
    side = paired[0]
    groups = {}
    for v in side.values:
        groups.setdefault(q.squash(q.plain(v)), []).append(v)
    rest = tuple(c for c in query.conditions if c is not side)
    sides = []
    for values in groups.values():
        one = replace(query, conditions=(*rest, replace(side, values=tuple(values))), ask=(), count=False)
        sides.append((describe(one.conditions, words), q.select(ctx.workspace, one)))
    if all(len(rows) == 1 for _d, rows in sides):
        return [{**q.card(rows[0]), **_focus(rows[0])} for _d, rows in sides]
    missing = [d for d, rows in sides if not rows]
    cards = [q.card(r) for _d, rows in sides for r in rows[:3]]
    if missing:
        text = f"I can't compare those: no approved {words.label} has {join(missing, 'or')}."
        if cards:
            text += f" The other side is {join([c['material_id'] for c in cards])}."
        return Result("clarify", text, {"results": cards, "local_only": True})
    counts = join([f"{len(rows)} with {d}" for d, rows in sides])
    return Result("clarify", f"Several approved {words.plural} fit that: {counts}. Which two should I compare? The first of each are "
                             "shown below.", {"results": cards, "local_only": True, **q.to_legacy(query, lexicons)})


def differences_across(ctx, message, state):
    """"what's the difference between them?" with three to five products on screen: every field that differs, over all of them
    (comparing only the first two answered a question nobody asked)."""
    from .engine import Result
    text = message.text
    if not re.search(r"\b(?:differ\w*|compar\w+)\b", text, re.I) or not re.search(r"\b(?:them|those|these|they|each)\b", text, re.I) or re.search(
            r"\b(?:two|first|last|with|to|one|suppliers?)\b", text, re.I):
        return None
    rows = [r for r in state.results if r.get("id")]
    families_ = {r.get("family") for r in rows}
    if not 3 <= len(rows) <= 5 or len(families_) != 1 or len(state.compared or []) >= 2:
        return None
    lexicons = q.lexicon(ctx.workspace)
    words = lexicons.get(next(iter(families_)))
    if words is None:
        return None
    by_id = {str(r.item_id): r for r in q.rows_of(ctx.workspace, words.key).filter(item_id__in=[r["id"] for r in rows])}
    revisions = [by_id[r["id"]] for r in rows if r["id"] in by_id]
    if len(revisions) != len(rows):
        return None
    differ, same = [], []
    for key in words.fields:
        if words.fields[key][1] == "text":
            continue
        groups = {}
        for rev in revisions:
            groups.setdefault(rev.facts.get(key) or "not recorded", []).append(rev.item.material_id)
        unit = _unit(words, key)
        if len(groups) == 1:
            value = next(iter(groups))
            same.append(f"{words.label_of(key)} {value}{unit if value != 'not recorded' else ''}")
        else:
            differ.append(f"{words.label_of(key)}: " + "; ".join(f"{v}{unit if v != 'not recorded' else ''} ({join(codes)})" for v, codes in groups.items()))
    lead = f"Across the {len(rows)} shown, they differ in " + ". ".join(differ) + "." if differ else f"The {len(rows)} shown have the same recorded values."
    return Result("compare", lead + (f" The same on all: {', '.join(same)}." if same else ""), {"results": state.results, "local_only": True})


def supplier_item_question(ctx, message):
    """Session 27.1: "supplier's hex bolt FICT-HB-1255G, have we got the same?": the supplier's row and our nearest approved product."""
    from .requests import asks_only, roles
    text = message.text
    if not re.search(r"\b(?:same|match\w*|equivalent|like\s+(?:it|that|ours)|already|compare\w*|differ\w*|ours)\b", text, re.I) or not (
            asks_only(text) or text.rstrip().endswith("?")) or not ctx_can_read_sources(ctx):
        return None
    found = roles(ctx, text)
    if found["products"] or found["new"] or len(found["rows"]) != 1 or len(found["rows"][0][1]) != 1:
        return None
    from .engine import Result
    row, lexicons = found["rows"][0][1][0], q.lexicon(ctx.workspace)
    told, cards = beside_ours(ctx, row, lexicons)
    words = lexicons.get(row.get("family") or "")
    values = ", ".join(f"{words.label_of(k)} {v}{_unit(words, k)}" for k, v in row["values"].items() if words and k in words.fields) if words else ""
    name = row["values"].get("item_no") or row["values"].get("supplier") or row["values"].get("supplier_code")
    return Result("source", f"{name} is in {row['name']}, row {row['row']}: {values}.{told} Supplier values are suggestions; you verify them.",
                  {"sources": [row], "local_only": True, **({"results": cards} if cards else {})})


def against_supplier(ctx, message, state):
    """"how's the supplier's 20 mm bearing different from our BRG-20-R?": one product's recorded values against the one current
    supplier row that describes the same size, field by field. Neither side is called right."""
    from .. import services, sources
    from .engine import Result, _restricted_keys
    text = message.text
    if not SUPPLIER.search(text) or not re.search(r"\b(?:differ\w*|compar\w+|versus|vs|against|same|match(?:es)?|agree)\b", text, re.I):
        return None
    lexicons = q.lexicon(ctx.workspace)
    items, _unknown = named_products(ctx, text, lexicons)
    target = items[0] if len(items) == 1 else None
    if target is None and not items and state.focus and state.focus.get("id") and not (state.planned or state.pending_create or state.draft):
        from ..models import Item
        target = Item.objects.filter(pk=state.focus["id"], workspace_id=ctx.workspace).first()
    release = services.latest_release(target) if target is not None and target.lifecycle == "active" else None
    words = lexicons.get(target.family) if target is not None else None
    if release is None or words is None:
        return None
    lead = next(iter(q.leading_sizes(target.family)), None)
    rows = []
    for document in sources.current(ctx.workspace).iterator(chunk_size=20):
        for row in document.rows:
            if (row.get("family") or sources.builtin_family(row, document.name)) == target.family:
                rows.append((document, row))
    same_size = [(d, r) for d, r in rows if lead and sources.same_value(lead, r["values"].get(lead), release.facts.get(lead))]
    best = same_size if len(same_size) == 1 else rows if len(rows) == 1 else []
    if len(best) != 1 and not _unknown:
        return None
    named = [(d, r) for d, r in rows if any(q.squash(str(r["values"].get(k) or "")) == q.squash(t) for k in ("item_no", "supplier", "supplier_code") for t in _unknown if r["values"].get(k))]
    if _unknown and len(named) != 1:
        return None
    document, row = named[0] if named else best[0]
    allowed = set(words.fields) - (_restricted_keys(target.family) if target.family not in q.BUILT_IN else set())
    keys = [k for k in words.fields if k in allowed and row["values"].get(k)]
    differ = [k for k in keys if not sources.same_value(k, row["values"][k], release.facts.get(k, ""))]
    agree = [k for k in keys if k not in differ]
    code = row["values"].get("item_no") or row["values"].get("supplier") or f"row {row['row']}"
    where = f"{code} ({document.name} row {row['row']})"
    parts = [f"{words.label_of(k)} {row['values'][k]}{_unit(words, k)} from the supplier, {release.facts.get(k) or 'not recorded'}{_unit(words, k)} on "
             f"{target.material_id}" for k in differ]
    reply = f"Comparing {target.material_id} with the supplier's {where}. " + (
        f"They differ in {'; '.join(parts)}." if parts else "Every value the supplier lists is the same as our record.")
    if agree:
        reply += f" The same: {join([words.label_of(k) for k in agree])}."
    reply += " Matching values don't prove that they are interchangeable."
    visible = {"document": str(document.pk), "name": document.name, "sheet": document.sheet, "row": row["row"], "page": row.get("page"), "values": {
        k: v for k, v in row["values"].items() if k in allowed | {"item_no", "supplier"}}, "text": row.get("text", ""), "issues": row["issues"],
               "gap": 0.0, "family": target.family}
    return Result("conflict", reply, {"sources": [visible], "focus": _focus(release), "local_only": True,
                                      "private": [v for v in (row["values"].get(k) for k in ("supplier", "supplier_code", "item_no")) if v]})


# ------------------------------------------------------------------------------------------------ supplier questions
SUPPLIER = re.compile(r"\b(?:(?:the|our|a|any|your|their|current|latest|imported|confirmed|of|on|in|from|by|with|to|does|do|has|have|did|what|is|"
                      r"are|anything|check|what's)\s+){0,8}(?:suppliers?|vendors?)(?:'s|'|s')?"
                      r"(?:\s+(?:price\s+)?(?:lists?|sheets?|files?|documents?|docs?|catalogues?|catalogs?|specs?|specifications?|data|"
                      r"rows?|lines?|info|information|parts?|range))?\b(?:'s)?", re.I)
SUPPLIER_VERBS = re.compile(r"\b(?:lists?|listed|offers?|offered|sells?|supply|supplies|carry|carries|stocks?|does|do|did|say|says|have|has|got|"
                            r"recommends?|quotes?|quoted|on|in|there)\b", re.I)
USING = re.compile(r"\b(?:use|using|take|apply|fill|copy|start|make|create|set|base[ds]?|build|from)\b", re.I)


def supplier_question(ctx, message, state, text=None, shared=(), families=()):
    """Supplier rows that satisfy the stated conditions: the catalogue query run over current confirmed documents."""
    text = message.text if text is None else text
    match = SUPPLIER.search(text)
    if not match or USING.search(text) or finder.approximate_in(text) or not ctx_can_read_sources(ctx):
        return None
    lexicons = q.lexicon(ctx.workspace)
    items, unknown = named_products(ctx, text, lexicons)
    if items or unknown:
        return None
    rest = SUPPLIER_VERBS.sub(" ", text[:match.start()] + " " + text[match.end():])
    that_size = bool(re.search(r"\b(?:that|the|this|same)\s+size\b", rest, re.I))
    rest = re.sub(r"\b(?:in|of|for|at)?\s*(?:that|the|this|same)\s+size\b", " ", rest, flags=re.I)
    readings = {k: q.read(rest, w) for k, w in lexicons.items() if not families or k in families}
    complete = {k: r for k, r in readings.items() if r.complete and not (r.query.extreme or r.query.count)}
    named = [k for k, r in complete.items() if r.family_named]
    chosen = named or list(complete)
    if not chosen or (any(r.family_named for r in readings.values()) and not named):
        return None
    plans = {}
    for k in chosen:
        conditions = [c for c in complete[k].query.conditions]
        if shared and (that_size or not conditions):
            conditions += [c for c in shared if c.field in lexicons[k].fields and c.field not in {x.field for x in conditions}]
        plans[k] = conditions
    if not any(plans.values()) and not named:
        return None
    return supplier_rows_with(ctx, plans, named, lexicons)


def supplier_rows_with(ctx, plans, named, lexicons):
    """Rows of the current confirmed supplier documents that meet typed conditions ({family: [Condition]})."""
    from .. import services, sources
    from .engine import Result, _restricted_keys
    chosen = list(plans)
    silent = set()
    found = []
    for document in sources.current(ctx.workspace).iterator(chunk_size=20):
        for row in document.rows:
            family = row.get("family") or sources.builtin_family(row, document.name)
            if family not in plans and family != "":
                continue
            conditions = plans.get(family) or (next(iter(plans.values())) if family == "" else [])
            if not conditions:
                if not named:
                    continue
            stated = [c for c in conditions if any(row_.get("values", {}).get(c.field) for row_ in document.rows)]
            silent |= {c.field for c in conditions} - {c.field for c in stated}
            if not stated and conditions:
                continue
            if all(c.holds(row["values"].get(c.field)) for c in stated):
                found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet, "row": row["row"],
                              "page": row.get("page"), "values": row["values"], "text": row.get("text", ""), "issues": row["issues"],
                              "gap": 0.0, "family": family})
    key = chosen[0]
    words = lexicons[key]
    asked = describe(plans[key], words) if len(chosen) == 1 else join(list(dict.fromkeys(
        describe(c, lexicons[k]) for k, c in plans.items() if c)), "or")
    if not found:
        return Result("source", f"No current supplier document has a row with {asked}.", {"sources": [], "local_only": True}) \
            if asked else None
    told = [lexicons[k].label_of(f) for f in silent for k in chosen[:1] if f in lexicons[k].fields]
    return supplier_rows_told(ctx, found, lexicons, chosen, "with " + (asked or words.plural), told)


def supplier_rows_told(ctx, found, lexicons, chosen, asked, told=()):
    """The reply and cards for a set of supplier rows."""
    from .. import services
    from .engine import Result, _restricted_keys
    words = lexicons[chosen[0]]
    if not found:
        return Result("source", f"No current supplier document has a row {asked}.", {"sources": [], "local_only": True})
    visible = []
    for r in found[:8]:
        if r["family"] in q.BUILT_IN or not r["family"]:
            visible.append(r)
        else:
            allowed = (set(services._fields(ctx.role, r["family"])) - _restricted_keys(r["family"])) | {"item_no"}
            visible.append({**r, "values": {k: v for k, v in r["values"].items() if k in allowed}})
    lines = []
    for r in visible[:4]:
        w = lexicons.get(r["family"]) or words
        code = r["values"].get("item_no") or r["values"].get("supplier") or r["values"].get("supplier_code") or f"row {r['row']}"
        facts = [_fact(w, k, v) for k, v in r["values"].items() if k in w.fields and v]
        lines.append(f"{code} in {r['name']} row {r['row']}" + (f" ({', '.join(facts)})" if facts else ""))
    text = (f"The current supplier documents have {len(found)} row{'s' if len(found) != 1 else ''} {asked}: "
            + "; ".join(lines) + ".")
    if told:
        text += f" The rows don't state the {join(told)}, so check that."
    text += " Values from supplier documents are suggestions; you verify them."
    private = [v for r in visible for v in (r["values"].get("supplier"), r["values"].get("supplier_code"), r["values"].get("item_no")) if v]
    return Result("source", text, {"sources": visible, "private": private, "local_only": True,
                                   "suggestions": ["Create a new product from the first supplier row"]})


def beside_ours(ctx, row, lexicons):
    """Session 27: "what's the supplier's bearing like compared to ours?": the approved product with most of the row's values, and what
    differs. Worded here; supplier values never leave DataDesk."""
    words = lexicons.get(row.get("family"))
    shared = [(k, v) for k, v in row["values"].items() if words is not None and k in words.fields and v not in (None, "")]
    if len(shared) < 2:
        return "", []
    lead = next((k for k in words.leading if any(k == key for key, _v in shared)), None)
    rows = list(q.rows_of(ctx.workspace, words.key))
    same = lambda rev, k, v: (q.decimal(rev.facts.get(k)) == q.decimal(v)) if words.fields[k][1] in ("decimal", "integer") else q.squash(
        rev.facts.get(k)) == q.squash(v)
    value = dict(shared).get(lead)
    pool = [r for r in rows if lead is None or same(r, lead, value)] or rows
    scored = sorted(pool, key=lambda r: (-sum(same(r, k, v) for k, v in shared), r.item.material_id))
    if not scored or not sum(same(scored[0], k, v) for k, v in shared):
        return f" None of our approved {words.plural} is close to it.", []
    best = scored[0]
    differs = [k for k, v in shared if not same(best, k, v)]
    if not differs:
        text = f" Our {best.item.material_id} records the same {join([words.label_of(k) for k, _v in shared])}."
    else:
        text = f" Our closest is {best.item.material_id}: " + "; ".join(
            f"{words.label_of(k)} {best.facts.get(k) or 'not recorded'}{_unit(words, k)} against the supplier's {dict(shared)[k]}{_unit(words, k)}" for k in differs) + (
            ". Everything else the row gives is the same." if len(differs) < len(shared) else ".")
    return text + " The same recorded values don't prove that one can replace the other.", [q.card(best)]


WHICH_ISSUE = re.compile(r"\b(?:which|what)\b.{0,30}\b(?:version|issue|edition)s?\b|\b(?:which|what)\b.{0,30}\b(?:list|sheet|file|document)s?\b.{0,25}\b(?:us(?:e|ing)|right|look\w*|current|latest|newest|from)\b|\b(?:up\s+to\s+date|current|latest|newest|old)\b.{0,25}\b(?:version|issue|list|sheet|file|document)s?\b", re.I)


def documents_in_use(ctx, message):
    """Session 27: "which version of the supplier's list are you using?": the confirmed documents in use and what each replaced."""
    from .. import sources
    from ..models import SourceDocument
    from .engine import Result
    if not SUPPLIER.search(message.text) or not WHICH_ISSUE.search(message.text) or re.search(r"\d|\b(?:say|says|said|have|has|list|lists|got|give|gives|show|shows)\b(?=.*\b(?:for|at|about|on|that|this|in)\b)", message.text, re.I) \
            or not ctx_can_read_sources(ctx):
        return None
    lines = []
    for document in sources.current(ctx.workspace):
        replaced = list(SourceDocument.objects.filter(workspace_id=ctx.workspace, superseded_by=document).values_list("name", flat=True))
        lines.append(f"{document.name} (added {document.created:%-d %B %Y}" + (f", replacing {join(replaced)}" if replaced else "") + ")")
    if not lines:
        return Result("source", "No supplier document has been confirmed yet, so I don't use any supplier values.", {"local_only": True, "aside": True})
    return Result("source", f"I only use the current confirmed supplier documents: {join(lines)}. A replaced document is kept as history and never used for new work.",
                  {"local_only": True, "aside": True})


def ctx_can_read_sources(ctx):
    from .. import access
    return access.can(ctx.user, ctx.workspace, "view")


# ------------------------------------------------------------------------------------------------ approved wording
WORDING = re.compile(r"\b(?:write|written|writing|spell|spelling|spelt|spelled|word|wording|worded|term|terms|terminology|phrase|call|called|"
                     r"name|named|naming|say|right|correct|correctly|proper|properly|preferred|prefer|official|officially|approved|standard|"
                     r"usual|usually|normal|normally|way|should|use|used|house\s+style|label)\b", re.I)
WORDING_ASK = re.compile(r"\b(?:write|written|spell\w*|spelt|word(?:ing|ed)|term\w*|phrase|proper|official\w*|preferred|correct|right)\b", re.I)


def wording_question(ctx, message, state):
    """"should I write Ucup or U-cup rod seal?": the approved term, or what the records use when none is approved."""
    from .. import knowledge
    from .engine import Result
    text = message.text
    if state.draft or state.pending_create or not WORDING_ASK.search(text) or not (
            "?" in text or re.match(r"\s*(?:what|is|should|which|how|do)\b", text, re.I)):
        return None
    lexicons = q.lexicon(ctx.workspace)
    items, unknown = named_products(ctx, text, lexicons)
    if items or unknown:
        return None
    rest = re.sub(r"[\"“”'‘’](?=\s|$|[?.,])|(?<=\s)[\"“”'‘’]", " ", WORDING.sub(" ", text))
    readings = {k: q.read(rest, w) for k, w in lexicons.items()}
    usable = [(k, r) for k, r in readings.items() if r.complete and len({c.field for c in r.query.conditions}) == 1 and not (
        r.query.extreme or r.query.count) and all(c.values and not isinstance(c.values[0], Decimal) for c in r.query.conditions)]
    if len(usable) != 1:
        return None
    family, reading = usable[0]
    words, condition = lexicons[family], reading.query.conditions[0]
    items = [i for i in knowledge.active(ctx.workspace) if i.kind == "term" and i.family in ("", family)]
    for item in items:
        names = [item.payload["preferred"], *item.payload.get("variants", [])]
        if {q.squash(v) for v in condition.values} & {q.squash(n) for n in names}:
            others = [v for v in names[1:] if v != names[0]]
            return Result("conventions", f"The approved term is “{names[0]}”." + (
                f" Some records still say {join([f'“{v}”' for v in others], 'or')}; use the approved term for new products." if others else ""),
                {"knowledge": [item.pk], "local_only": True})
    if len({q.squash(v) for v in condition.values}) != 1:
        return None
    counts = {}
    for rev in q.rows_of(ctx.workspace, family).filter(**{f"facts__{condition.field}__in": list(condition.values)}):
        counts[rev.facts[condition.field]] = counts.get(rev.facts[condition.field], 0) + 1
    if not counts:
        return None
    listed = join([f"“{v}” ({n} record{'s' if n != 1 else ''})" for v, n in sorted(counts.items(), key=lambda p: -p[1])])
    return Result("conventions", f"No term has been approved for that {words.label_of(condition.field)} yet. Approved records use {listed}. "
                                 "It only becomes the rule when someone proposes it on the Business knowledge page and another person "
                                 "approves it.", {"local_only": True})


# ------------------------------------------------------------------------------------------------ exports
EXPORTING = re.compile(r"\b(?:put|push|stick|send|add|drop|get|include|export|issue|release|email|give|pop|throw|chuck|move|load)\b.{0,60}\b(?:customer|"
                       r"client)\b.{0,20}\b(?:workbook|spreadsheet|sheet|file|excel|list|catalogue|export)\b|"
                       r"\b(?:put|push|stick|send|add|drop|get|include|pop|throw|chuck|load)\b.{0,60}\b(?:workbook|spreadsheet|excel)\b|"
                       r"\b(?:send|email|release|give)\b.{0,40}\bto\s+(?:the\s+|our\s+|a\s+)?(?:customer|client)s?\b", re.I)


def export_request(ctx, message, state):
    """"push X out to the customer workbook": who makes exports, where, and what stands in the way for this product."""
    from .. import services
    from .engine import Result
    text = message.text
    if not EXPORTING.search(text) or re.match(r"\s*(?:how|what|when|who|where|why)\b", text, re.I):
        return None
    items, _unknown = named_products(ctx, text, q.lexicon(ctx.workspace))
    reply = ("I can't make customer exports from the conversation. An export is made on the product page by someone with export "
             "permission; it uses the approved revision and customer-facing fields only.")
    for item in items[:2]:
        if item.lifecycle != "active":
            reply += f" {item.material_id} has been withdrawn, so it can't be exported."
        elif services.latest_release(item) is None:
            reply += f" {item.material_id} has no approved revision yet, so it can't be exported until it is approved."
        else:
            reply += f" {item.material_id} has an approved revision, so it can be exported there."
    return Result("action", reply, {"local_only": True, **({"focus": {"id": str(items[0].pk), "material_id": items[0].material_id,
                                    "family": items[0].family, "number": items[0].number}} if len(items) == 1 else {})})


# ------------------------------------------------------------------------------------------------ several questions at once
CLAUSE = re.compile(r"\s*[?;]\s*(?:and\s+|then\s+|also\s+)?|\s*,\s*(?:and\s+|then\s+|also\s+)?(?=(?:and|then|also|check|see|tell|show|find|what|which|how|"
                    r"does|do|is|are|has|have|can|could|if|would|let|who)\b)|\s+[-–]\s+|\s+(?:and|then)\s+(?=(?:check|see|tell|show|find|what|which|"
                    r"how|does|do|is|are|has|have|can|could|if|would|let|who)\b)", re.I)
LEAD_IN = re.compile(r"^\W*(?:(?:and|then|also|if\s+(?:not|so)|please|can\s+you|could\s+you|tell\s+me|let\s+me\s+know|check|see)[\s,]+)+", re.I)


CONDITIONAL = re.compile(r"^\W*(?:if\s+not|if\s+(?:we|you)\s+(?:don'?t|haven'?t|can'?t)|if\s+there\s+isn'?t|otherwise|failing\s+that|or\s+else)\b", re.I)
HAVE_IT = (r"\b(?:do|have|did)\s+we\s+(?:already\s+)?(?:have|got|stock|carry|hold|make|sell|do)\s+(?:it|that|one|them|those|this)\b|"
           r"\b(?:is|are)\s+(?:it|that|they|those)\s+(?:already\s+)?(?:in\s+our|one\s+of\s+ours|on\s+our|something\s+we)")
SAME_AS_ASKED = re.compile(r"\b(?:same|that|those|this|similar)\s+(?:size|sizes|dimensions?|one|ones)\b|\bthe\s+same\b|\bmatching\b|\b(?:anything|something|one)\s+like\s+"
                           r"(?:it|that|them|those)\b|\b(?:of\s+)?our\s+own\b|" + HAVE_IT, re.I)


def several(ctx, conversation, message, state, u):
    """Independent read-only questions in one message, each answered: a catalogue search, the supplier documents, what a new
    product needs, an approved term. Used only when every part is understood and at least two parts are different tasks."""
    from .engine import Result, family_fields
    from .requests import NEEDS, _family
    if state.draft or state.pending_create or state.planned or len(message.text) > 500:
        return None
    parts = [p.strip(" ,.") for p in CLAUSE.split(message.text) if p and p.strip(" ,.")]
    if not 2 <= len(parts) <= 4:
        return None
    done, shared, family, kinds, said_to_supplier = [], (), "", [], ""
    for part in parts:
        if CONDITIONAL.match(part) and kinds and kinds[-1] == "search":
            # Session 28: "is there an M10 A4 nut already? if not, set one up from the supplier's": the second part only applies
            # when the first finds nothing. When it finds products, nothing is started and the reply says so.
            if not (done[-1].data or {}).get("results") or (done[-1].data or {}).get("exact_missing"):
                return None
            done.append(Result("search", "We already have those, so I haven't started a new one. If you still want a separate product, "
                                         "say so and name the reference or supplier row.", {}))
            kinds.append("conditional")
            break
        if SUPPLIER.search(part) and not re.search(r"\b(?:price|cost|margin)\b", part, re.I):
            result = supplier_question(ctx, message, state, text=LEAD_IN.sub("", part), shared=shared)
            if result is None and shared and not USING.search(part) and re.search(r"\b(?:one|any|that|those|it|same)\b", part, re.I):
                result = supplier_question(ctx, message, state, text="supplier", shared=shared)
            kind = "supplier"
            # Session 28: "what's the supplier got for an 18 rod, and have we got anything the same size?": the size asked of the
            # supplier is what "the same size" means in the next part.
            asked = re.sub(r"\s+", " ", SUPPLIER.sub(" ", LEAD_IN.sub("", part))).strip()
            seen = interpret(ctx, asked, replace(state, criteria=None, configured_search=None, results=[])) if result is not None and not shared else None
            if seen is not None and seen[2].conditions:
                shared, said_to_supplier = tuple(c for c in seen[2].conditions if c.op == "in"), asked
            rows = (result.data or {}).get("sources") or [] if result is not None else []
            words = q.lexicon(ctx.workspace).get(rows[0].get("family")) if len(rows) == 1 else None
            if words is not None:
                # One supplier row: "the same size" is that row's own sizes, in this family's words.
                # "the same size" is the row's sizes; "the same thing" is every value it states that our records hold.
                whole = re.search(r"\bsame\s+(?:thing|one|item|product|part|spec)\b|" + HAVE_IT, message.text, re.I)
                sizes = [f"{words.label_of(k)} {v}" for k, v in rows[0]["values"].items()
                         if k in words.fields and str(v).strip() and (whole or words.fields[k][1] in ("decimal", "integer"))
                         and words.fields[k][1] != "text"]
                if sizes:
                    said_to_supplier = f"{words.plural} with " + ", ".join(sizes)
                    shared = shared or (True,)
        elif NEEDS.search(part) or re.search(r"\bwhat\b.*\b(?:need|require|take|tell|give)\b", part, re.I):
            family = family or _family(ctx, message.text, u)
            result = family_fields(ctx, conversation, message, state, None, family) if family else None
            kind = "needs"
        elif shared and said_to_supplier and SAME_AS_ASKED.search(part) and kinds and kinds[-1] == "supplier":
            result = _answer(ctx, conversation, message, replace(state, criteria=None, configured_search=None, results=[], focus=None,
                                                                 compared=[]), said_to_supplier, browse=True)
            kind = "search"
        else:
            # "is there an M10 A4 nut already?": "already" only says the employee expects it may exist.
            asked = re.sub(r"\s*\b(?:already|currently|existing)\b", "", LEAD_IN.sub("", part), flags=re.I)
            found = interpret(ctx, asked, replace(state, criteria=None, configured_search=None, results=[]))
            result = _answer(ctx, conversation, message, replace(state, criteria=None, configured_search=None, results=[], focus=None,
                                                                 compared=[]), asked) if found else None
            if result is not None:
                query = found[2]
                shared = tuple(c for c in query.conditions if c.op == "in")
                family = query.families[0] if len(query.families) == 1 else family
            kind = "search"
        if result is None:
            return None
        done.append(result)
        kinds.append(kind)
    if len(set(kinds)) < 2:
        return None
    data = {}
    for result in done:
        for key, value in result.data.items():
            if key in ("notes", "private", "suggestions"):
                data[key] = [*data.get(key, []), *[v for v in value or [] if v not in data.get(key, [])]]
            elif key not in data and key != "intent":
                data[key] = value
    data["suggestions"] = (data.get("suggestions") or [])[:3]
    return Result(done[0].intent, "\n\n".join(r.text for r in done), {**data, "local_only": True, "objectives_done": kinds})


DESCRIPTION_ASK = re.compile(r"\b(?:what|how|tell|show|give|preview|let\s+me\s+see|and)\b.{0,40}\bdescri(?:ption|be)\b|\bdescription\b.{0,30}\b(?:look|come\s+out|read|be|say)\b",
                             re.I)


def answer_description(ctx, conversation, message, state, text, data):
    """Session 28: "set up RS-281400 off RS-100167 and tell me what the description would come out as": the product is started and the
    description is previewed from the plan in the same reply, or DataDesk says which value it still needs to write it."""
    from types import SimpleNamespace
    from .engine import describe
    if data.get("intent") != "create" or "description" in data or not DESCRIPTION_ASK.search(message.text):
        return text, data
    if not (state.planned or state.pending_create or state.draft):
        return text, data
    shown = describe(ctx, conversation, message, state, SimpleNamespace(extraction={"claims": {}}, targets=[]))
    if shown is None or not shown.text:
        return text, data
    extra = {k: v for k, v in (shown.data or {}).items() if k in ("description", "missing") and k not in data}
    return f"{text} {shown.text}".strip(), {**data, **extra}


def answer_needs(ctx, conversation, message, state, text, data):
    """A new product was started and the employee also asked what is needed: the required fields still open are listed."""
    from .engine import _label, _plan_preview
    from .disclosure import required_fields
    from .requests import NEEDS
    planned = data.get("planned")
    if not planned or not planned.get("family") or not NEEDS.search(message.text) or data.get("intent") != "create":
        return text, data
    family = planned["family"]
    facts, _workings, _problem = _plan_preview(ctx, conversation, message, replace(state, planned=planned), family)
    words = q.lexicon(ctx.workspace).get(family)
    from .. import families
    labels = {} if family in q.BUILT_IN else families.labels(family)
    name = lambda k: _label(k) if family in q.BUILT_IN else re.sub(r"\s*\(.*?\)", "", labels.get(k, k)).lower()
    needed = [name(k) for k in required_fields(family) if k not in facts]
    if not needed or words is None:
        return text, data
    question = "What product code should"
    listed = f"Besides a product code, a {words.label} still needs its {join(needed)} before it can be reviewed. "
    if question in text:
        text = text.replace(question, listed + question, 1)
    else:
        text = f"{text} {listed}".strip()
    return text, {**data, "missing": [k for k in required_fields(family) if k not in facts]}
