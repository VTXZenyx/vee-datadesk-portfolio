"""Schema-aware understanding of employee messages for configured product families (Session 11).

Built-in seals and gaskets keep their tested extractor (`extract.py`). Every *configured* family
(bolts, nuts, washers, or anything an owner defines) is understood from its definition alone:
field labels, keys, synonyms, types, units and allowed values. Nothing here is specific to
fasteners, so a new family needs configuration, not code.

Rules that keep this safe:

- A number is assigned to a field only when the employee names the field next to it
  ("length 50", "50 long", "OD 20") or uses a recognised size notation ("M10x50"). A bare number is
  never guessed into a field; it is reported as *unplaced* so the assistant can ask.
- Allowed values (choices) are matched by their full text or by a word that belongs to exactly one
  allowed value ("zinc" -> "Zinc plated"). A word shared by several values ("stainless") is
  reported as an ambiguity and the assistant asks which one.
- Units: millimetres are the stored unit. Centimetres, metres and inches are converted only when
  the field, the value and the unit are all explicit and the result is exact to three decimals.
  Comma decimals ("10,5") are withheld because they are ambiguous.
- Relative changes ("5 mm longer", "make the OD 2 mm bigger") are recorded with the delta and the
  field; the assistant computes them only against a known current value (see configured.py).
- Every claim keeps its exact span in the employee's message, so evidence can be re-checked later
  by re-running this function on the stored message (deterministic, no model involved).
"""
import re
from .extract import SUPPLIER_LAST
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

UNITS = {"mm": Decimal(1), "millimetre": Decimal(1), "millimeter": Decimal(1), "cm": Decimal(10),
         "centimetre": Decimal(10), "centimeter": Decimal(10), "m": Decimal(1000), "metre": Decimal(1000),
         "meter": Decimal(1000), "in": Decimal("25.4"), "inch": Decimal("25.4"), '"': Decimal("25.4")}
# "in" is an inch only where it can't be the preposition: "50 in hot dip gal" is 50 in a finish, not
# 1,270 mm (S18-F02); "2 in x 3 in", "2 in long" and "2 in." stay inches.
UNIT = r"(?:\s*(mm|millimet(?:re|er)s?|cm|centimet(?:re|er)s?|metres?|meters?|m(?![\w])|inch(?:es)?|in(?![\w])(?!\s+(?!(?:x|by|long|wide|thick|thk|dia\w*|od|id|bore|length|lg|and|or)\b)[a-z])|\"))?"
NUMBER = r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?)"
# Abbreviations employees use for common attribute words. Each maps a typed word to a word that
# appears in a field's label, key or synonyms.
ABBREVIATIONS = {"od": "outer", "o/d": "outer", "outside": "outer", "id": "inner", "i/d": "inner", "inside": "inner", "thk": "thickness",
                 "thick": "thickness", "len": "length", "lg": "length", "long": "length", "dia": "diameter",
                 "matl": "material", "mat": "material", "fin": "finish", "qty": "quantity"}
# Ordinary words for a recorded dimension; each maps to a word that must occur in the field's own name.
ADJECTIVES = {"long": "length", "length": "length", "wide": "width", "width": "width", "thick": "thickness",
              "thickness": "thickness", "tooth": "teeth", "toothed": "teeth", "teeth": "teeth"}
GROW = {"longer": ("length", 1), "shorter": ("length", -1), "wider": ("width", 1), "narrower": ("width", -1),
        "thicker": ("thickness", 1), "thinner": ("thickness", -1), "bigger": ("", 1), "larger": ("", 1),
        "smaller": ("", -1), "more": ("", 1), "less": ("", -1)}
SEP = r"(?:\s*(?:[:=]|'s\b|\bof\b|\bis\b|\b(?:up|down)\s+to\b|\bto\b|\bat\b|\bshould\s+be\b|\bbe\b|\bas\b|\bneeds\s+to\s+be\b))*\s*"
# "the supplier's EXT-R47 row" names a row; "'s" links a name and a value only for sizes and choices ("the bore's 17").
SEP_TEXT = SEP.replace("'s\\b|", "")
STOP_TOKENS = {"the", "and", "for", "with", "plain", "n/a"}
CODE = re.compile(r"(?<![\w-])(?=[\w./-]*\d)[A-Za-z]{1,}[A-Za-z0-9]*(?:[-_/.][A-Za-z0-9]+)+(?![\w-])")


@dataclass
class Field:
    key: str
    label: str
    type: str
    required: bool
    access: str
    choices: list
    aliases: list
    reuse: bool
    unit: str

    @property
    def name(self):
        return re.sub(r"^for\s+", "", re.sub(r"\s*\(.*?\)", "", self.label).strip().lower())


@dataclass
class Schema:
    key: str
    label: str
    version: int
    fields: list
    rules: list = field(default_factory=list)

    @property
    def plural(self):
        return self.label.lower() + ("es" if self.label.lower().endswith(("sh", "ch", "s", "x")) else "s")

    def field(self, key):
        return next((f for f in self.fields if f.key == key), None)

    @property
    def required(self):
        return [f.key for f in self.fields if f.required]

    def labels(self):
        return {f.key: f.name for f in self.fields}


def _normal(text):
    text = text.lower().replace("-", " ").replace("galvanized", "galvanised")
    return re.sub(r"\s+", " ", text).strip()


