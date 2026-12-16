"""Model-proposed operations, validated against the employee's own words (Session 22, D-108).

In a model-led turn the model may describe a product change as structured operations instead of leaving
DataDesk to re-read the sentence with patterns:

    {"field": "overall width", "change": "increase", "value": "<N1>"}     "half a millimetre wider"
    {"field": "surface finish", "change": "set", "value": "zinc plated"}  "... but zinc plated"

DataDesk never trusts the operation by itself. Every value must be grounded in the employee's message:

- a number is a placeholder <Nk> that DataDesk issued for a number (or number phrase such as "half a mm") the
  employee typed in this message; DataDesk resolves it locally, so the number itself never left;
- a choice value must be an allowed value of that field, and the employee's text must contain it (or a word
  unique to it among the field's values);
- the field must exist in the family and must not be restricted; units are converted by DataDesk;
- the direction of a change ("increase"/"decrease") is the model's reading, so the suggestion is marked as
  interpreted and the employee checks it like every other value.

Validated operations are stored on the employee message (`data["interpreted"]`) with the exact span and raw
text. Every reader that rebuilds a plan or re-checks evidence regrounds them against the stored text, and then
merges them with DataDesk's own deterministic reading. A deterministic labelled value wins over an
interpretation of the same field; an interpretation fills a value the patterns missed, settles an ambiguity
the patterns reported, or replaces a pattern claim that used the same number for another field.

Calculations, validation, evidence, permissions, approval and export stay in DataDesk.
"""
import re
from decimal import Decimal, InvalidOperation

from . import vocabulary

VERSION = 1
UNIT_AFTER = re.compile(r"\s*(mm\b|millimet(?:re|er)s?\b|mil\b|mils\b|cm\b|centimet(?:re|er)s?\b|inch(?:es)?\b|in\b(?!\s+[a-z])|\")",
                        re.I)
PUNCT = ".,;:!?()\"'"
NUMBER = re.compile(r"^\d+(?:[.,]\d+)?$")
PLURAL_SIZE = re.compile(r"^(\d{1,3}(?:\.\d+)?)'?s$", re.I)        # "the 17s" (a shared value such as "12.9s" is sent as the value)
NUMBER_UNIT = re.compile(r"^(\d+(?:\.\d+)?)(mm|cm|in)$", re.I)


# ------------------------------------------------------------------------------------------------ numbers
def number_tokens(text):
    """Numbers the employee typed, in the order masking-v3 numbers them (<N1>, <N2> ...).

    Each is {"value", "span", "raw"}: value as typed (digits), span and raw of the exact text in the message
    (for a number phrase, the whole phrase: "half a mm" -> value 0.5)."""
    phrases = vocabulary.number_phrases(text)
    tokens = []
    for match in re.finditer(r"\S+", text):
        start, end = match.span()
        phrase = next((p for p in phrases if p[0] < end and start < p[1]), None)
        if phrase:
            if start <= phrase[0] < end or start == phrase[0]:
                if not any(t["span"] == [phrase[0], phrase[1]] for t in tokens):
                    tokens.append({"value": phrase[2], "span": [phrase[0], phrase[1]], "raw": text[phrase[0]:phrase[1]]})
            continue
        raw = match[0]
        from .projection import SIZES
        joined = SIZES.search(raw) if re.search(r"\d[x×]\d", raw, re.I) else None
        if joined:                      # "45x55x5.5": three sizes (Session 27); "M8x40": the thread and one size
            for part in re.finditer(r"(?<![A-Za-z\d.])\d+(?:\.\d+)?", re.sub(r"[x×]", " ", raw, flags=re.I)):
                tokens.append({"value": part[0], "span": [start + part.start(), start + part.end()], "raw": part[0]})
            continue
        lead = len(raw) - len(raw.lstrip(PUNCT))
        core = raw.strip(PUNCT)
        if not core:
            continue
        cstart = start + lead
        unit = NUMBER_UNIT.fullmatch(core)
        if unit:
            tokens.append({"value": unit[1], "span": [cstart, cstart + len(unit[1])], "raw": unit[1]})
        elif PLURAL_SIZE.fullmatch(core):
            size = PLURAL_SIZE.fullmatch(core)[1]
            tokens.append({"value": size, "span": [cstart, cstart + len(size)], "raw": size})
        elif NUMBER.match(core) and NUMBER.fullmatch(core):
            tokens.append({"value": core, "span": [cstart, cstart + len(core)], "raw": core})
    return tokens


def placeholders(text, masked_numbers):
    """{"<N1>": token} aligned with the placeholders masking issued; None when they can't be aligned."""
    tokens = number_tokens(text)
    if len(tokens) > len(masked_numbers):       # "12.9s" was sent as the shared value 12.9, not as a number
        values = list(masked_numbers.values())
        tokens = [t for t in tokens if not (text[t["span"][1]:t["span"][1] + 1].lower() in ("s", "'") and t["value"] not in values)]
    ordered = [masked_numbers[k] for k in sorted(masked_numbers, key=lambda k: int(k[2:-1]))]
    if [t["value"] for t in tokens[:len(ordered)]] != ordered:
        return None
    return {f"<N{i + 1}>": t for i, t in enumerate(tokens[:len(ordered)])}


def _amount(raw):
    """Decimal value of a stored raw number or number phrase."""
    raw = raw.strip()
    try:
        return Decimal(raw.replace(",", "."))
    except InvalidOperation:
        pass
    for tail in (" mm", " mm wider"):          # a phrase is only a number before a millimetre unit
        found = vocabulary.number_phrases(raw + tail)
        if len(found) == 1 and found[0][0] == 0 and found[0][1] == len(raw):
            return Decimal(found[0][2])
    word = vocabulary.NUMBER_WORDS.get(raw.lower())
    return Decimal(word) if word is not None else None


def _unit_after(text, end):
    match = UNIT_AFTER.match(text, end)
    if not match:
        return ""
    unit = match[1].lower()
    return "mm" if unit in ("mil", "mils") else unit


def _convert(raw, unit, f):
    from .schema import convert, to_text
    amount = _amount(raw)
    if amount is None or amount <= 0:
        return None, f"“{raw}” isn't a usable number"
    value, note, _converted = convert(to_text(amount), unit, f)
    return value, note


# ------------------------------------------------------------------------------------------------ fields
class ChoiceField:
    """A built-in open choice field (grade, classification) whose allowed values are the catalogue's own."""

    def __init__(self, key, label, choices):
        self.key, self.label, self.type, self.access, self.unit = key, label, "choice", "public", ""
        self.choices, self.aliases, self.required, self.reuse = list(choices), [], True, True

    @property
    def name(self):
        return self.label.lower()


def _spellings(workspace, name):
    """The recorded values of an open field, each once in its most used spelling. Older records hold "Flat Gasket" beside "Flat
    gasket"; a new product never takes the stray spelling (Session 27)."""
    from . import query
    return query.memo(f"spellings:{name}", workspace, lambda: _count_spellings(workspace, name))


def _count_spellings(workspace, name):
    from django.db.models import Count
    from ..catalogue import released_revisions
    counted = released_revisions(workspace).order_by().values_list(f"facts__{name}").annotate(n=Count("pk"))
    kept = {}
    for value, _n in sorted(counted, key=lambda row: (-row[1], str(row[0]))):
        if value not in ("", "?", "N/A", None):
            kept.setdefault(_fold(value), value)
    return sorted(kept.values())


def fields_for(workspace, family):
    """The fields an operation may name for this family, as schema Field objects."""
    from . import schema
    spec = schema.for_family(family)
    if spec is None:
        return []
    fields = list(spec.fields)
    if family in ("rod", "gasket"):
        fields += [ChoiceField("grade", "Material grade", _spellings(workspace, "grade")),
                   ChoiceField("classification", "Classification", _spellings(workspace, "classification"))]
    return [f for f in fields if f.access != "restricted"]


def _fold(text):
    return re.sub(r"[\s_()-]+", " ", str(text).casefold().replace("(mm)", "")).strip()


def resolve_field(fields, name):
    wanted = _fold(name)
    if not wanted:
        return None
    for f in fields:
        if wanted in {_fold(f.key), _fold(f.label), _fold(f.name), *(_fold(a) for a in f.aliases)}:
            return f
    close = [f for f in fields if wanted in _fold(f.label) or _fold(f.name) in wanted]
    return close[0] if len(close) == 1 else None


def _choice_span(text, f, value):
    """(choice, span) when the employee's text names this allowed value; otherwise (None, None)."""
    wanted = _fold(value)
    choice = next((c for c in f.choices if _fold(c) == wanted), None)
    if choice is None:
        # "zinc" for "Zinc plated": the model may pass the employee's own word.
        owners = [c for c in f.choices if wanted and all(w in _fold(c).split() for w in wanted.split())]
        choice = owners[0] if len(owners) == 1 else None
    if choice is None or choice == "N/A":
        return None, None
    pattern = r"(?<![\w.-])" + r"[\s-]+".join(re.escape(w) for w in _fold(choice).split()) + r"(?![\w-]|\.\d)"
    match = re.search(pattern, text, re.I)
    if match:
        return choice, list(match.span())
    # A word unique to this value among the field's values ("zinc", "galv", "a4").
    folded_choices = {c: _fold(c).split() for c in f.choices if c != "N/A"}
    for word in folded_choices[choice]:
        if len(word) < 2 or word in ("the", "and", "plain") and choice.casefold() != "plain":
            continue
        if sum(1 for words in folded_choices.values() if word in words) != 1:
            continue
        match = re.search(r"(?<![\w.-])" + re.escape(word) + r"(?![\w-])", text, re.I)
        if match:
            return choice, list(match.span())
    return None, None