def build(spec):
    """A Schema from a validated configured family definition."""
    from ..families import field_unit

    raw = spec["fields"]
    first_words = {}
    for f in raw:
        words = re.sub(r"\s*\(.*?\)", "", f["label"]).lower().split()
        if words:
            first_words.setdefault(words[0], []).append(f["key"])
    fields = []
    for f in raw:
        name = re.sub(r"\s*\(.*?\)", "", f["label"]).strip().lower()
        aliases = {name, f["key"].replace("_mm", "").replace("_", " "), *[s.lower() for s in f.get("synonyms", [])]}
        first = name.split()[0] if name else ""
        if len(first) >= 4 and len(first_words.get(first, [])) == 1 and first not in ("supplier", "other", "surface"):
            aliases.add(first)
        last = name.split()[-1] if len(name.split()) > 1 else ""
        if f["type"] == "choice" and f["access"] == "public" and len(last) >= 4 and last not in GENERIC_LAST_WORDS:
            # Continuation (long fastener conversation): "class 8" names the nut's "Property class" (and "finish" the
            # "Surface finish"). An alias two fields share is dropped below, so this never guesses.
            aliases.add(last)
            if last in ("class", "grade"):
                aliases.update(("class", "grade"))      # "grade 10" for a nut's property class; dropped below when another field has the word
        if f["type"] == "text" and (f["key"] == "supplier_code" or "supplier" in name):
            aliases.update({"supplier code", "supplier ref", "supplier reference", "supplier part", "supplier"})
        for short, word in ABBREVIATIONS.items():
            if word in aliases or any(a.split()[0] == word for a in aliases if a):
                aliases.add(short)
        reuse = f.get("reuse")
        if reuse is None:
            reuse = f["access"] == "public" and f["type"] in ("choice", "decimal", "integer")
        if f["type"] in ("decimal", "integer"):
            # Session 26 (S26-09): the same ordinary words name a size in a search and in a plan. "holes 7" was understood when
            # searching but not when planning, and the reference's value was copied instead.
            own = set(re.findall(r"[a-z]+", f"{name} {f['key']} {' '.join(aliases)}".lower()))
            aliases.update(a for a, w in ADJECTIVES.items() if w in own)
            if f["type"] == "integer" and name:
                plural = name.split()[-1]
                aliases.update(w for w in (plural, plural[:-1] if len(plural) > 3 and plural.endswith("s") else plural) if w != "count")
        fields.append(Field(f["key"], f["label"], f["type"], bool(f.get("required")), f["access"],
                            list(f.get("choices", [])), sorted((a for a in aliases if a), key=len, reverse=True),
                            bool(reuse), field_unit(f)))
    # An alias shared by two fields of the same family names neither (it would be a guess).
    counts = {}
    for f in fields:
        for a in f.aliases:
            counts[a] = counts.get(a, 0) + 1
    for f in fields:
        f.aliases = [a for a in f.aliases if counts[a] == 1]
    return Schema(spec["key"], spec["label"], int(spec.get("version", 1)), fields, list(spec.get("rules", [])))


BUILT_IN_SPECS = {
    # Read-only views of the built-in families, used for relative changes and unit offers. The
    # built-in extractor (extract.py) remains the source of claims for seals and gaskets.
    family: {"key": family, "label": label, "version": 1, "fields": [
        {"key": "nominal_mm", "label": "Nominal diameter (mm)", "type": "decimal", "required": True, "access": "public",
         "synonyms": ["nominal", "bore", "shaft", "shaft size", "rod", "rod diameter", "rod size", "nominal size", "inner", "inner diameter",
                      "inside diameter", "id", "size"]},
        {"key": "outer_mm", "label": "Outer diameter (mm)", "type": "decimal", "required": True, "access": "public",
         "synonyms": ["outer", "od", "housing", "outside diameter", "outside"]},
        {"key": "width_mm", "label": "Width (mm)", "type": "decimal", "required": True, "access": "public",
         "synonyms": ["width", "wide", "thickness", "section"]},
        {"key": "pack", "label": "Pack quantity", "type": "integer", "required": family == "gasket",
         "access": "public", "synonyms": ["pack", "pack qty", "per pack", "pack of", "box of", "bag of", "boxes of", "bags of", "carton of"]},
    ]} for family, label in (("rod", "Rod seal"), ("gasket", "Gasket"))}


def for_family(family, version=None):
    if family in BUILT_IN_SPECS:
        return build(BUILT_IN_SPECS[family])
    from .. import families
    spec = families.spec(family, version=version)
    return build(spec) if spec else None


def configured(workspace):
    from ..models import Workspace
    return [build(s) for s in Workspace.objects.get(pk=workspace).policy.get("families", [])]


def detect_family(text, schemas):
    """(family key, span) for the one configured family named in the text, or (None, None)."""
    found = []
    for s in schemas:
        names = {s.key, s.label.lower()}
        pattern = r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?:e?s)?(?![\w-])"
        match = re.search(pattern, text, re.I)
        if match:
            found.append((s.key, list(match.span())))
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        # Take the first family named. If labels start together, prefer the more specific name.
        return min(found, key=lambda f: (f[1][0], -f[1][1]))
    if not found and re.search(r"(?<![\w-])(?:cap\s+)?screws?(?![\w-])", text, re.I):
        bolt = next((s for s in schemas if s.key == "bolt"), None)
        if bolt:
            match = re.search(r"(?<![\w-])(?:cap\s+)?screws?(?![\w-])", text, re.I)
            return bolt.key, list(match.span())
    return None, None


@dataclass
class Understood:
    claims: dict = field(default_factory=dict)       # field -> {"value", "span", "raw", "converted"?}
    relative: list = field(default_factory=list)     # {"field", "delta", "span", "raw"} (field "" = ask)
    unplaced: list = field(default_factory=list)     # numbers not tied to a field
    ambiguous: list = field(default_factory=list)    # {"word", "field", "options"}
    notes: list = field(default_factory=list)
    used: list = field(default_factory=list)
    restored: list = field(default_factory=list)     # choice fields said to stay as the reference has them

    def overlaps(self, start, end):
        return any(start < e and s < end for s, e in self.used)


def _number(raw):
    """Decimal of a typed number, including simple fractions ("1/2", "1 1/4"). None if unusable."""
    raw = raw.strip()
    try:
        if "/" in raw:
            whole, _, frac = raw.rpartition(" ")
            num, den = frac.split("/")
            value = Decimal(num) / Decimal(den)
            return value + (Decimal(whole) if whole else 0) if Decimal(den) != 0 else None
        return Decimal(raw)
    except (InvalidOperation, ValueError, ZeroDivisionError):
        return None


def _unit_key(unit):
    unit = (unit or "").lower()
    if not unit:
        return ""
    if unit == '"':
        return '"'
    for key in ("millimet", "centimet", "inch", "metre", "meter"):
        if unit.startswith(key):
            return {"millimet": "mm", "centimet": "cm", "inch": "in", "metre": "m", "meter": "m"}[key]
    return unit


def to_text(value):
    text = format(value.normalize(), "f")
    return text