# ------------------------------------------------------------------------------------------------ validation
COMPARATIVE_AFTER = re.compile(r"\s*(?:mm|millimet(?:re|er)s?|mils?)?\s*(wider|narrower|longer|shorter|thicker|thinner)\b",
                               re.I)
COMPARATIVE_FIELD = {"wider": ("width",), "narrower": ("width",), "longer": ("length",), "shorter": ("length",),
                     "thicker": ("thick", "width"), "thinner": ("thick", "width")}


def validate(text, fields, changes, numbers):
    """(operations, problems) for the model's proposed changes. `numbers` maps placeholders to number tokens."""
    ops, problems, seen = [], [], set()
    for change in changes or []:
        if not isinstance(change, dict):
            problems.append("a change was not understood")
            continue
        name, kind, value = (str(change.get(k) or "").strip() for k in ("field", "change", "value"))
        if _fold(name) in ("family", "product family", "type", "product type", "kind"):
            continue            # the family follows from the reference or the employee's words, never from a change
        f = resolve_field(fields, name)
        if f is None:
            problems.append(f"“{name}” is not a field of this product")
            continue
        if f.key in seen:
            problems.append(f"the {f.name} was changed twice in one message; ask which is meant")
            continue
        if kind == "as_reference":
            # Session 27: "ignore that, leave the width as it was": the reference's own value, like the patterns' reading of it.
            if not re.search(r"[A-Za-z]", text):
                problems.append(f"the {f.name} was not mentioned")
                continue
            seen.add(f.key)
            ops.append({"field": f.key, "kind": "keep", "span": [0, 0], "raw": "", **({"choice": True} if f.type == "choice" else {})})
            continue
        if kind not in ("set", "increase", "decrease"):
            problems.append(f"unknown change for the {f.name}")
            continue
        numeric = f.type in ("decimal", "integer")
        if kind != "set" and not numeric:
            problems.append(f"the {f.name} can't be increased or decreased")
            continue
        if numeric:
            token = numbers.get(value)
            if token is None:
                # Session 27: "bring the width down by one": the number the employee said in words, whichever way it is passed on.
                said = value.lower() if value.lower() in vocabulary.NUMBER_WORDS else next(
                    (w for w, n in vocabulary.NUMBER_WORDS.items() if str(n) == value), "")
                spoken = re.search(r"\bby\s+(" + re.escape(said) + r")\b(?!\s+of\b)", text, re.I) if said else None
                if spoken:
                    token = {"value": str(vocabulary.NUMBER_WORDS[said]), "span": list(spoken.span(1)), "raw": spoken[1]}
            if token is None and f.type == "integer" and value.lower() in vocabulary.NUMBER_WORDS:
                match = re.search(r"\b" + re.escape(value) + r"\b", text, re.I)
                token = {"value": str(vocabulary.NUMBER_WORDS[value.lower()]), "span": list(match.span()),
                         "raw": match[0]} if match else None
            if token is None:
                problems.append(f"use a number the employee typed for the {f.name}")
                continue
            unit = _unit_after(text, token["span"][1])
            amount, note = _convert(token["raw"], unit, f)
            if amount is None:
                problems.append(note or f"the {f.name} could not be read")
                continue
            op = {"field": f.key, "span": token["span"], "raw": token["raw"], "unit": unit}
            word = COMPARATIVE_AFTER.match(text, token["span"][1])
            stem = COMPARATIVE_FIELD.get(word.group(1).lower()) if word else None
            if kind != "set" and stem and not any(s in f.key for s in stem):
                # Session 24 (F22-01 matched run): "1 mm wider" was applied to the outer diameter. The employee's own
                # comparative word names the dimension; a different field is refused.
                problems.append(f"the employee said “{word.group(1)}”, which changes the {stem[0]}, not the {f.name}")
                continue
            if kind == "set":
                op.update(kind="set", value=amount)
            else:
                op.update(kind="delta", delta=("-" if kind == "decrease" else "") + amount)
        else:
            if f.type != "choice":
                problems.append(f"DataDesk reads the {f.name} directly from your words")
                continue
            if value in numbers:
                value = numbers[value]["raw"]           # Session 27: "make it 10.9" for a strength grade recorded as 10.9
            choice, span = _choice_span(text, f, value)
            if choice is None:
                problems.append(f"“{value}” is not an allowed {f.name} named in the message")
                continue
            op = {"field": f.key, "kind": "set", "value": choice, "span": span, "raw": text[span[0]:span[1]]}
        seen.add(f.key)
        ops.append(op)
    return ops, problems