def convert(raw, unit, f):
    """(value text, note, converted) for one typed quantity, or (None, note, None) when withheld."""
    term = f.name
    if re.fullmatch(r"\d+,\d+", raw.strip()):
        return None, f"the {term} “{raw}” uses a comma; type it with a dot (for example 10.5) so it can't be misread", None
    unit = _unit_key(unit)
    number = _number(raw)
    if number is None or number <= 0:
        return None, f"the {term} “{raw}” isn't a usable number", None
    if f.type == "integer":
        if unit or number != number.to_integral_value():
            return None, f"the {term} must be a whole number", None
        return str(int(number)), None, None
    if f.unit != "mm":
        if unit:
            return None, f"the {term} has no unit, so “{raw} {unit}” was not used", None
        return to_text(number), None, None
    if unit in ("", "mm"):
        if "/" in raw:
            return None, f"the {term} “{raw}” looks like a fraction without a unit; give it in millimetres", None
        return to_text(number), None, None
    factor = UNITS[unit]
    value = number * factor
    if value != value.quantize(Decimal("0.001")) or value >= Decimal(1_000_000):
        return None, (f"the {term} {raw} {unit} doesn't convert exactly to millimetres; give it in millimetres"), None
    shown = '"' if unit == '"' else f" {unit}"
    note = f"{term} {raw}{shown} was converted to {to_text(value)} mm (1 {'in' if factor == Decimal('25.4') else unit} = {to_text(factor)} mm)"
    return to_text(value), note, {"raw": raw, "unit": unit, "factor": to_text(factor)}


GENERIC_LAST_WORDS = {"code", "codes", "number", "name", "names", "type", "size", "value", "date", "reference", "count",
                      "mm", "unit", "units", "style", "kind"}


def _alias_pattern(f):
    return r"(?:" + "|".join(re.escape(a).replace(r"\ ", r"(?:'s)?\s+").replace(" ", r"(?:'s)?\s+") for a in f.aliases) + r")"


REPLACED = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?\s*(?:mm|cm)?(?P<gone>\s*,?\s*(?:not|instead\s+of|rather\s+than)\s+(?:the\s+)?"
                      r"\d+(?:\.\d+)?(?:\s*(?:mm|cm)\b)?)(?![\w.]|\s*,?\s*(?:not|instead))", re.I)


def without_replaced(text):
    """Session 26 (S25-64): "45 not 50 long", "9 instead of 9.5 wide": the number after "not" is the one being replaced.
    It is blanked with spaces, so the field name belongs to the new value and every span stays exact."""
    text = REPLACED.sub(lambda m: m[0][:m.start("gone") - m.start()] + " " * (m.end("gone") - m.start("gone"))
                        + m[0][m.end("gone") - m.start():], text)
    # "make the bore 10% bigger": a percentage is never a size ("bore 10"); engine.percentage_change offers the result.
    return re.sub(r"(?<![\w.])\d+(?:\.\d+)?\s*(?:%|per\s*cent\b|percent\b)", lambda m: " " * len(m[0]), text)


def _digits_for_words(text):
    from .vocabulary import number_phrases
    out = text
    for start, end, value in reversed(number_phrases(text)):
        if len(value) <= end - start:
            out = out[:start] + value.ljust(end - start) + out[end:]
    # "knock a mil off": "a" before a millimetre unit is one millimetre.
    out = re.sub(r"\b(an?)(?=\s+(?:mil|mils|mm|millimet\w+)\b)", lambda m: "1".ljust(len(m[1])), out, flags=re.I)
    # "mil" is millimetres here, as everywhere else in DataDesk (interpretation._unit_after).
    return re.sub(r"(?<=[\d\s])mil(s?)\b", lambda m: "mm" + " " * (1 + len(m[1])), out, flags=re.I)


def understand(text, schema, ops=None):
    """Claims for one message under one configured family schema. Deterministic.

    `ops` (Session 22): the message's validated, regrounded model interpretation (interpretation.py), merged
    after DataDesk's own reading."""
    out = Understood()
    text = without_replaced(text)
    # Identifiers (product codes) are never read as values: mask their spans first.
    for match in CODE.finditer(text):
        if not any(c.lower() == match[0].lower() for f in schema.fields for c in f.choices):
            out.used.append(match.span())
    # Session 28: "take half a mil off the width": a change said in words is read like its digits. The words are replaced by the digits
    # padded to the same length, so every position still points into the employee's own text.
    spoken = _digits_for_words(text)
    _relative(spoken, schema, out)
    _phrase_relative(spoken, schema, out)
    _same_as_reference(text, schema, out)
    _word_integers(text, schema, out)
    _labelled(text, schema, out)
    _notation(text, schema, out)
    _choices(text, schema, out)
    for match in re.finditer(r"(?<![\w.,/-])" + NUMBER + UNIT + r"(?![\w.])", text):
        if not out.overlaps(*match.span(1)):
            if (out.claims or out.relative) and re.search(r"(?:\bnot|\binstead\s+of|\brather\s+than|\bno\s+longer)\s+$",
                                        text[:match.start()], re.I):
                # Session 25 (long conversation): "the length should be 50, not 55": the number after "not" is the
                # value being replaced, not a value left unexplained.
                continue
            out.unplaced.append({"value": match[1] + ((" " + match[2]) if match[2] else ""), "span": list(match.span())})
    if ops:
        from .interpretation import overlay
        overlay(out, ops)
    whole = EVERYTHING_ELSE.search(text) if schema.key in BUILT_IN_SPECS else None
    if whole is None and schema.key in BUILT_IN_SPECS:
        # Session 27: the model read "do me one like it but ..." as everything else staying; the word it rests on is the evidence.
        rest = next((op for op in ops or () if op.get("kind") == "rest"), None)
        whole = re.compile(re.escape(rest["raw"])).search(text, rest["span"][0]) if rest else None
    # A number nothing explains may be the very change: nothing else is assumed. Session 28: numbers inside the words that describe the
    # product being copied ("copy the 63 PU93 U-cup") describe the reference, not a change.
    if whole and not [u for u in out.unplaced if not (whole.start() <= u["span"][0] and u["span"][1] <= whole.end())]:
        stated = {*out.claims, *(r["field"] for r in out.relative)}
        for key in ("nominal_mm", "outer_mm", "width_mm") if schema.key == "rod" else ("nominal_mm", "pack"):
            if key not in stated:
                out.relative.append({"field": key, "delta": "0", "span": list(whole.span()), "raw": whole[0],
                                     "anchor": "reference", "rest": True})
    return out


def _add(out, f, value, span, raw, converted=None, claim_span=None):
    out.used.append(tuple(claim_span or span))
    existing = out.claims.get(f.key)
    if existing and existing["value"] != value:
        out.claims[f.key] = {**existing, "conflict": True}
        out.notes.append(f"two different values were given for the {f.name}; tell me which one is right")
        return
    if not existing:
        claim = {"value": value, "span": list(span), "raw": raw}
        if converted:
            claim["converted"] = converted
        out.claims[f.key] = claim


def _relative(text, schema, out):
    numeric = [f for f in schema.fields if f.type in ("decimal", "integer")]
    counted = [f for f in numeric if f.type == "integer" and f.aliases]
    by_word = {}
    for f in numeric:
        for a in f.aliases:
            by_word.setdefault(a.split()[-1], f)
    grow = r"(longer|shorter|wider|narrower|thicker|thinner|bigger|larger|smaller)"
    patterns = [
        # "<field> 5 mm longer" / "make the length 5mm longer" / "5 mm longer"
        re.compile(r"(?:\b(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\s+)?(?:(?:by|about)\s+)?"
                   + NUMBER + UNIT + r"\s*" + grow + r"\b", re.I) if numeric else None,
        # "increase the length by 5 mm" / "reduce OD by 2"
        # Session 19.2: "bump the width up by 0.5 mm", "take the length down by 5", "widen the OD by 2".
        re.compile(r"\b(increase|decrease|reduce|raise|lower|add|subtract|take|drop|cut|bump|push|bring|widen|lengthen|"
                   r"extend|shorten|trim|shrink|grow)\s+(?:the\s+)?(?P<label>"
                   + "|".join(_alias_pattern(f) for f in numeric) + r")(?:\s+(?P<dir>up|down))?\s+by\s+" + NUMBER + UNIT,
                   re.I) if numeric else None,
        # Session 19: "I need the width increased by 1 mm", "OD reduced by 2".
        re.compile(r"\b(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\s+(?:to\s+be\s+)?"
                   r"(increased|decreased|reduced|raised|lowered|bumped\s+up|cut|dropped)\s+by\s+" + NUMBER + UNIT, re.I)
        if numeric else None,
        # Session 21: "make the width 0.5 mm less", "width 2 mm more".
        re.compile(r"\b(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\s+(?:by\s+)?"
                   + NUMBER + UNIT + r"\s*(?P<dir>less|more|smaller|bigger|lower|higher|up(?!\s+to\b)|down(?!\s+to\b)|under|over|extra|larger|off)\b", re.I) if numeric else None,
        # Session 21: "take 1 mm off the width", "add 2 mm to the length".
        re.compile(r"\b(?P<verb>take|knock|shave|trim|add|put)\s+" + NUMBER + UNIT + r"\s+(?P<dir>off|on\s*to|onto|to)\s+"
                   r"(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\b", re.I) if numeric else None,
        # Session 26: "the width up by 0.5", "length down 5 mm", "OD plus 2".
        re.compile(r"\b(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\s+(?:(?:goes|going|taken|moved)\s+)?"
                   r"(?P<dir>up|down|plus|minus)\s+(?:by\s+)?" + NUMBER + UNIT + r"(?![\w.])", re.I) if numeric else None,
        # Session 26: "another 0.5 on the width", "an extra 2 mm on the length".
        re.compile(r"\b(?P<dir>another|extra|further|additional)\s+" + NUMBER + UNIT + r"\s*(?:on|onto|to|in|of)\s+(?:the\s+)?(?P<label>"
                   + "|".join(_alias_pattern(f) for f in numeric) + r")\b", re.I) if numeric else None,
        # Session 26: "wider by 1.5", "longer by 5 mm".
        re.compile(r"\b(?P<grow>longer|shorter|wider|narrower|thicker|thinner)\s+by\s+" + NUMBER + UNIT + r"(?P<label>(?!))?(?P<dir>(?!))?", re.I)
        if numeric else None,
        # Session 25 (cycle 4, E25-03): number first, then the direction and the field: "1 mm more OD",
        # "2 mm extra width", "0.5 mm less on the length".
        re.compile(r"(?<![\w.])" + NUMBER + UNIT + r"\s*(?P<dir>more|less|extra|bigger|smaller|larger|greater)\s+"
                   r"(?:on\s+|to\s+|of\s+|in\s+)?(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\b",
                   re.I) if numeric else None,
        # Session 27.1: "drop the OD 1.5", "1.5 off the OD", "OD less 1.5".
        re.compile(r"\b(?P<dir>drop|reduce|cut|lower|trim|shrink|raise|increase|bump)\s+(?:the\s+|its\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric)
                   + r")\s+" + NUMBER + UNIT + r"(?![\w.])", re.I) if numeric else None,
        re.compile(r"(?<![\w.])" + NUMBER + UNIT + r"\s*(?P<dir>off)\s+(?:the\s+|its\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\b", re.I)
        if numeric else None,
        re.compile(r"\b(?:the\s+)?(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")\s+(?P<dir>less|reduced|increased)\s+(?:by\s+)?" + NUMBER + UNIT
                   + r"(?![\w.])", re.I) if numeric else None,
        # Session 27: "lose 4 teeth", "minus 2 fixing holes", "4 fewer teeth" (a counted field).
        re.compile(r"\b(?P<dir>minus|lose|losing|drop|remove|plus|gain|extra|another)\s+" + NUMBER + UNIT + r"\s+(?:of\s+)?(?:the\s+)?(?P<label>"
                   + "|".join(_alias_pattern(f) for f in counted) + r")\b", re.I) if counted else None,
        re.compile(r"(?<![\w.])" + NUMBER + UNIT + r"\s*(?P<dir>fewer|less|more|extra)\s+(?P<label>"
                   + "|".join(_alias_pattern(f) for f in counted) + r")\b", re.I) if counted else None,
    ]
    for index, pattern in enumerate(patterns):
        if pattern is None:
            continue
        for match in pattern.finditer(text):
            if out.overlaps(*match.span()):
                continue
            label = match.group("label")
            target = None
            if label:
                target = next((f for f in numeric if re.fullmatch(_alias_pattern(f), label, re.I)), None)
            if index == 0:
                raw, unit, word = match[2], match[3], match[4].lower()
                field_word, sign = GROW[word]
                if target is None and field_word:
                    target = next((f for f in numeric if field_word in f.aliases or field_word in f.key), None)
            elif index == 1:
                verb, direction = match[1].lower(), (match.group("dir") or "").lower()
                raw, unit = match[4], match[5]
                sign = -1 if verb in ("decrease", "reduce", "lower", "subtract", "take", "drop", "cut", "shorten",
                                      "trim", "shrink") else 1
                if direction:
                    sign = -1 if direction == "down" else 1 if verb in ("bump", "push", "bring", "take") else sign
            elif index == 2:
                verb = match[2].lower()
                raw, unit = match[3], match[4]
                sign = -1 if verb in ("decreased", "reduced", "lowered", "cut", "dropped") else 1
            else:
                numbers = [g for g in match.groups() if g and re.fullmatch(r"\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?", g)]
                raw = numbers[0]
                after = match.string[match.start():match.end()]
                unit_match = re.search(re.escape(raw) + r"\s*(mm|millimet\w*|cm|centimet\w*|inch(?:es)?|in\b)", after, re.I)
                unit = unit_match[1] if unit_match else None
                direction = (match.group("dir") or "").lower()
                sign = -1 if direction in ("less", "smaller", "lower", "off", "down", "minus", "lose", "losing", "drop", "remove", "fewer", "under", "reduce", "reduced", "cut", "trim", "shrink") else 1
                if match.groupdict().get("grow"):
                    field_word, sign = GROW[match["grow"].lower()]
                    target = next((f for f in numeric if field_word in f.aliases or field_word in f.key), None)
            out.used.append(match.span())
            if target is None:
                out.relative.append({"field": "", "delta": "", "span": list(match.span()), "raw": match[0]})
                continue
            delta, note, converted = convert(raw, unit, target)
            if delta is None:
                out.notes.append(note)
                continue
            if note:
                out.notes.append(note.replace(" was converted", " (change) was converted"))
            out.relative.append({"field": target.key, "delta": ("-" if sign < 0 else "") + delta,
                                 "span": list(match.span()), "raw": match[0]})