def grounded(text, fields, ops):
    """The stored operations that still hold for this exact text and these fields (read-time re-check)."""
    by_key = {f.key: f for f in fields}
    kept = []
    for op in ops or []:
        f = by_key.get(op.get("field"))
        span = op.get("span") or [0, 0]
        if op.get("kind") == "rest":
            if op.get("raw") and text[span[0]:span[1]] == op["raw"]:
                kept.append(op)
            continue
        if f is None or text[span[0]:span[1]] != op.get("raw"):
            continue
        if op.get("kind") == "keep":
            kept.append(op)
            continue
        if f.type in ("decimal", "integer"):
            if _unit_after(text, span[1]) != op.get("unit", ""):
                continue
            amount, _note = _convert(op["raw"], op.get("unit", ""), f)
            if amount is None:
                continue
            if op.get("kind") == "set" and op.get("value") == amount:
                kept.append(op)
            elif op.get("kind") == "delta" and (op.get("delta") in (amount, "-" + amount) or (
                    op.get("more") and op.get("step") in (amount, "-" + amount))):
                kept.append(op)             # Session 28: a further change stores its running total; its own words give the step
        elif op.get("kind") == "set":
            choice, found = _choice_span(text, f, op.get("raw", ""))
            if choice == op.get("value") and found is not None:
                kept.append(op)
    return kept


# ------------------------------------------------------------------------------------------------ storage
def stored(message, family=None):
    data = (getattr(message, "data", None) or {}).get("interpreted") or {}
    if family and data.get("family") not in (None, "", family):
        return []
    return data.get("ops") or []


def code_of(message):
    """The new product code the model pointed at, regrounded (an exact token of the message), or ''."""
    data = (getattr(message, "data", None) or {}).get("interpreted") or {}
    code = data.get("code") or {}
    span = code.get("span") or [0, 0]
    value = code.get("value", "")
    if value and message.text[span[0]:span[1]] == value:
        return value
    return ""


def store(message, family, ops, code=None, by="ai"):
    """Record the validated interpretation on the employee message (DataDesk's own record of what it understood).

    Session 29 (D-195): each newly stored reading records who made it. DataDesk's own rules ("and another half", "1 not 0.5",
    a grade named in a changed copy) are marked `rules` so the plan never labels them "read by AI"; readings kept from
    before are unchanged."""
    from ..models import Message
    before = ((message.data or {}).get("interpreted") or {}).get("ops") or []
    if by == "datadesk":
        ops = [op if op in before else {**op, "rules": True} for op in ops]
    data = dict(message.data or {})
    entry = {"version": VERSION, "family": family, "ops": ops}
    if code:
        entry["code"] = code
    data["interpreted"] = entry
    message.data = data
    Message.objects.filter(pk=message.pk, author="employee").update(data=data)


def ops_for(message, schema_view, workspace=None):
    """Grounded operations of this message for this family view (configured families and built-in numbers)."""
    raw = stored(message, schema_view.key)
    if not raw:
        return []
    fields = list(schema_view.fields)
    if workspace is not None and schema_view.key in ("rod", "gasket"):
        fields = fields_for(workspace, schema_view.key)
    return grounded(message.text, fields, raw)


# ------------------------------------------------------------------------------------------------ overlays
def _overlaps(a, b):
    return a[0] < b[1] and b[0] < a[1]


def overlay(understood, ops):
    """Merge grounded operations into a schema reading (schema.Understood), in place."""
    for op in ops:
        key, span = op["field"], op["span"]
        if op["kind"] == "rest":
            continue                # read by schema.understand with the family's own sizes
        if op["kind"] == "keep":
            understood.claims.pop(key, None)
            understood.relative = [r for r in understood.relative if r["field"] != key]
            if op.get("choice"):
                understood.restored.append(key)
            else:
                understood.relative.append({"field": key, "delta": "0", "span": [0, 0], "raw": "", "anchor": "reference",
                                            "interpreted": not op.get("rules")})
            continue
        # A pattern claim that used this same number for another field gives way to the interpretation.
        for other, claim in list(understood.claims.items()):
            if other != key and _overlaps(claim.get("span") or [0, 0], span):
                understood.claims.pop(other)
        understood.relative = [r for r in understood.relative
                               if not (_overlaps(r["span"], span) and r["field"] != key)]
        understood.unplaced = [u for u in understood.unplaced if not _overlaps(u["span"], span)]
        if op["kind"] == "set":
            existing = understood.claims.get(key)
            if existing and not existing.get("conflict") and existing["value"] == op["value"]:
                continue
            # Session 27: "find the 70 long bolt, copy it at 65": the pattern took the reference's 70 for the new length while the
            # validated request said 65. Both numbers are the employee's; the request says which one is the new value.
            understood.claims[key] = {"value": op["value"], "span": list(span), "raw": op["raw"], "interpreted": not op.get("rules")}
            understood.ambiguous = [a for a in understood.ambiguous if a.get("field") != key]
        else:
            if _overlaps((understood.claims.get(key) or {}).get("span") or [0, 0], span):
                # "lose 4 teeth": the pattern read a total of 4 from the number the validated request says is the change.
                understood.claims.pop(key)
            if any(r["field"] == key for r in understood.relative):
                continue
            understood.relative.append({"field": key, "delta": op["delta"], "span": list(span), "raw": op["raw"],
                                        "interpreted": not op.get("rules"), **({"more": True} if op.get("more") else {})})
    return understood