def _word_integers(text, schema, out):
    """Session 22: "four fixing holes", "two holes" - a whole number in words before an integer field's name."""
    from .vocabulary import NUMBER_WORDS
    for f in schema.fields:
        if f.type != "integer" or f.key in out.claims or not f.aliases:
            continue
        pattern = (r"\b(" + "|".join(sorted((w for w in NUMBER_WORDS if w != "one"), key=len, reverse=True)) + r")\s+"
                   + _alias_pattern(f) + r"\b")
        for match in re.finditer(pattern, text, re.I):
            if out.overlaps(*match.span()):
                continue
            _add(out, f, str(NUMBER_WORDS[match[1].lower()]), match.span(1), match[1], claim_span=match.span())


REFERENCE_WORDS = r"(?:the\s+)?(?:reference|original|base(?:\s+product)?|old\s+one|one\s+we(?:'re|\s+are)\s+copying)"


# Session 26: the employee says the whole reference is kept ("everything else stays", "identical to X except ...", "X again").
# Seals and gaskets copy only classification and grade by themselves; this is the employee's explicit instruction for the
# sizes, read as "the reference's own value" for every size the message does not change.
EVERYTHING_ELSE = re.compile(
    r"\b(?:everything|all)\s+(?:else|the\s+rest|other\s+\w+)\s+(?:stays?|the\s+same|same|as\s+is|unchanged|is\s+the\s+same|remains?|keeps?|kept|identical)\b|"
    r"\b(?:keep|leave)\s+(?:everything|all\s+the\s+(?:rest|others?)|the\s+rest)\b|\b(?:rest|otherwise)\s+(?:stays?\s+|is\s+)?(?:the\s+)?(?:same|identical|"
    r"unchanged|as\s+is)\b|\b(?:identical\s+to|exact(?:ly)?\s+(?:the\s+same\s+as|like|copy\s+of)|same\s+as)\s+\S+\s+(?:in\s+(?:every|all)\s+(?:way|respect)s?\s+|in\s+everything\s+|completely\s+|throughout\s+)?(?:only|but|except|apart|with|just)\b|"
    # Session 27: "a copy of RS-102763 only with a 140 outside", "copy RS-100006 but in N90", "keep the rest the same".
    r"\b(?:cop(?:y|ies)(?:\s+of)?|clone(?:\s+of)?|duplicate(?:\s+of)?|same\s+as)\s+(?=\S*\d)\S+?[\s,]+(?:only|but|except|apart|just|with\s+only)\b|"
    # Session 27.1: "copy RS-100155 at 9 wide", "clone RS-103587": the word itself asks for the whole product.
    r"\b(?:copy|clone|duplicate|replicate)\s+(?:of\s+)?(?=[\w./-]*\d)(?=[\w./-]*[A-Za-z-]|\d{6})[\w./-]+(?=$|[\s,.;!?])|\b(?:exact|straight|identical)\s+(?:copy|duplicate|clone)\b|"
    # Session 26: "RS-104080 again, just with another 0.5 on the width".
    # Session 27: "do me a copy of it at 8.5 wide", "copy that but in N90".
    r"\b(?:cop(?:y|ies)|clone|duplicate)\s+(?:of\s+)?(?:(?:it|that|this|them)(?:\s+one)?|the\s+(?:(?!new\b)[\w.-]+\s+){0,4}?(?:one|first|second|third|fourth|fifth|last))[\s,]+(?:at|with|but|only|in|just|except|apart)\b|"
    r"^\W*(?:(?:yes|yeah|yep|ok(?:ay)?|and|just)[\s,]+)*(?:keep\s+|use\s+|with\s+)?(?:the\s+|all\s+the\s+)?same\s+(?:sizes?|dimensions|measurements)(?:\s+(?:as\s+(?:it|that|the\s+(?:reference|original))))?"
    r"(?:\s+(?:please|thanks|then))?\W*$|"
    # Session 27.1: "add it then, GK-190003" about the one product on screen.
    r"^\W*(?:(?:ok(?:ay)?|yes|yeah|right|well|just)[\s,]+)*add\s+(?:it|that|this|one)\b|"
    r"\S*\d\S*\s+again\W+(?:only|but|except|apart|with|just)\b|"
    # Session 28: "copy the 63 PU93 U-cup": the word asks for the whole product also when it is described, not named.
    r"^\W*(?:(?:can\s+you|could\s+you|please|just|let'?s|i(?:'d|\s+would)\s+like\s+to|i\s+want\s+to)\s+)*(?:copy|clone|duplicate|replicate)\s+(?:of\s+)?the\s+"
    r"(?!new\b|plan\b|code\b|description\b|values?\b)[\w.\s-]{1,40}?(?:\s+(?:please|for\s+me))?\W*$",
    re.I)


def _same_as_reference(text, schema, out):
    """Continuation (long conversation): "keep the outer diameter from the reference", "same width as the original",
    "use the reference's OD", "leave the length as it is": the reference's own value, read as a zero change anchored
    to the reference. It supersedes a value the employee gave earlier for that field and is recalculated and
    re-validated exactly like any other relative change."""
    numeric = [f for f in schema.fields if f.type in ("decimal", "integer", "choice") and f.aliases]
    if not numeric:
        return
    label = r"(?P<label>" + "|".join(_alias_pattern(f) for f in numeric) + r")"
    same = r"(?:the\s+same|unchanged|alone|(?:as|how|like|where|what)\s+it\s+(?:is|was)|as\s+is|as\s+(?:before|original\w*))"
    patterns = (
        r"\b(?:keep|leave|use|take|copy|same)\s+(?:the\s+)?" + label + r"\s+(?:as|from|of|off|on)\s+" + REFERENCE_WORDS + r"\b",
        r"\b(?:keep|leave|put)\s+(?:the\s+)?" + label + r"\s+(?:back\s+(?:to\s+)?)?" + same + r"\b",
        r"\b(?:use|take|keep|copy)\s+(?:the\s+)?(?:reference|original)(?:'s|s)?\s+" + label + r"\b",
        r"\b(?:go\s+back\s+to|revert\s+to|restore|back\s+to)\s+(?:the\s+)?(?:reference|original|old|first)(?:'s|s)?\s+" + label + r"\b",
        r"\b(?:the\s+)?" + label + r"\s+(?:stays\s+|should\s+(?:be|stay)\s+|is\s+)?(?:the\s+)?same\s+as\s+" + REFERENCE_WORDS + r"\b",
        r"\b(?:the\s+)?" + label + r"\s+(?:stays|should\s+stay|can\s+stay)\s+" + same + r"\b",
        r"\bsame\s+" + label + r"\s+as\s+" + REFERENCE_WORDS + r"\b",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.I):
            if out.overlaps(*match.span()):
                continue
            words = re.sub(r"\s+", " ", match["label"].lower())
            target = next((f for f in numeric if any(re.sub(r"\s+", " ", a.lower()) == words for a in f.aliases)), None)
            if target is None:
                continue
            out.used.append(match.span())
            if target.type == "choice":
                # Session 26: "keep the clearance as it was" withdraws the value given earlier; the reference's stays.
                if target.key not in out.restored:
                    out.restored.append(target.key)
                continue
            out.relative.append({"field": target.key, "delta": "0", "span": list(match.span()), "raw": match[0],
                                 "anchor": "reference"})


def _phrase_relative(text, schema, out):
    """Session 22: "half a millimetre wider", "a mm narrower", "one and a half mm longer" (words, no digits)."""
    from . import vocabulary
    numeric = [f for f in schema.fields if f.type in ("decimal", "integer")]
    for start, end, value in vocabulary.number_phrases(text):
        match = re.match(r"\s*(?:mm|mil|mils|millimet(?:re|er)s?)\s+(longer|shorter|wider|narrower|thicker|thinner|bigger|"
                         r"larger|smaller)\b", text[end:], re.I)
        if not match or out.overlaps(start, end + match.end()):
            continue
        field_word, sign = GROW[match[1].lower()]
        target = next((f for f in numeric if field_word and (field_word in f.aliases or field_word in f.key)), None)
        span = (start, end + match.end())
        out.used.append(span)
        if target is None:
            out.relative.append({"field": "", "delta": "", "span": list(span), "raw": text[span[0]:span[1]]})
            continue
        delta, note, _converted = convert(value, "mm", target)
        if delta is None:
            out.notes.append(note)
            continue
        out.relative.append({"field": target.key, "delta": ("-" if sign < 0 else "") + delta, "span": list(span),
                             "raw": text[span[0]:span[1]]})