def overlay_claims(claims, ops, code=""):
    """Merge grounded operations into built-in extraction claims ({field: {"id","value","span"}}), returning a copy."""
    merged = dict(claims)
    for op in ops:
        key, span = op["field"], op["span"]
        if op["kind"] == "delta" and _overlaps((merged.get(key) or {}).get("span") or [0, 0], span):
            merged.pop(key)             # the number is the size of the change, not the new value
        if op["kind"] != "set":
            continue
        for other, claim in list(merged.items()):
            if other != key and other not in ("material_id", "family", "reference") and _overlaps(
                    claim.get("span") or [0, 0], span):
                merged.pop(other)
        if key not in merged or merged[key].get("value") != op["value"]:
            merged[key] = {"id": key, "value": op["value"], "span": list(span), "interpreted": not op.get("rules")}
    if code and "material_id" not in merged:
        merged["material_id"] = {"id": "material_id", "value": code["value"], "span": list(code["span"]),
                                 "interpreted": True}
    return merged


def claims_of(message, workspace=None):
    """Built-in extraction claims of a stored employee message with its grounded interpretation merged in."""
    from .extract import extract
    claims = extract(message.text)["claims"]
    data = (getattr(message, "data", None) or {}).get("interpreted") or {}
    if not data:
        return claims
    family = data.get("family") or ""
    ops = []
    if family in ("rod", "gasket") and workspace is not None:
        ops = grounded(message.text, fields_for(workspace, family), data.get("ops") or [])
    code = data.get("code") if code_of(message) else None
    return overlay_claims(claims, ops, code)


# ------------------------------------------------------------------------------------------------ selection
GENERIC_WORDS = {"rod", "seal", "seals", "gasket", "gaskets", "bearing", "bearings", "bolt", "bolts", "nut", "nuts",
                 "washer", "washers", "the", "and", "of", "one", "ones", "a", "an", "mm", "with", "in", "version",
                 "type", "deep", "groove", "pulley", "housing", "mount"}


# Session 25: the words of a "the ... one" description that must fit the product it selects. Without this, a single
# shown product was selected by a generic word elsewhere in the sentence ("start a new bearing from the rubber sealed
# one" picked the open bearing because its classification is "Bearing"; long offline conversation).
DESCRIBED_PHRASE = re.compile(r"\b(?:the|that)\s+((?:[\w.'-]+\s+){1,3})(?:one|version|option|variant)s?\b", re.I)
NOT_VALUE_WORDS = GENERIC_WORDS | {
    "same", "other", "previous", "existing", "current", "original", "right", "correct", "earlier", "new", "old",
    "shown", "listed", "mentioned", "that", "this", "first", "second", "third", "fourth", "fifth", "last", "closest",
    "nearest", "top", "best", "approved", "draft", "supplier", "supplier's", "suppliers", "catalogue", "standard",
    "usual", "normal", "similar", "cheaper", "cheapest", "expensive", "bore", "width", "wide", "od", "id", "outer",
    "outside", "inner", "inside", "length", "long", "thick", "thickness", "pitch", "nominal", "size", "teeth", "tooth",
    "metric", "product", "item", "part", "reference", "base", "from", "for", "to", "on", "our", "your", "my", "we",
    "pulleys", "housings", "it", "is", "was", "you", "i", "x",
    # Field names are not values ("the class 8 one": the number decides).
    "class", "property", "grade", "strength", "finish", "thread", "threads", "closure", "clearance", "construction",
    "material", "pack", "packs", "quantity", "hole", "holes", "fixing", "fixings", "seat", "classification", "rated",
    "rating", "coating", "plating", "profile", "series", "style"}


def _phrase_words(text):
    words = []
    for match in DESCRIBED_PHRASE.finditer(text):
        for word in re.sub(r"[\s_,;:()/-]+", " ", match[1].casefold()).split():
            word = word.strip(".'")
            if len(word) >= 2 and word not in NOT_VALUE_WORDS and not re.fullmatch(r"\d+(?:\.\d+)?(?:mm)?", word):
                words.append(word)
    return words