def _labelled(text, schema, out):
    _numbers(text, schema, out)
    for f in sorted(schema.fields, key=lambda f: -max((len(a) for a in f.aliases), default=0)):
        if not f.aliases or f.type in ("decimal", "integer"):
            continue
        alias = _alias_pattern(f)
        if f.type == "choice":
            options = "|".join(re.escape(c).replace(r"\ ", r"\s+").replace(" ", r"[\s-]+").replace(r"\-", r"[\s-]")
                               for c in sorted(f.choices, key=len, reverse=True) if c != "N/A")
            pattern = re.compile(r"(?<![\w-])" + alias + r"\b" + SEP + r"(?<![\w-])(" + options + r")(?![\w-])", re.I)
            for match in pattern.finditer(text):
                if out.overlaps(*match.span(1)):
                    continue
                value = next(c for c in f.choices if _normal(c) == _normal(match[1]))
                _add(out, f, value, match.span(1), match[0], claim_span=match.span())
        elif f.type == "text":
            pattern = re.compile(r"(?<![\w-])" + alias + r"\b(?:['’]s)?" + SEP_TEXT
                                 + r"(?!(?:list|lists|file|sheet|document|data|have|has|had|got|gets|carry|carries|stock|"
                                   r"stocks|sell|sells|say|says|said|offer|offers|show|shows|row|rows|part|parts|is|are|was|"
                                   r"were|do|does|did|can|could|will|would|might|for|of|in|on|at|the|a|an|and|or|any|anything|"
                                   r"something|one|ones|info|information|details?|code|codes|ref|reference|number|no|that|this|it|same|"
                                   r"again|please|as|from|not|with|also|too|now|then|next|new|old)\b)"
                                   # Session 25 (long conversation): "does the supplier have anything in M10?" read
                                   # "have" as the supplier code. A labelled text value is never a function word.
                                   r"([A-Za-z0-9][A-Za-z0-9._/-]{0,60}?)(?=$|[\s,;!?)]|\.(?:\s|$))", re.I)
            # Session 26: "put FIC-R1R-C3 as the supplier ref": the value first, then the field's name.
            for match in re.finditer(r"\b(?:put|use|add|set|enter|record)\s+((?=[\w./-]*\d)[A-Za-z0-9][\w./-]{1,60}?)\s+(?:as|for|in)\s+(?:the\s+|its\s+)?" + alias
                                     + r"\b", text, re.I):
                out.used = [u for u in out.used if u != match.span(1)]
                _add(out, f, match[1], match.span(1), match[0], claim_span=match.span())
            last = SUPPLIER_LAST.match(text) if "supplier" in f.key or "supplier" in f.name else None
            if last:                    # Session 27: "FIC-P26 from the supplier"
                out.used = [u for u in out.used if u != last.span(1)]
                _add(out, f, last[1], last.span(1), last[0], claim_span=last.span())
            for match in pattern.finditer(text):
                if out.overlaps(*match.span(1)) and not any(s == match.start(1) for s, _e in out.used):
                    continue
                if re.match(r"suppliers?['’]s\b", match[0], re.I):
                    continue        # "the supplier's EXT-R47 row" names a row
                if re.match(r"suppliers?\s+[a-z]", match[0], re.I) and not re.search(r"\d", match[1]) and not re.match(
                        r"suppliers?\s+(?:code|ref|reference|part|number|no|product|stock)\b", match[0], re.I):
                    continue        # Session 27: "the supplier emailed about X" recorded "emailed" as the supplier's code
                out.used = [u for u in out.used if u != match.span(1)]
                _add(out, f, match[1], match.span(1), match[0], claim_span=match.span())


def _numbers(text, schema, out):
    """Numbers named by a neighbouring field word, before ("length 50") or after ("50 long").

    "8.4 id 16 od 1.6 thick" puts 16 between two labels. A number claimed by two labels is settled
    by the style the rest of the message uses unambiguously (here: number before label); when the
    message gives no such evidence the number is left unplaced and the assistant asks."""
    candidates = []
    for f in schema.fields:
        if not f.aliases or f.type not in ("decimal", "integer"):
            continue
        alias = _alias_pattern(f)
        # A full stop may end the sentence ("length 2 in."); a decimal point may not follow (S18-F02).
        before = re.compile(r"(?<![\w-])(" + alias + r")\b" + SEP + NUMBER + UNIT + r"(?![\w]|\.\d)", re.I)
        after = re.compile(r"(?<![\w.,/-])" + NUMBER + UNIT + r"\s*(" + alias + r")\b", re.I)
        for match in before.finditer(text):
            candidates.append({"field": f, "style": "before", "match": match, "number": match.span(2),
                               "label": match.span(1), "raw_value": match[2], "unit": match[3]})
        for match in after.finditer(text):
            candidates.append({"field": f, "style": "after", "match": match, "number": match.span(1),
                               "label": match.span(3), "raw_value": match[1], "unit": match[2]})
    candidates = [c for c in candidates if not out.overlaps(*c["number"])]
    # Never read a number as millimetres when a unit the pattern did not take follows it (S18-F02).
    candidates = [c for c in candidates if c["unit"] or not re.match(
        r"\s*(?:cm|centimet|metre|meter|m\b|inch|in\b|\"|mm)", text[c["number"][1]:], re.I)]
    by_number = {}
    for c in candidates:
        by_number.setdefault(c["number"], []).append(c)
    by_label = {}
    for c in candidates:
        by_label.setdefault(c["label"], []).append(c)
    sure = [c for c in candidates if len(by_number[c["number"]]) == 1 or len(by_label[c["label"]]) == 1]
    votes = {"before": sum(1 for c in sure if c["style"] == "before"),
             "after": sum(1 for c in sure if c["style"] == "after")}
    style = "before" if votes["before"] > votes["after"] else "after" if votes["after"] > votes["before"] else None
    chosen, used_labels = [], set()
    for number, options in sorted(by_number.items()):
        pick = options[0] if len(options) == 1 else next((c for c in options if c["style"] == style), None)
        if pick is not None and len(by_label[pick["label"]]) > 1 and style and pick["style"] != style:
            pick = None   # this label is better explained by another number in the message's style
        if pick is None or pick["label"] in used_labels:
            if len(options) > 1 or pick is None:
                names = sorted({c["field"].name for c in options})
                out.notes.append(f"I couldn't tell whether {options[0]['raw_value']} is the "
                                 f"{_join_or(names)}; give each value with its name, for example "
                                 f"“{names[0]} {options[0]['raw_value']}”")
                out.used.append(number)
            continue
        used_labels.add(pick["label"])
        chosen.append(pick)
    for c in chosen:
        f, match = c["field"], c["match"]
        value, note, converted = convert(c["raw_value"], c["unit"], f)
        out.used.append(match.span())
        if value is None:
            out.notes.append(note)
            continue
        if note:
            out.notes.append(note)
        _add(out, f, value, c["number"], match[0], converted, claim_span=match.span())


def _join_or(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _notation(text, schema, out):
    """"M10x50" / "M10 x 50": a choice value followed by x and a length."""
    length = next((f for f in schema.fields if f.type == "decimal" and "length" in f.aliases), None)
    for f in schema.fields:
        if f.type != "choice":
            continue
        options = "|".join(re.escape(c) for c in sorted(f.choices, key=len, reverse=True) if re.search(r"[A-Za-z]", c))
        if not options:
            continue
        for match in re.finditer(r"(?<![\w-])(" + options + r")\s*[x×]\s*" + NUMBER + UNIT + r"(?![\w.])", text, re.I):
            if out.overlaps(*match.span(1)) or out.overlaps(*match.span(2)) or length is None:
                continue
            value = next(c for c in f.choices if c.lower() == match[1].lower())
            _add(out, f, value, match.span(1), match[1])
            amount, note, converted = convert(match[2], match[3], length)
            if amount is None:
                out.notes.append(note)
                out.used.append(match.span(2))
                continue
            if note:
                out.notes.append(note)
            _add(out, length, amount, match.span(2), match[0][match.start(2) - match.start():], converted,
                 claim_span=(match.start(2), match.end()))


EXCLUDED = re.compile(r"\b(?:not|no|non|exclud(?:e|es|ing)|without|except(?:\s+for)?|anything\s+but|other\s+than|apart\s+from|instead\s+of|rather\s+than|"
                      r"drop|remove|skip|lose|no\s+longer)[\s-]+(?:the\s+|an?\s+|any\s+|in\s+)?$", re.I)


SAME_EXCEPT = re.compile(r"\b(?:same|like|copy|identical|duplicate|clone|replica\w*|again)\b.*\b(?:except(?:\s+for)?|apart\s+from)[\s-]+(?:the\s+|an?\s+|in\s+)?$", re.I | re.S)


def excluded_at(text, start):
    """True when the words before a value exclude it. "the same as X except PU93" names the change, not an exclusion."""
    before = text[:start]
    return bool(EXCLUDED.search(before)) and not SAME_EXCEPT.search(before)


def _choices(text, schema, out):
    """Allowed values typed without a label: full text, or a word unique to one value. Session 26 (S26-04): a value the
    employee excludes ("exclude plain", "galv instead of zinc") is never a value for the product."""
    excluded = []
    for f in schema.fields:
        for c in f.choices if f.type == "choice" else ():
            if len(c) < 2 or re.fullmatch(r"[\d.]+", c):
                continue
            words = [c, *[w for w in _normal(c).split() if len(w) >= 4]]
            for w in words:
                for match in re.finditer(r"(?<![\w.-])" + re.escape(w).replace(r"\ ", r"[\s-]+") + r"\w*(?![\w-])", text, re.I):
                    if excluded_at(text, match.start()):
                        excluded.append(match.span())
    out.used += [span for span in excluded if span not in out.used]
    lowered = _normal(text)
    for f in schema.fields:
        if f.type != "choice" or f.key in out.claims:
            continue
        hits, pending = [], []
        for c in f.choices:
            # Session 25 (configuration qualification): fraction-style allowed values ("1/2", "3/4") are matched as
            # whole tokens; other purely numeric values still are not (they would collide with sizes).
            if c == "N/A" or (not re.search(r"[A-Za-z.\-]", c) and not re.fullmatch(r"\d+/\d+", c)) or re.fullmatch(r"\d+", c):
                continue
            pattern = r"(?<![\w.-])" + re.escape(c).replace(r"\ ", r"[\s-]+").replace(" ", r"[\s-]+").replace(r"\-", r"[\s-]") + r"(?![\w-]|\.\d)"
            for match in re.finditer(pattern, text, re.I):
                after = text[match.end():match.end() + 4]
                if out.overlaps(*match.span()) or (re.fullmatch(r"[\d.]+", c) and re.match(r"\s*(?:mm|cm|in|\")", after)):
                    continue
                hits.append((c, match.span()))
        if not hits:
            # Words unique to one allowed value ("zinc" -> Zinc plated, "a4" -> Stainless A4, "galv" -> Hot-dip galvanised).
            tokens = {}
            for c in f.choices:
                if c == "N/A":
                    continue
                for word in _normal(c).split():
                    if len(word) >= 2 and word not in STOP_TOKENS and not re.fullmatch(r"[\d.]+", word):
                        tokens.setdefault(word, set()).add(c)
            for match in re.finditer(r"(?<![\w.-])([A-Za-z][A-Za-z0-9]{1,})(?![\w-])", text):
                if out.overlaps(*match.span()):
                    continue
                word = match[1].lower().replace("galvanized", "galvanised")
                owners = tokens.get(word, set())
                if not owners and len(word) >= 4 and word.endswith("s"):
                    # Session 25: plurals ("elbows", "tees") name the same allowed values.
                    owners = tokens.get(word[:-1], set()) or (tokens.get(word[:-2], set()) if word.endswith("es") else set())
                if not owners and len(word) >= 4:
                    owners = set().union(*[v for t, v in tokens.items() if t.startswith(word)] or [set()])
                if len(owners) == 1:
                    hits.append((next(iter(owners)), match.span()))
                elif len(owners) > 1:
                    pending.append({"word": match[1], "field": f.key, "options": sorted(owners),
                                    "span": list(match.span())})
                    out.used.append(match.span())
        values = {c for c, _span in hits}
        # "A4 stainless": the unique word settles the shared one when it is one of its options.
        out.ambiguous += [a for a in pending if not (len(values) == 1 and next(iter(values)) in a["options"])]
        if len(values) == 1:
            value = hits[0][0]
            _add(out, f, value, hits[0][1], text[hits[0][1][0]:hits[0][1][1]])
            for _c, span in hits[1:]:
                out.used.append(span)
        elif len(values) > 1:
            out.ambiguous.append({"word": ", ".join(text[s:e] for _c, (s, e) in hits), "field": f.key,
                                  "options": sorted(values), "span": list(hits[0][1]),
                                  "hits": [[c, list(span)] for c, span in hits]})
            for _c, span in hits:
                out.used.append(span)
    del lowered


def claim_matches(text, schema, key, value, span, ops=None):
    """True when re-running understanding on `text` yields exactly this claim (evidence re-check)."""
    claim = understand(text, schema, ops).claims.get(key)
    return bool(claim) and not claim.get("conflict") and claim["value"] == value and claim["span"] == list(span)


def relative_matches(text, schema, key, delta, span, ops=None):
    return any(r["field"] == key and r["delta"] == delta and r["span"] == list(span)
               for r in understand(text, schema, ops).relative)


def apply_delta(base, delta):
    """Exact decimal arithmetic for a relative change. None if the result is not a positive value."""
    try:
        value = Decimal(base) + Decimal(delta)
    except (InvalidOperation, TypeError):
        return None
    if value <= 0 or value != value.quantize(Decimal("0.001")):
        return None
    return to_text(value)