def _fits_phrase(row, words):
    """True when no descriptive word was given, or at least one of them is in the product's recorded values."""
    if not words:
        return True
    tokens = set()
    for value in [*_row_values(row).values(), row.get("material_id") or ""]:
        tokens.update(w.strip(".") for w in re.sub(r"[\s_,;:()/-]+", " ", str(value).casefold()).split())
    return any(word in tokens for word in words)


def _row_values(row):
    values = {"classification": row.get("classification"), "grade": row.get("grade")}
    values.update(row.get("dimensions") or {})
    values.update(row.get("facts") or {})
    return {k: str(v) for k, v in values.items() if v not in (None, "") and k not in (
        "cost", "notes", "drawing", "drawing_rev", "supplier", "supplier_code", "alt_names")}


def _numbers_in(text):
    found = set()
    for match in re.finditer(r"(?<![\w.-])(\d+(?:\.\d+)?)(?![\d-])", text):
        after = text[match.end():match.end() + 3]
        if re.match(r"[A-Za-z]", after) and not re.match(r"mm\b|mm\W|mm$", after, re.I):
            continue          # part of a code or word ("45ABC"), not a measurement
        try:
            found.add(Decimal(match[1]))
        except InvalidOperation:
            pass
    return found


def _as_number(value):
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


# Session 23: an amount with a comparative ("0.5 narrower", "half a mm wider") is a CHANGE to the new product, never
# a way of choosing the reference. Without this, "use the HN85 one and make it 0.5 narrower" picked the narrower of
# two HN85 seals instead of asking (F22-07, re-checked live).
CHANGE_PHRASE = re.compile(r"\b(?:\d+(?:[.,]\d+)?|half|quarter|one\s+and\s+a\s+half|an?|one|two|three)(?:\s+(?:of\s+)?an?)?"
                           r"\s*(?:mm|millimet(?:re|er)s?|mils?)?\s*(?:wider|narrower|bigger|smaller|larger|thicker|"
                           r"thinner|longer|shorter|more|less)\b", re.I)


CHANGE_CLAUSE = re.compile(r"(?:,\s*|\s+)(?:but|except|only|and\s+make\s+it|make\s+it|with\s+(?:a\s+)?(?:different|new)|"
                           r"changed?\s+to|set\s+(?:the|it)|(?:and\s+)?(?:call|code|name)\s+it|code\s+(?=[A-Z0-9]+-)|"
                           r"(?<=\bone)\s+with)\b.*$",
                           re.I | re.S)


# Session 25 (D-141): "based on the 20 bore rubber sealed one, C3": after a described "... one" a comma starts the change
# (unless another description follows: "the open one, the sealed one").
AFTER_ONE = re.compile(r"(?<=\bone)\s*,\s*(?!(?:and\s+)?(?:the|that|this|those|these)\b|please\b).+$", re.I | re.S)


# Session 25 (D24-13): a trailing question ("..., what's still missing?") is never part of a product description.
QUESTION_TAIL = re.compile(r"[,;:]\s*(?:and\s+|so\s+|then\s+)?(?:what(?:'s|\s+is|\s+else)?|which|how|is|are|can|could|do|does|"
                           r"anything)\b[^,;]*\?*\s*$", re.I)
# A "one with ..." clause can describe the product ("the one with the 46 OD") or change it ("the foot mount one with 4
# fixings"); select_text tries the description without it only when the full words match no product.
ONE_WITH = re.compile(r"(?<=\bone)\s+with\b.*$", re.I | re.S)


def description_part(text):
    """The part of a message that describes an existing product: what follows "but", "make it" or "except" is a
    change to the new product ("the open one, but rubber sealed and C3"), never part of the description."""
    return AFTER_ONE.sub("", CHANGE_CLAUSE.sub("", QUESTION_TAIL.sub("", text)))


def described(text, rows):
    """Rows a description names, best matches first (Session 22).

    A recorded value counts when the description contains it (or every distinctive word of it); a number counts
    when it equals the value. A row is ruled out when the description names another value of the same field
    that the row does not have ("the open one" rules out the sealed rows). Returns the best-scoring rows."""
    text = CHANGE_PHRASE.sub(" ", description_part(text))
    rows = [r for r in rows if r and r.get("material_id")]
    unique = {}
    for row in rows:
        unique.setdefault(row["material_id"], row)
    rows = list(unique.values())
    if not rows:
        return []
    folded = " " + re.sub(r"[\s_,;:()/-]+", " ", text.casefold()).strip() + " "
    numbers = _numbers_in(text)
    pool = {}
    for row in rows:
        for key, value in _row_values(row).items():
            pool.setdefault(key, set()).add(value)

    def mentioned(key, value):
        if _as_number(value) is not None:
            return False
        phrase = re.sub(r"[\s_-]+", " ", value.casefold()).strip()
        if len(phrase) >= 2 and f" {phrase} " in folded:
            return True
        others = [re.sub(r"[\s_-]+", " ", v.casefold()).split() for v in pool.get(key, ()) if v != value]
        words = [w for w in phrase.split() if w not in GENERIC_WORDS and len(w) >= 2]
        distinctive = [w for w in words if not any(w in o for o in others)]
        return any(f" {w} " in folded for w in distinctive)

    numeric_fields = {}
    for key, values in pool.items():
        for value in values:
            number = _as_number(value)
            if number is not None and number in numbers:
                numeric_fields.setdefault(number, set()).add(key)
    if numbers and any(n not in numeric_fields for n in numbers):
        # Session 24 (D24-07): a number in the description that no product in this pool has means the described
        # product is not in this pool; a near match is never substituted for it.
        return []
    phrase_words = [] if EXTREME.search(text) else _phrase_words(text)
    scored = []
    for row in rows:
        values = _row_values(row)
        score, excluded = 0, not _fits_phrase(row, phrase_words)
        for key, value in values.items():
            if mentioned(key, value):
                score += 1
            elif any(mentioned(key, other) for other in pool.get(key, ()) if other != value):
                excluded = True
        for number, keys in numeric_fields.items():
            if len(keys) == 1:
                key = next(iter(keys))
                if _as_number(values.get(key)) == number:
                    score += 1
                elif key in values:
                    excluded = True
            elif any(_as_number(values.get(k)) == number for k in keys):
                score += 1
        if not excluded:
            scored.append((score, row))
    extreme = EXTREME.search(text)
    if extreme:
        # "the one with the smaller outside diameter", "the longest of those": a recorded value decides.
        field_words, larger = EXTREME_WORDS[extreme[1].lower()]
        named = next((key for key, words in FIELD_WORDS.items() if re.search(words, text, re.I)), None)
        keys = [named] if named else list(field_words)
        best = max((score for score, _row in scored), default=0)
        candidates = [(score, row) for score, row in scored if score == best]
        if len(candidates) == 1:
            return [candidates[0][1]]
        for key in keys:
            known = [(_as_number(_row_values(row).get(key)), score, row) for score, row in candidates
                     if _as_number(_row_values(row).get(key)) is not None]
            if len(known) >= 2:
                target = (max if larger else min)(value for value, _s, _r in known)
                if sum(1 for value, _s, _r in known if value != target):
                    return [row for value, _s, row in known if value == target]
                # Cycle 4 (E25-02): every candidate has the same value ("the narrowest of the 4 mm ones" with two 4 mm
                # seals): a genuine tie. The tied rows are returned so callers ask which one, instead of treating
                # the description as matching nothing.
                return [row for _value, _s, row in known]
        return []
    scored = [(score, row) for score, row in scored if score]
    if not scored:
        return []
    best = max(score for score, _row in scored)
    top = [row for score, row in scored if score == best]
    if len(top) > 1 and numeric_fields:
        # Session 24 (F23-15): an unqualified number matching different dimensions in different rows ("the 15 mm open
        # one": bore 15 in one bearing, width 15 in another) names the family's leading dimension, the first numeric
        # field in the record's own field order (nominal for seals, bore for bearings, thread size for bolts).
        def lead(row):
            numeric_keys = [k for k, v in _row_values(row).items() if _as_number(v) is not None]
            # Seal and gasket result rows list outer and width before nominal; their leading size is nominal.
            numeric_keys.sort(key=lambda k: k != "nominal_mm")
            hits = [numeric_keys.index(k) for n, keys in numeric_fields.items() for k in keys
                    if k in numeric_keys and _as_number(_row_values(row).get(k)) == n]
            return min(hits) if hits else 99
        first = min(lead(row) for row in top)
        narrowed = [row for row in top if lead(row) == first]
        if 0 < len(narrowed) < len(top):
            return narrowed
    return top


EXTREME = re.compile(r"\b(smaller|smallest|bigger|biggest|larger|largest|wider|widest|narrower|narrowest|longer|longest|"
                     r"shorter|shortest|thicker|thickest|thinner|thinnest)\b", re.I)
_SIZE = ("outer_mm", "nominal_mm", "bore_mm", "seat_mm")
EXTREME_WORDS = {"smaller": (_SIZE, False), "smallest": (_SIZE, False), "bigger": (_SIZE, True), "biggest": (_SIZE, True),
                 "larger": (_SIZE, True), "largest": (_SIZE, True), "wider": (("width_mm",), True),
                 "widest": (("width_mm",), True), "narrower": (("width_mm",), False), "narrowest": (("width_mm",), False),
                 "longer": (("length_mm",), True), "longest": (("length_mm",), True), "shorter": (("length_mm",), False),
                 "shortest": (("length_mm",), False), "thicker": (("thickness_mm", "width_mm"), True),
                 "thickest": (("thickness_mm", "width_mm"), True), "thinner": (("thickness_mm", "width_mm"), False),
                 "thinnest": (("thickness_mm", "width_mm"), False)}
FIELD_WORDS = {"outer_mm": r"\b(?:outer|outside|od|o\.d\.)\b", "width_mm": r"\b(?:width|wide)\b",
               "nominal_mm": r"\b(?:nominal|rod\s+size)\b", "bore_mm": r"\b(?:bore|shaft)\b", "seat_mm": r"\bseat\b",
               "length_mm": r"\b(?:length|long)\b", "thickness_mm": r"\b(?:thickness|thick)\b",
               "inner_mm": r"\b(?:inner|inside|id)\b", "pitch_mm": r"\bpitch\b"}


COMPARE_LEAD = re.compile(r"^.*?\b(?:compare|comparing|difference\s+between|differences\s+between|what\s+separates|"
                          r"how\s+do|what(?:'s|\s+is)\s+different\s+(?:about|between))\b", re.I | re.S)
SPLIT = re.compile(r"\s+(?:with|and|vs\.?|versus|against|to|from)\s+", re.I)


def _shared_sizes(part):
    """Sizes in one side of a comparison that may apply to both sides: "20 mm" does, "5 mm wide" (a named field of
    that side's product) does not (Session 25, F24-02)."""
    return " ".join(m[0] for m in re.finditer(r"\d+(?:\.\d+)?\s*mm\b(?!\s*(?:wide|width|long|length|thick|od|o\.d|outer|"
                                             r"outside|bore|inner|id|pitch|seat))", part, re.I))


def comparison_sides(text, rows):
    """Session 25: [(words, fits), (words, fits)] for the two sides of a comparison request, or []."""
    body = COMPARE_LEAD.sub("", text).strip(" ?.!")
    parts = SPLIT.split(body)
    if len(parts) != 2:
        return []
    sizes = [_shared_sizes(p) for p in parts]
    return [(parts[0].strip(), described(parts[0] + " " + (sizes[1] if not sizes[0] else ""), rows)),
            (parts[1].strip(), described(parts[1] + " " + (sizes[0] if not sizes[1] else ""), rows))]


def described_parts(text, rows):
    """Session 25: the products each side of a two-sided comparison request fits ([fits_a, fits_b]), or []."""
    return [fits for _words, fits in comparison_sides(text, rows)]


def described_pair(text, rows):
    """The two products a comparison request describes in words, or [] (Session 22).

    "the stainless one with the plain steel class 10 one": each side is resolved on its own.
    "the open and rubber sealed 17 mm bearings": two values of one field are named; everything else the message
    says (17 mm) applies to both."""
    body = COMPARE_LEAD.sub("", text).strip(" ?.!")
    parts = SPLIT.split(body)
    if len(parts) == 2:
        # A size said once applies to both sides: "the shielded and the sealed 20 mm bearings".
        sizes = [_shared_sizes(p) for p in parts]
        first = described(parts[0] + " " + (sizes[1] if not sizes[0] else ""), rows)
        second = described(parts[1] + " " + (sizes[0] if not sizes[1] else ""), rows)
        if len(first) == 1 and len(second) == 1 and first[0]["material_id"] != second[0]["material_id"]:
            return [first[0], second[0]]
    pool = {}
    for row in rows:
        for key, value in _row_values(row).items():
            pool.setdefault(key, set()).add(value)
    folded = " " + re.sub(r"[\s_,;:()/-]+", " ", body.casefold()) + " "
    for key, values in pool.items():
        named, words_used = [], []
        for v in values:
            if _as_number(v) is not None or len(v) < 2:
                continue
            phrase = re.sub(r"[\s_-]+", " ", v.casefold()).strip()
            if f" {phrase} " in folded:
                named.append(v)
                words_used.append(phrase)
                continue
            # Session 25 (cycle 4, E25-04): "the ring and flat ones" names Ring gasket and Flat gasket by their
            # distinctive words (singular or plural).
            others = [re.sub(r"[\s_-]+", " ", o.casefold()).split() for o in values if o != v]
            distinctive = [w for w in phrase.split() if w not in GENERIC_WORDS and len(w) >= 2
                           and not any(w in o for o in others)]
            hit = next((w for w in distinctive if f" {w} " in folded or f" {w}s " in folded), None)
            if hit:
                named.append(v)
                words_used.append(hit)
        if len(named) != 2:
            continue
        base = folded
        for word in words_used:
            base = base.replace(f" {word}s ", " ").replace(f" {word} ", " ")
        picked = []
        for v in named:
            fits = [r for r in described(base + " " + v, rows) if _row_values(r).get(key) == v]
            if len(fits) != 1:
                break
            picked.append(fits[0])
        if len(picked) == 2:
            return picked
    return []
