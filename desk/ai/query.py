"""One typed catalogue query for every path (Session 26, D-153).

Before Session 26 a catalogue question was read by ordered phrase patterns into two different, narrower shapes (seal
criteria and configured filters), and the model's search tool had the same limits. None of them could say "not", "one of",
"the longest", "how many" or "what pack sizes do they come in". The words were still read, so the condition was applied
the wrong way round: "anything but N70" searched for N70.

This module has one representation and one executor:

    Query(family, conditions, extreme, count, ask)

filled either by DataDesk's own reader (`read`) or by the model's validated filters (`desk/ai/criteria.py`). The reader is
driven by the business's own vocabulary: its families, field names and synonyms, allowed values, the values its approved
records actually use and its approved terms. It contains no product family, material or code of its own.

The safety rule is coverage, not phrase matching: a reading is used only when every meaningful word of the message is
accounted for (a family, field, value, number, negation, superlative, question word or ordinary function word). Any other
word ("new", "supplier", "cost", "suitable", an unknown code) makes the reading incomplete, and the message continues on
the paths that own those tasks. A condition is therefore never dropped silently.

Only approved, active revisions are searched and only public fields can be asked about or used as conditions.
"""
import contextlib
import contextvars
import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation

from django.db.models import Count

from .. import families, finder
from ..catalogue import released_revisions
from . import vocabulary

SHOWN = finder.SHOWN
BUILT_IN = {
    "rod": ("rod seal", "rod seals", ("rod seal", "seal"), ("nominal_mm", "outer_mm", "width_mm", "grade", "classification")),
    "gasket": ("gasket", "gaskets", ("gasket",), ("nominal_mm", "pack", "grade", "classification")),
}
BUILT_IN_FIELDS = {
    "nominal_mm": ("nominal diameter", "decimal", "mm", ["nominal diameter", "nominal size", "nominal", "rod diameter",
                                                         "rod size", "rod", "shaft", "bore", "id", "inner diameter",
                                                         "inside diameter", "inner"]),
    "outer_mm": ("outer diameter", "decimal", "mm", ["outer diameter", "outside diameter", "od", "o.d", "outer", "outside"]),
    "width_mm": ("width", "decimal", "mm", ["width", "wide", "thickness", "thick", "section"]),
    "pack": ("pack quantity", "integer", "", ["pack quantity", "pack size", "pack qty", "per pack", "pack of", "box of", "bag of", "pack", "box"]),
    "grade": ("material grade", "choice", "", ["material grade", "grade", "material", "compound"]),
    "classification": ("classification", "choice", "", ["classification", "type", "kind", "style"]),
}
NUMBER = r"(\d+(?:\.\d+)?)"
UNIT = r"(?: (mm|millimetres?|millimeters?|mils?|cm|centimetres?|centimeters?|inch|inches))?"
FACTOR = {"cm": Decimal(10), "cen": Decimal(10), "inc": Decimal("25.4")}
GREATER = "more|greater|bigger|larger|longer|wider|thicker|higher"
LOWER = "less|fewer|smaller|shorter|narrower|thinner|lower"
COMPARE_FIELD = {"longer": "length", "shorter": "length", "wider": "width", "narrower": "width", "thicker": "thickness",
                 "thinner": "thickness"}
EXTREMES = {
    **{w: ("length", 1) for w in ("longest", "longer")}, **{w: ("length", -1) for w in ("shortest", "shorter")},
    **{w: ("width", 1) for w in ("widest", "wider")}, **{w: ("width", -1) for w in ("narrowest", "narrower")},
    **{w: ("thickness", 1) for w in ("thickest", "thicker")}, **{w: ("thickness", -1) for w in ("thinnest", "thinner")},
    "strongest": ("strength", 1), "stronger": ("strength", 1), "weakest": ("strength", -1), "weaker": ("strength", -1),
    **{w: ("", 1) for w in ("biggest", "bigger", "largest", "larger")},
    **{w: ("", -1) for w in ("smallest", "smaller")},
    **{w: ("?", 1) for w in ("more", "higher", "most", "highest", "greatest", "maximum", "max")},
    **{w: ("?", -1) for w in ("fewer", "less", "lower", "fewest", "least", "lowest", "minimum", "min")},
}
OVERALL_SIZE = ("outer_mm", "seat_mm", "nominal_mm", "bore_mm", "thread")
NEGATION = "¬"
NEGATIONS = re.compile(
    r"\b(?:(?:anything|everything|all|any|something)\s+but|but\s+not|other\s+than|apart\s+from|aside\s+from|except\s+for|save\s+for|besides|barring|"
    r"leave\s+out|leaving\s+out|take\s+out|taking\s+out|cut\s+out|rule\s+out|get\s+rid\s+of|filter\s+out|excluding|exclude|"
    r"bar(?=\s+(?:the|any|for|those|an?)\b)|sans|save(?=\s+(?:the|those)\b)|(?:have|got|with)\s+enough\s+of|except|without|skip|omit|hide|remove|ditch|drop|lose|bin|scrap|minus|not|non|no|nor)\b")
OUT_AFTER = re.compile(r"\b(?:leave|leaving|take|taking|cut|filter|keep)\s+(?P<what>[^,;?]{1,60}?)\s+out\b")
CONTRACTED = ((r"\bcan't\b", "can not"), (r"\bwon't\b", "will not"), (r"n't\b", " not"), (r"'ve\b", " have"), (r"'re\b", " are"),
              (r"'ll\b", " will"), (r"'d\b", " would"), (r"\b(what|which|one|that|it|there|who|how|where|here)'?s\b(?!\s+own)", r"\1 is"),
              (r"'m\b", " am"), (r"(?<=[a-z])'s\b", ""), (r"(?<=s)'(?=\s|$)", ""))
# How employees type ordinary words; read only to understand a question, never stored.
CASUAL = {"hav": "have", "hv": "have", "av": "have", "wot": "what", "wat": "what", "ya": "you", "yous": "you", "giv": "give", "gimme": "give me",
          "lemme": "let me", "fnd": "find", "shw": "show", "dya": "do you", "cld": "could", "wld": "would", "n": "and", "w": "with",
          "wiv": "with", "fer": "for", "sum": "some", "thats": "that is", "theres": "there is", "arent": "are not", "isnt": "is not"}
FUNCTION_WORDS = frozenset("""
a an the of for in on at to with from by and or but is are was were be been am do does did have has had having we i you
they it its our us my your their me them those these this that there here what which who how any some all every each
one ones please pls just only also still now then so if as ok okay right well hey hi hello thanks thank cheers mate can could
would will should may might got get gets getting give show showing find finding list listing search look looking see tell let
lets know check pull up bring need needed want wanted trying exactly exact sized catalogue catalog database system systems records record recorded
stock stocked after happen goes go fit fits fitting approved existing products product items item parts part options option anything everything something stuff things thing
come comes coming takes hold holds say says said about actually really maybe kind sort quick quickly again
both either today time instead currently total altogether whole else other others keep keeping range ranges selection down narrow filter us
mm millimetre millimetres millimeter millimeters mil mils , ; : ? ! ( ) - – . / & + " '
""".split())
WE_VERBS = re.compile(r"\b(we|you|i)\s+(?:(?:currently|already|actually|still)\s+)?(?:make|makes|sell|carry|stock|keep|do|hold|"
                      r"supply|produce|manufacture|offer|run|use|cover)\b|\bon\s+(?:the\s+)?(?:books|file|record|hand|shelf)\b|"
                      r"\b(?:in|on)\s+(?:the|our)\s+(?:catalogue|catalog|system|database|range|books|records)\b")
COUNT = re.compile(r"\bhow\s+many\b|\bnumber\s+of\b|\bcount\s+(?:of|the|up|how)\b|\bhow\s+much\s+choice\b")
MADE_OF = re.compile(r"\bmade\s+(?:out\s+of|of|from|in)\b|\bmade\s*\?")
SHOWN_WORDS = {"one", "ones", "those", "these", "them", "they", "it", "its", "that", "this"}


@dataclass(frozen=True)
class Condition:
    field: str
    op: str                     # "in", "not_in", "range", "near" (around one size), "blank"
    values: tuple = ()          # strings for choices, Decimals for numbers
    low: object = None
    high: object = None
    low_open: bool = False
    high_open: bool = False

    def holds(self, value):
        if self.op == "blank":
            return str(value if value is not None else "").strip() in ("", "?", "N/A")
        if self.op == "near":
            number = decimal(value)
            return number is not None and abs(number - self.values[0]) <= finder.tolerance(self.values[0])
        if self.op == "range":
            number = decimal(value)
            return number is not None and not (
                (self.low is not None and (number < self.low or (self.low_open and number == self.low))) or
                (self.high is not None and (number > self.high or (self.high_open and number == self.high))))
        if self.values and isinstance(self.values[0], Decimal):
            number = decimal(value)
            if number is None:
                return False
            return (number in self.values) == (self.op == "in")
        text = str(value or "").casefold()
        # "not zinc" keeps only products that record another finish, never products with nothing recorded.
        return bool(text) and (text in {v.casefold() for v in self.values}) == (self.op == "in")

    @property
    def numeric_equal(self):
        return self.op == "in" and len(self.values) == 1 and isinstance(self.values[0], Decimal)


# Written forms that are not the value's own initials.
TRADE_SHORT = {"zinc plated": ("zn", "bzp"), "black oxide": ("blk",), "hot-dip galvanised": ("galv",)}


@dataclass
class Query:
    families: tuple = ()
    conditions: tuple = ()
    extreme: tuple = None       # (field key, +1/-1, the employee's word)
    count: bool = False
    ask: tuple = ()             # field keys the employee asked about


@dataclass
class Reading:
    query: Query
    leftover: tuple = ()
    family_named: bool = False
    refers_shown: bool = False
    carries: tuple = ()         # fields said to stay "the same" as in the previous search
    question: bool = False
    varies: bool = False        # "the same in class 10", "does it come in black as well?"
    bare: bool = False          # the leading size was read from a number without a field name
    merged: bool = False        # joined to the active search
    broad: tuple = ()           # ((word, values), ...): one word several allowed values share ("stainless")

    @property
    def complete(self):
        return not self.leftover


def decimal(value):
    try:
        number = Decimal(str(value).strip().lstrip("Mm"))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError, AttributeError):
        return None


def plain(number):
    return format(number.normalize(), "f") if isinstance(number, Decimal) else str(number)


def squash(text):
    return re.sub(r"[\s\-_/()]+", "", str(text).casefold())


def _singular(word):
    if word in ("ods", "ids"):
        return word[:-1]
    if re.fullmatch(r"[a-z]+\d+s", word):          # "the A4s", "any M12s"
        return word[:-1]
    if len(word) > 4 and word.endswith(("shes", "ches", "xes", "sses")):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


# ------------------------------------------------------------------------------------------------ vocabulary
class FamilyWords:
    """Everything the employee can say about one family: its names, fields and values."""

    def __init__(self, key, label, plural, names, fields, workspace=None):
        self.workspace = workspace
        self.key, self.label, self.plural, self.names = key, label, plural, names
        self.fields = fields                    # key -> (label, type, unit, aliases)
        self.aliases, self.values, self.words, self.recorded = {}, {}, {}, {}
        self.display = {}                       # squashed value -> the spelling to show
        for name, (_label, _type, _unit, aliases) in fields.items():
            for alias in aliases:
                self.aliases.setdefault(tuple(alias.lower().split()), name)
        # "leave out the grade 8.8 ones": a field's name between the exclusion and the value does not end the exclusion.
        self.alias_words = {w for alias in self.aliases for w in alias} - {"or", "and"}

    def add_value(self, name, value, *, words=True, extra=()):
        value = str(value or "")
        if value in ("", "?", "N/A"):
            return
        self.recorded.setdefault(name, set()).add(value)
        self.display.setdefault(squash(value), value)
        self.values.setdefault(squash(value), set()).add((name, value))
        generic = {_singular(w) for n in (*self.names, self.label) for w in re.split(r"[\s-]+", n.lower())}
        parts = [p for p in re.split(r"[\s-]+", value.casefold()) if p]
        own = [p for p in parts if _singular(p) not in generic]
        if own and len(own) < len(parts):
            self.values.setdefault(squash(" ".join(own)), set()).add((name, value))
        if len(parts) >= 3:
            initials = "".join(p[0] for p in parts)
            if initials.isalpha():
                self.values.setdefault(initials, set()).add((name, value))
        elif len(parts) == 2 and self.key not in BUILT_IN and all(p.isalpha() and len(p) > 2 for p in parts):
            # Session 27.1: "M20 10.9 zp": the initials a trade counter writes, unless they are an ordinary word.
            short = parts[0][0] + parts[1][0]
            if short not in vocabulary.WORDS and short not in FUNCTION_WORDS:
                self.values.setdefault(short, set()).add((name, value))
        for short in TRADE_SHORT.get(value.casefold(), ()):
            self.values.setdefault(short, set()).add((name, value))
        if words and len(parts) > 1:
            whole = [w for w in value.casefold().split()]
            for p in own:
                # "a2" is a word of "Stainless A2", but only a fragment of the code "A2-70".
                if not p.isalpha() and p not in whole:
                    continue
                if len(p) >= 2 and not re.fullmatch(r"[\d.]+", p) and p not in FUNCTION_WORDS:
                    self.words.setdefault(p, set()).add((name, value))
        for alias in extra:
            self.values.setdefault(squash(alias), set()).add((name, value))

    def settle(self):
        """A word every value of its field shares ("mount" in Foot mount / Flange mount) names none of them."""
        for word, owners in list(self.words.items()):
            names = {n for n, _v in owners}
            for name in names:
                if len(self.recorded[name]) > 1 and {v for n, v in owners if n == name} == self.recorded[name]:
                    self.words[word] = {(n, v) for n, v in owners if n != name}
            if not self.words[word]:
                self.words[word] = set()

    @property
    def leading(self):
        """The size an employee means by a bare number: the first dimension in the family's own field order."""
        return [k for k, (_l, t, _u, _a) in self.fields.items() if t in ("decimal", "integer")]

    def label_of(self, key):
        return self.fields[key][0]


_TURN = contextvars.ContextVar("datadesk_turn_memo", default=None)


@contextlib.contextmanager
def turn_memo():
    """One employee turn reads the same vocabulary many times; nothing a turn does changes approved records, conventions or
    family settings, so it is built once per turn and dropped afterwards (D-176). Outside a turn nothing is kept."""
    token = _TURN.set({})
    try:
        yield
    finally:
        _TURN.reset(token)


def memo(name, workspace, build):
    store = _TURN.get()
    if store is None:
        return build()
    key = (name, workspace)
    if key not in store:
        store[key] = build()
    return store[key]


def lexicon(workspace):
    """The families of one business with their own words, from configuration and approved records."""
    return memo("lexicon", workspace, lambda: _lexicon(workspace))


def _lexicon(workspace):
    from .. import knowledge
    from . import schema
    present = {k for k, _l in families.workspace_families(workspace)}
    base = released_revisions(workspace)
    found = {}
    for key, (label, plural, names, keys) in BUILT_IN.items():
        if key not in present:
            continue
        words = FamilyWords(key, label, plural, names, {k: BUILT_IN_FIELDS[k] for k in keys}, workspace)
        rows = base.filter(item__family=key).order_by()
        for name in ("grade", "classification"):
            # Most used spelling first, so it is the one shown for a term with several spellings.
            for value, _n in rows.values_list(f"facts__{name}").annotate(n=Count("pk")).order_by("-n")[:300]:
                words.add_value(name, value)
        found[key] = words
    for spec in schema.configured(workspace):
        fields = {}
        for f in spec.fields:
            if f.access != "public":
                continue
            aliases = list(f.aliases) or [f.name]
            fields[f.key] = (f.name, f.type, f.unit, aliases)
        counted = {}
        for _l, _t, _u, aliases in fields.values():
            for a in set(aliases):
                counted[a] = counted.get(a, 0) + 1
        fields = {k: (l, t, u, [a for a in dict.fromkeys(al) if counted[a] == 1]) for k, (l, t, u, al) in fields.items()}
        words = FamilyWords(spec.key, spec.label.lower(), spec.plural, (spec.label.lower(), spec.key.replace("_", " ")),
                            fields, workspace)
        for f in spec.fields:
            if f.key not in fields:
                continue
            if f.type == "choice":
                for value in f.choices:
                    words.add_value(f.key, value)
            elif f.type == "text":
                # A descriptive text field with a small set of recorded values ("cap screw") is searchable by them.
                values = [v for v in base.filter(item__family=spec.key).order_by().values_list(
                    f"facts__{f.key}", flat=True).distinct()[:41] if v]
                if len(values) <= 40:
                    for value in values:
                        words.add_value(f.key, value, words=False)
                        for part in value.casefold().split():
                            if len(part) >= 3 and part not in vocabulary.WORDS and part != spec.key:
                                words.words.setdefault(part, set()).add((f.key, value))
        found[spec.key] = words
    for item in knowledge.snapshot(workspace):
        payload = item["payload"]
        if item["kind"] == "term":
            for words in found.values():
                if item["family"] in ("", words.key):
                    for spelling in (payload["preferred"], *payload.get("variants", [])):
                        words.display[squash(spelling)] = payload["preferred"]
        if item["kind"] != "alias" or not payload.get("values"):
            continue
        for words in found.values():
            if item["family"] in ("", words.key) and payload.get("field") in words.fields:
                for value in payload["values"]:
                    if value in words.recorded.get(payload["field"], ()):
                        words.values.setdefault(squash(item["key"]), set()).add((payload["field"], value))
    for words in found.values():
        words.settle()
    return found


# ------------------------------------------------------------------------------------------------ reading
_TENS = "|".join(sorted(vocabulary.TENS))
_UNITS = "one|two|three|four|five|six|seven|eight|nine"
SPOKEN = re.compile(rf"\b(?P<tens>{_TENS})(?:[\s-]+(?P<unit>{_UNITS}))?\b|\b(?P<teen>ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
                    rf"seventeen|eighteen|nineteen)\b|\b(?P<few>two|three|four|five|six|seven|eight|nine)\b(?=\s+(?:mm|millimet\w+|teeth|tooth|"
                    r"(?:\w+\s+)?(?:holes?|fixings?)|per\s+pack|long|wide|thick|bore|od|pitch))")


# "don't we have any 90s?", "isn't there one in N70?" ask whether something exists; the "not" excludes nothing.
NEGATIVE_QUESTION = re.compile(r"\b(?P<we>(?:do|have|did)\s+not\s+we(?:\s+(?:have|got|do|stock|make|carry|sell))?|(?:we|you)\s+(?:do|have|did)\s+not\s+(?:have|got|"
                               r"do|stock|make|carry|sell)(?:\s+got)?)\b|\b(?:is|are)\s+not\s+there\b|\bthere\s+(?:is|are)\s+not\b")
INTERJECTION = re.compile(r"\b(?:hiya|heya|g'?day|howdy|hello\s+there|hi\s+there|cheers|ta|thanks(?:\s+(?:heaps|a\s+lot|mate))?|thank\s+you|unrelated(?:ly)?|"
                          r"separate(?:ly)?|(?:another|different|separate|other)\s+(?:thing|question|one)|(?:first|next|last|another)\s+job|(?:new|different|change\s+of)\s+(?:topic|subject|tack)|next\s+thing|switching\s+(?:over|to)|moving\s+on|next\s+up|hang\s+on|hold\s+on|wait(?:\s+a\s+(?:sec|second|minute|moment))?|one\s+(?:sec|second|moment)|by\s+the\s+way|btw|"
                          r"(?:park|pause|shelve)\s+(?:that|this|it)(?:\s+(?:for\s+)?(?:a\s+(?:sec|second|minute|moment|bit)|now|there|for\s+now))?|put\s+(?:that|this|it)\s+on\s+hold|"
                          r"(?:hold|leave)\s+(?:that|this|it)\s+(?:for\s+(?:a\s+(?:sec|second|minute|moment|bit)|now)|there\s+(?:for\s+)?(?:a\s+(?:sec|second|minute|moment|bit)|now))|"
                          r"quick\s+(?:one|question)|before\s+i\s+forget|while\s+(?:i'm|we're|i\s+am|we\s+are)\s+(?:here|at\s+it)|out\s+of\s+interest|"
                          r"just\s+(?:wondering|curious|checking)|good\s+(?:morning|afternoon|evening)|morning|afternoon|evening|sorry|nah|nope|yep|yup|yeah|yes|um+|uh+|hmm+|oh|ah|"
                          r"great|perfect|nice|cool|brilliant|lovely|awesome|sweet)\b")


def _spoken(m):
    """"twenty to thirty long", "four holes": sizes said in words (a small number only next to what it measures)."""
    numbers = vocabulary.NUMBER_WORDS
    if m["tens"]:
        return str(numbers[m["tens"]] + (numbers[m["unit"]] if m["unit"] else 0))
    return str(numbers[m["teen"] or m["few"]])


def normalise(text):
    s = " " + text.casefold().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"') + " "
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = re.sub(r"(?<![\w-])[a-z0-9']+(?![\w-])", lambda m: CASUAL.get(m[0]) or vocabulary.SHORTHAND.get(m[0], m[0]), s)
    for pattern, new in CONTRACTED:
        s = re.sub(pattern, new, s)
    s = INTERJECTION.sub(" ", s)
    # "a long M16 bolt", "something fairly thick": a vague adjective asks for no field and states no value.
    s = re.sub(r"\b(an?|some|any|something|anything|really|fairly|quite|pretty|nice|decent)\s+(?:long|short|wide|narrow|thick|thin|big|small|large)\b(?!\s+(?:is|are|do|does))",
               r"\1", s)
    s = re.sub(r"\b(?:sort|order|rank|arrange)(?:ed)?\s+(?:(?:them|those|these|it|all|the\s+\w+)\s+)?by\s+(?:the\s+)?(?=[a-z])", " lowest ", s)
    s = re.sub(r"\b(?:by\s+[a-z]+\s*,?\s*)?([a-z]+est)\s+first\b", r"\1", s)        # "by width, widest first"
    s = NEGATIVE_QUESTION.sub(lambda m: " do we have " if m["we"] else " is there ", s)
    s = SPOKEN.sub(_spoken, s)
    s = re.sub(r"(?<![\w.-])(\d+(?:\.\d+)?)\s*(mm|cm|inch|inches|mil|mils)\b", r"\1 \2", s)
    s = re.sub(r'(?<![\w.-])(\d+(?:\.\d+)?)\s*"', r"\1 inch ", s)
    s = re.sub(r"(?<![\w.-])(m?\d+(?:\.\d+)?)\s*[x×]\s*(?=\d)", r"\1 x ", s)
    s = re.sub(r"(?<=x )(\d+(?:\.\d+)?)\s*[x×]\s*(?=\d)", r"\1 x ", s)
    s = re.sub(r"(?<![\w.-])(\d+(?:\.\d+)?)'?s\b", r"\1 ones", s)
    s = re.sub(r"(?<![\w.-])(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)(?![\w.-])", r"\1 to \2", s)
    s = re.sub(r"(?<![\w.-])(\d+(?:\.\d+)?)-(?=[a-z])", r"\1 ", s)
    s = re.sub(r"\bnon-", "non ", s)
    # Session 27: "10 wide instead of 9.5" names the old value only to replace it; "the 3 biggest" counts, it is not a size.
    s = re.sub(rf"(?<=[\w ])\b(?:instead of|rather than|up from|down from) (?:the )?{NUMBER[1:-1]}(?: mm)?(?= |$)", " ", s) if len(
        re.findall(r"(?<![\w.-])\d+(?:\.\d+)?", s)) > 1 else s
    s = re.sub(r"\b(the|top|our|your)?\s*(?<![\w.-])(?:[2-9]|10)\s+(?=(?:biggest|largest|longest|shortest|smallest|widest|narrowest|thickest|thinnest|strongest)\b)",
               r"\1 ", s)
    # Session 27: "20 or under", "60 or longer", "20 tops": a limit said after its number was read as exactly that number.
    s = re.sub(rf"(?<![\w.-])({NUMBER[1:-1]})( mm)? (?:or|and) (?:under|below|{LOWER})\b(?! than)", r" at most \1\2", s)
    s = re.sub(rf"(?<![\w.-])({NUMBER[1:-1]})( mm)? (?:or|and) (?:over|above|{GREATER})\b(?! than)", r" at least \1\2", s)
    s = re.sub(rf"(?<![\w.-])({NUMBER[1:-1]})( mm)? tops\b", r" at most \1\2", s)
    s = WE_VERBS.sub(lambda m: (m[1] or "") + " ", s)
    return re.sub(r"\s+", " ", s)


TOKEN = re.compile(r"\d+(?:\.\d+)?(?![\w.-]*[a-z])|[a-z0-9¬]+(?:[-./&'][a-z0-9]+)*|[^\s\w]")
PRE = [(re.compile(p), op) for p, op in (
    # "nothing under 40" keeps 40 and over; "nothing over 60" keeps up to 60.
    (rf"\b(?:nothing|none|not\s+anything|no\s+ones?)\s+(?:that(?:\s+is)?\s+)?(?:under|below|(?:{LOWER})\s+than)\b", ">="),
    (rf"\b(?:nothing|none|not\s+anything|no\s+ones?)\s+(?:that(?:\s+is)?\s+)?(?:over|above|(?:{GREATER})\s+than)\b", "<="),
    (rf"\b(?:no|not)\s+(?P<word>{GREATER})\s+than\b|\bnot\s+(?:over|above|exceeding)\b|\b(?:at\s+most|up\s+to|maximum\s+of|max\s+of)\b", "<="),
    (rf"\b(?:no|not)\s+(?P<word>{LOWER})\s+than\b|\bnot\s+(?:under|below)\b|\b(?:at\s+least|minimum\s+of|min\s+of|upwards\s+of)\b", ">="),
    (rf"\b(?P<word>{GREATER})\s+than\b|\b(?:over|above|exceeding)\b", ">"),
    (rf"\b(?P<word>{LOWER})\s+than\b|\b(?:under|below)\b", "<"))]


class _Reader:
    def __init__(self, text, words):
        self.words = words
        s = normalise(text)
        self.marks = []
        # Comparators first ("no longer than 20" is a limit, not a negation); each becomes one symbol token.
        for pattern, op in PRE:
            def mark(m, op=op):
                self.marks.append((op, (m.groupdict().get("word") or "")))
                return f" cmp{len(self.marks) - 1}z "
            s = pattern.sub(mark, s)
        s = OUT_AFTER.sub(lambda m: f" {NEGATION} {m['what']} ", s)
        self.made_of = bool(MADE_OF.search(s))
        s = MADE_OF.sub(" ", s)
        self.count = bool(COUNT.search(s))
        s = re.sub(COUNT.pattern, " howmany ", s)
        s = NEGATIONS.sub(f" {NEGATION} ", s)
        self.tokens = TOKEN.findall(s)
        self.tag = [None] * len(self.tokens)        # None, "family", "value", "alias", "number", "word"
        self.elements = []                          # (start, end, [conditions as dicts])
        self.ask, self.extreme, self.carries = [], None, ()
        self.family_named = False
        self.unresolved, self.broad, self.bare = [], [], False

    # -- lexical steps
    def span_alias(self, i):
        """(field, length) of a field name starting at token i, or (None, 0)."""
        for n in (3, 2, 1):
            part = self.tokens[i:i + n]
            if len(part) < n or any(self.tag[j] for j in range(i, i + n)):
                continue
            for candidate in (tuple(part), (*part[:-1], _singular(part[-1]))):
                if candidate in self.words.aliases:
                    return self.words.aliases[candidate], n
        return None, 0

    def mark_family(self):
        for name in sorted(self.words.names, key=len, reverse=True):
            parts = name.split()
            for i in range(len(self.tokens) - len(parts) + 1):
                part = self.tokens[i:i + len(parts)]
                if any(self.tag[j] for j in range(i, i + len(parts))):
                    continue
                if [*part[:-1], _singular(part[-1])] == parts or part == parts:
                    for j in range(i, i + len(parts)):
                        self.tag[j] = "family"
                    self.family_named = True

    def mark_values(self):
        i = 0
        while i < len(self.tokens):
            for n in (4, 3, 2, 1):
                part = self.tokens[i:i + n]
                if len(part) < n or any(self.tag[j] not in (None, "family") for j in range(i, i + n)) or \
                        all(self.tag[j] == "family" for j in range(i, i + n)) or not re.search(r"\w", part[0]) or \
                        not re.search(r"\w", part[-1]):
                    continue
                hits = self.value_hits(part)
                if hits is None and n == 1:
                    hits = self.unrecorded(part[0]) if self.tag[i] is None else None
                if hits is None:
                    continue
                if n == 1 and self.tag[i] is None and self.next_is_unit(i):
                    continue
                if hits:
                    self.elements.append({"start": i, "end": i + n, "kind": "value", "options": hits})
                for j in range(i, i + n):
                    self.tag[j] = "value"
                i += n - 1
                break
            i += 1

    def next_is_unit(self, i):
        return re.fullmatch(r"\d+(?:\.\d+)?", self.tokens[i]) and i + 1 < len(self.tokens) and self.tokens[i + 1] in (
            "mm", "cm", "inch", "inches", "mil", "mils")

    def value_hits(self, part):
        """[(field, value)] the words name, [] for a word that names nothing distinctive, None when they name nothing."""
        text = squash("".join(part))
        if len(part) == 1 and re.fullmatch(r"\d+", part[0]):
            return None                 # a bare whole number is a size unless its field is named
        options = self.words.values.get(text) or self.words.values.get(_singular(text))
        if options:
            return self.one_field(options)
        if len(part) > 1 or part[0] in FUNCTION_WORDS:
            return None
        word = part[0].replace("galvanized", "galvanised")
        for candidate in (word, _singular(word)):
            if candidate in self.words.words and (candidate,) not in self.words.aliases:
                return self.one_field(self.words.words[candidate])
        stem = re.sub(r"(?<=[a-z])([b-df-hj-np-tv-z])\1ed$", r"\1", word)
        if stem != word and stem in self.words.words:       # "hot dipped" for "Hot-dip galvanised"
            return self.one_field(self.words.words[stem])
        if len(word) >= 4 and word.isalpha() and word not in vocabulary.WORDS:
            starts = {w for w in self.words.words if w.startswith(word)}
            if len(starts) == 1 and (word,) not in self.words.aliases:
                return self.one_field(self.words.words[next(iter(starts))])
        return None

    def unrecorded(self, token):
        """"M9 bolts" where every thread is written M5, M6 ...: a value of that field which this business doesn't record. It stays a
        condition (nothing is found, and the recorded values are named) instead of being dropped."""
        if not re.search(r"[a-z]", token) or not re.search(r"\d", token):
            return None
        shape = lambda v: re.sub(r"\d+(?:\.\d+)?", "#", squash(v))
        owners = [k for k, (_l, type_, _u, _a) in self.words.fields.items() if type_ == "choice" and len(self.words.recorded.get(k, ())) >= 3
                  and {shape(v) for v in self.words.recorded[k]} == {shape(token)}]
        return [(owners[0], token.upper())] if len(owners) == 1 else None

    def join_values(self):
        """"M10 x 60", "bigger than M12", "M12 or bigger", "M8 to M12": a value used in a size expression or as a limit."""
        values = sorted((e for e in self.elements if e["kind"] == "value"), key=lambda e: e["start"])
        number = lambda e: decimal(e["options"][0][1]) if len(e["options"]) == 1 and self.sortable(e["options"][0][0]) else None
        limited = lambda e, conditions: e.update(kind="number", shape="pre", conditions=conditions)
        for a, b in zip(values, values[1:]):
            between = self.tokens[a["end"]:b["start"]]
            opened = a["start"] and self.tokens[a["start"] - 1] == "between"
            if (between in (["to"], ["up", "to"], ["through"]) or (between == ["and"] and opened)) and None not in (number(a), number(b)) \
                    and a["options"][0][0] == b["options"][0][0]:
                low, high = sorted((number(a), number(b)))
                for j in range(a["start"] - (1 if opened else 0), b["end"]):
                    self.tag[j] = "value"
                a["end"] = b["end"]
                limited(a, [dict(field=a["options"][0][0], op="range", low=low, high=high)])
                self.elements.remove(b)
        for e in [e for e in self.elements if e["kind"] == "value"]:
            j = e["start"] - 1
            while j >= 0 and self.tokens[j] in ("a", "an", "the"):
                j -= 1
            mark = re.fullmatch(r"cmp(\d+)z", self.tokens[j]) if j >= 0 else None
            after = self.tokens[e["end"]:e["end"] + 2]
            if mark and number(e) is not None:
                limited(e, [dict(field=e["options"][0][0], **self.limit(self.marks[int(mark[1])][0], number(e)))])
            elif len(after) == 2 and after[0] in ("or", "and") and re.fullmatch(rf"{GREATER}|over|above|up|upwards|{LOWER}|under|below|down", after[1]) \
                    and number(e) is not None:
                for k in (e["end"], e["end"] + 1):
                    self.tag[k] = "word"
                up = re.fullmatch(rf"{GREATER}|over|above|up|upwards", after[1])
                limited(e, [dict(field=e["options"][0][0], **self.limit(">=" if up else "<=", number(e)))])
            elif mark:
                self.unresolved.append("a limit on " + " ".join(self.tokens[e["start"]:e["end"]]))
            elif after[:1] == ["x"] and len(after) == 2 and re.fullmatch(r"\d+(?:\.\d+)?", after[1]):
                self.tag[e["end"]] = "word"

    def one_field(self, options):
        names = {n for n, _v in options}
        if len(names) > 1:
            choice = {n for n in names if self.words.fields[n][1] == "choice"}
            names = choice if len(choice) == 1 else names
        if len(names) > 1:
            return None
        return sorted((n, v) for n, v in options if n in names)

    # -- numbers
    def read_numbers(self):
        line, starts = "", []
        for token, tag in zip(self.tokens, self.tag):
            starts.append(len(line))
            line += ("#" if tag in ("value", "family") else token) + " "
        index = {s: i for i, s in enumerate(starts)}
        cmp_ = r"(?:cmp(\d+)z (?:a |an |the )?)"
        shapes = (
            ("range", re.compile(rf"\b(?:between |from )?{NUMBER}{UNIT} (?:to|up to|cmp\d+z|through|until) {NUMBER}{UNIT}(?= )")),
            ("between", re.compile(rf"\bbetween {NUMBER}{UNIT} and {NUMBER}{UNIT}(?= )")),
            ("pre", re.compile(rf"{cmp_}{NUMBER}{UNIT}(?= )")),
            # Session 28: "30 or shorter" is a limit; "5 shorter" (no "or") is a change to a product and is never read as "up to 5".
            ("post", re.compile(rf"(?<![\w.]){NUMBER}{UNIT} (?:(?:or|and) ({GREATER}|{LOWER}|over|above|up|upwards|plus|\+|under|below|down|max|"
                                rf"maximum|min|minimum)|(over|above|up|upwards|plus|\+|under|below|down|max|maximum|min|minimum))(?= )")),
            ("sizes", re.compile(rf"(?<![\w.]){NUMBER} (?:x|by) {NUMBER}(?: (?:x|by) {NUMBER})?{UNIT}(?= )")),
            ("list", re.compile(rf"(?<![\w.]){NUMBER}{UNIT}(?:(?: ,)? (?:or|and|/|&|,) {NUMBER}{UNIT})+(?= )")),
            ("one", re.compile(rf"(?<![\w.]){NUMBER}{UNIT}(?= )")))
        taken = [False] * len(self.tokens)
        found = []
        for shape, pattern in shapes:
            for m in pattern.finditer(line):
                first = index.get(m.start())
                if first is None:
                    continue
                count = len(m[0].split())
                if any(taken[first:first + count]):
                    continue
                if shape == "list" and not re.search(r" (?:or|and|/|&) ", m[0]) and self.alias_before(first):
                    continue        # "inner diameter 10.5, 30 mm outer": two sizes with their own names, not two values of one
                if shape == "range" and re.search(r"cmp(\d+)z", m[0]) and self.marks[int(re.search(r"cmp(\d+)z", m[0])[1])][0] != "<=":
                    continue
                if shape == "post" and (m[3] or m[4]) in ("up", "down") and " or " not in m[0] and " and " not in m[0]:
                    continue
                for j in range(first, first + count):
                    taken[j] = True
                found.append({"start": first, "end": first + count, "kind": "number", "shape": shape, "match": m})
        found.sort(key=lambda e: e["start"])
        self.label_numbers(found)

    def alias_before(self, start):
        """True when a field's name ends right before this number, directly or past a connecting word ("bag of", "length of")."""
        j = start - 1
        while j >= 0:
            if any(j - n + 1 >= 0 and self.span_alias(j - n + 1)[1] == n for n in (3, 2, 1)):
                return True
            if self.tokens[j] not in ("of", "a", "an", "the", "is", "with", ":", "at"):
                return False
            j -= 1
        return False

    def label_numbers(self, found):
        skip = {"of", "a", "an", "the", "is", "in", "on", "for", "with", "=", ":", "to", "at", "ones", "and"}
        for e in found:
            e["after"], e["before"] = None, None
            j = e["end"]
            while j < len(self.tokens) and j < e["end"] + 2 and self.tokens[j] in ("in", "on", "the", "a", "of", "ones", "mm"):
                j += 1
            name, n = self.span_alias(j) if j < len(self.tokens) else (None, 0)
            if name:
                e["after"] = (name, j, n)
            j, steps = e["start"] - 1, 0
            while j >= 0 and steps < 4 and e["before"] is None:
                # The longest field name ending here first ("bag of 25"), then past a connecting word ("length of 25").
                for n in (3, 2, 1):
                    name, size = self.span_alias(j - n + 1) if j - n + 1 >= 0 else (None, 0)
                    if name and size == n:
                        e["before"] = (name, j - n + 1, n)
                        break
                if self.tokens[j] not in skip - {"and", "for"}:
                    break
                j, steps = j - 1, steps + 1
        style = None
        sure = [("after" if e["after"] else "before") for e in found if bool(e["after"]) != bool(e["before"])]
        if sure:
            style = "before" if sure.count("before") > sure.count("after") else "after"
        used = set()
        for e in found:
            pick = None
            for side in ((style or "after"), "before" if (style or "after") == "after" else "after"):
                if e[side] and e[side][1] not in used:
                    pick = e[side]
                    break
            if pick and self.words.fields[pick[0]][1] == "choice" and not re.fullmatch(r"pre|post|range|between|sizes", e["shape"]) and not any(
                    plain(Decimal(n)) in self.words.recorded.get(pick[0], ()) for n in re.findall(NUMBER, e["match"][0])):
                pick = None             # "the grade in 20 mm seals": 20 is not a grade, so the number keeps its own meaning
            if pick:
                used.add(pick[1])
                for j in range(pick[1], pick[1] + pick[2]):
                    self.tag[j] = "alias"
            e["field"] = pick[0] if pick else None
            if pick is None and e["shape"] == "one" and not e["match"][2]:
                # "which housing takes 4 bolts?": a counted thing DataDesk has no name for. Only when one whole-number field, and no
                # size at all, records that number; the answer names the field it was read as.
                j = e["end"]
                noun = self.tokens[j] if j < len(self.tokens) else ""
                owners = self.recorded_in([Decimal(e["match"][1])]) if noun.isalpha() and self.tag[j] is None and noun not in FUNCTION_WORDS \
                    and noun not in EXTREMES and self.words.key not in BUILT_IN else []
                if len(owners) == 1 and self.words.fields[owners[0]][1] == "integer":
                    e["field"], self.tag[j] = owners[0], "word"
        # "over 40 and up to 100 long": a limit without its own name belongs to the neighbouring named limit.
        for a, b in zip(found, found[1:]):
            limits = ("pre", "post")
            if a["shape"] in limits and b["shape"] in limits and b["start"] - a["end"] <= 2 and all(
                    t in ("and", "but", ",") for t in self.tokens[a["end"]:b["start"]]):
                a["field"] = a["field"] or b["field"]
                b["field"] = b["field"] or a["field"]
        for e in found:
            e["conditions"] = self.number_conditions(e)
            if e["conditions"] is None:
                self.unresolved.append(" ".join(self.tokens[e["start"]:e["end"]]))
                continue
            for j in range(e["start"], e["end"]):
                self.tag[j] = "number"
            self.elements.append(e)

    def amount(self, raw, unit):
        value = Decimal(raw)
        return value * FACTOR.get((unit or "")[:3] if unit not in ("cm",) else "cm", Decimal(1))

    def field_hint(self, word):
        """The numeric field an ordinary word ("length") names in this family."""
        numeric = {k: (label, aliases) for k, (label, type_, _u, aliases) in self.words.fields.items() if type_ in ("decimal", "integer") or (
            word == "strength" and self.sortable(k))}
        for wanted in ((word, "width") if word == "thickness" else (word, "thickness") if word == "width" else (word,)):
            # The owner's own name for the field first ("length" for the overall length), then a word of its label.
            for named in (lambda label, aliases: wanted in aliases, lambda label, aliases: wanted in label.split() and "overall" in label,
                          lambda label, aliases: wanted in label.split()):
                key = next((k for k, (label, aliases) in numeric.items() if named(label, aliases)), None)
                if key is not None:
                    return key
        if word == "strength":          # a nut's "property class"
            return next((k for k, (label, _a) in numeric.items() if label.split()[-1] in ("class", "grade") and "material" not in label), None)
        return None

    def number_conditions(self, e):
        m, shape, name = e["match"], e["shape"], e["field"]
        groups = m.groups()
        if shape == "sizes":
            sizes = [Decimal(g) for g in groups[:3] if g]
            keys = [k for k in self.words.leading if self.words.fields[k][1] == "decimal" and "pitch" not in k]
            if len(sizes) < 2 or len(keys) < len(sizes) or (len(keys) > len(sizes) and len(sizes) < 2):
                return None
            return [dict(field=k, op="in", values=(v,)) for k, v in zip(keys, sizes)]
        if shape in ("range", "between"):
            a, b = self.amount(groups[0], groups[1] or groups[3]), self.amount(groups[2], groups[3] or groups[1])
            values, limits = [a, b], dict(op="range", low=min(a, b), high=max(a, b))
        elif shape == "pre":
            op, word = self.marks[int(groups[0])]
            value = self.amount(groups[1], groups[2])
            values, limits = [value], self.limit(op, value)
            name = name or (self.field_hint(COMPARE_FIELD[word]) if word in COMPARE_FIELD else None)
        elif shape == "post":
            value, word = self.amount(groups[0], groups[1]), groups[2] or groups[3]
            up = re.fullmatch(rf"{GREATER}|over|above|up|upwards|plus|\+|min|minimum", word)
            values, limits = [value], self.limit(">=" if up else "<=", value)
            name = name or (self.field_hint(COMPARE_FIELD[word]) if word in COMPARE_FIELD else None)
        else:
            raw = re.findall(rf"{NUMBER}{UNIT}(?= |$)", m[0])
            unit = next((u for _n, u in raw if u), "")
            values = [self.amount(n, u or unit) for n, u in raw]
            limits = dict(op="in", values=tuple(dict.fromkeys(values)))
            if len(values) > 1 and name is None and " and " in m[0]:
                return None             # "27 mm and 4 mm": two sizes of one product or two products? Never guessed.
        if name is None:
            name = self.bare_size(values, limits["op"])
            self.bare = self.bare or (name is not None and name == next((k for k in self.words.leading if "pitch" not in k), None))
        if name is None:
            return None
        type_ = self.words.fields[name][1]
        if type_ == "choice":
            # "class 8", "grade 10.9": the named field's own allowed value.
            wanted = [plain(v) for v in values]
            options = [v for v in self.words.recorded.get(name, ()) if v in wanted]
            return [dict(field=name, op="in", values=tuple(sorted(options)))] if limits["op"] == "in" and len(options) == len(
                wanted) else None
        return [dict(field=name, **limits)] if type_ in ("decimal", "integer") else None

    @staticmethod
    def limit(op, value):
        return dict(op="range", **({"low": value, "low_open": op == ">"} if op[0] == ">" else {"high": value, "high_open": op == "<"}))

    def bare_size(self, values, op):
        """A number without a field name: the family's leading size, or the only dimension that records it."""
        sizes = [k for k in self.words.leading if "pitch" not in k]
        if not sizes:
            return None
        lead = sizes[0]
        if len(sizes) == 1 or self.words.key in BUILT_IN or lead.startswith(("bore", "seat")):
            return lead
        owners = self.recorded_in(values)
        return owners[0] if len(owners) == 1 else None

    def recorded_in(self, values):
        return [k for k in self.words.leading if "pitch" not in k and any(decimal(v) in values for v in self.sample(k))]

    def sample(self, key):
        cache = self.words.recorded
        if key not in cache:
            cache[key] = set(rows_of(self.words.workspace, self.words.key).order_by().values_list(f"facts__{key}", flat=True).distinct()[:400])
        return cache[key]

    # -- negation, superlatives, questions
    def negated(self, e, marked):
        j = e["start"] - 1
        while j >= 0:
            token = self.tokens[j]
            if token == NEGATION:
                self.tag[j] = "word"
                return True
            if token == "than" and e["kind"] == "value":
                return True         # "tougher than N70": N70 is what the employee wants to get away from, never what to find
            if self.tag[j] in ("alias", "family") or token in self.words.alias_words or token in ("the", "a", "an", "any", "in", "with", "of", "for", "are", "is", "be",
                                                               "ones", "one", "that", "to", "have", "has"):
                j -= 1
                continue
            if token in ("or", "and", "nor", ",", "/"):
                # "skip the wipers and the buffers", "not zinc or black": the exclusion covers further values of the same field
                # (after "or", of any choice). "not PU93, 96 outer" excludes only PU93.
                previous = None
                for p in marked:
                    if p["end"] <= j and all(self.tokens[x] in ("or", "and", "nor", ",", "ones", "/", "the") for x in range(p["end"], j)):
                        previous = p
                if previous is None or not previous.get("negated"):
                    return False
                fields = lambda el: {el["options"][0][0]} if el["kind"] == "value" else {c["field"] for c in el["conditions"]}
                joined = {self.tokens[x] for x in range(previous["end"], e["start"])}
                return fields(previous) == fields(e) or (bool(joined & {"or", "nor"}) and e["kind"] == "value")
            return False
        return False

    def read_extreme(self):
        for i, token in enumerate(self.tokens):
            if self.tag[i] or token not in EXTREMES:
                continue
            hint, sign = EXTREMES[token]
            j = i + 1
            while j < len(self.tokens) and self.tokens[j] in ("of", "number", "in", "the", "terms"):
                j += 1
            name, n = self.span_alias(j) if j < len(self.tokens) else (None, 0)
            if name and self.sortable(name):
                for x in range(j, j + n):
                    self.tag[x] = "alias"
            elif hint == "?":
                continue
            else:
                name = self.field_hint(hint) if hint else next((k for k in OVERALL_SIZE if k in self.words.fields), None) \
                    or next(iter(self.words.leading), None)
            if name is None:
                continue
            if self.extreme:
                self.unresolved.append(token)
                continue
            self.tag[i] = "word"
            self.extreme = (name, sign, token)

    def sortable(self, name):
        return self.words.fields[name][1] in ("decimal", "integer") or name == "thread" or sum(
            1 for v in self.words.recorded.get(name, ()) if decimal(v) is not None) >= 2

    def read_asks(self):
        same = None
        # "are they all the same OD?", "do they have the same finish?" ask; "now the nuts in the same size" carries over.
        compares = bool(re.search(r"\b(?:all|they|those|these|both)\b.*\bsame\b", " ".join(self.tokens))) and self.tokens[:1] != ["now"]
        for i, token in enumerate(self.tokens):
            if self.tag[i]:
                continue
            if token == "different" and i + 1 < len(self.tokens) and self.span_alias(i + 1)[0]:
                self.tag[i] = "word"
                continue
            if token == "same" and compares and any(self.span_alias(j)[0] for j in range(i + 1, min(i + 3, len(self.tokens)))):
                self.tag[i] = "word"
                continue
            if token == "same":
                same, self.tag[i] = i, "word"
                continue
            name, n = self.span_alias(i)
            if not name or (token in FUNCTION_WORDS and n == 1 and token not in ("kind", "type")):
                continue
            if token == "kind" and i + 1 < len(self.tokens) and self.tokens[i + 1] == "of":
                continue
            for x in range(i, i + n):
                self.tag[x] = "alias"
            if any(e["end"] in (i, i - 1) or i + n in (e["start"], e["start"] - 1) for e in self.elements if (
                    e["options"][0][0] == name if e["kind"] == "value" else any(c["field"] == name for c in e["conditions"]))):
                continue            # "the strength grade 4.6 ones": the name belongs to the value beside it, nothing is asked
            if same is not None:
                self.carries = (*self.carries, name)
            elif name not in self.ask:
                self.ask.append(name)
        if same is not None and not self.carries:
            self.tag[same] = None
        if self.made_of:
            material = next((k for k in ("grade", "material") if k in self.words.fields), None)
            if material:
                self.ask.append(material)
            else:
                self.unresolved.append("made of")
        for i, token in enumerate(self.tokens):
            if self.tag[i] is None and token in ("size", "sizes", "dimensions", "dimension", "measurements"):
                self.tag[i] = "word"
                for key in self.words.leading:
                    if key not in self.ask and "pitch" not in key and (token not in ("size", "sizes") or not self.ask):
                        self.ask.append(key)


def read(text, words, codes=()):
    """DataDesk's own reading of one message for one family."""
    for code in codes:
        text = re.sub(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", " ", text, flags=re.I)
    r = _Reader(text, words)
    r.mark_family()
    r.mark_values()
    r.join_values()
    r.read_numbers()
    if r.family_named and "family" not in r.tag and set(r.tokens) & {"one", "ones", "those", "these", "them"}:
        r.family_named = False          # "only the spiral wound gasket ones": part of the value's own name, about the list shown
    r.read_extreme()
    marked = []
    for e in sorted(r.elements, key=lambda e: e["start"]):
        e["negated"] = r.negated(e, marked)
        marked.append(e)
    r.read_asks()
    conditions = _combine(r, marked)
    leftover = [t for t, tag in zip(r.tokens, r.tag) if tag is None and t not in FUNCTION_WORDS and t != "howmany"
                and not re.fullmatch(r"cmp\d+z", t)]
    varies = [t for t in leftover if t in ("available", "version", "variant", "too", "well", "equivalent", "same", "another", "except")]
    question = "?" in text or bool(re.match(r"\W*(?:and\s+|so\s+|ok\s+)?(?:what|which|how|do|does|did|have|has|is|are|any|got|who|where|can|could)\b",
                                                   normalise(text).strip()))
    return Reading(Query((words.key,), tuple(conditions), r.extreme, r.count, tuple(r.ask)), tuple(
        [t for t in leftover if t not in varies] + r.unresolved), r.family_named,
        bool(set(re.findall(r"[a-z]+", normalise(text))) & SHOWN_WORDS), r.carries, question,
        bool(varies), broad=tuple(r.broad), bare=r.bare)


def _combine(r, marked):
    """Conditions on the same field: alternatives are joined ("zinc or black"), limits intersect, exclusions add up."""
    positive, negative, limits = {}, {}, {}
    for e in marked:
        if e["kind"] == "value":
            name = e["options"][0][0]
            target = negative if e["negated"] else positive
            if not e["negated"] and name in positive:
                both = set(positive[name]) & {v for _n, v in e["options"]}
                if both:                # "stainless A4": the second word narrows the first
                    positive[name] = sorted(both)
                    continue
            target.setdefault(name, []).extend(v for _n, v in e["options"] if v not in target.get(name, []))
            continue
        for c in e["conditions"]:
            name = c["field"]
            if c["op"] == "range":
                if e["negated"]:
                    r.unresolved.append("not a range")
                    continue
                merged = limits.setdefault(name, {})
                for side in ("low", "high"):
                    if c.get(side) is not None:
                        if merged.get(side) is not None:
                            r.unresolved.append("two limits")
                        merged[side], merged[side + "_open"] = c[side], c.get(side + "_open", False)
            else:
                target = negative if e["negated"] else positive
                if not e["negated"] and name in positive and e["shape"] != "list" and isinstance(c["values"][0], Decimal):
                    r.unresolved.append("two values")
                target.setdefault(name, []).extend(v for v in c["values"] if v not in target.get(name, []))
    for e in marked:
        if e["kind"] == "value" and not e["negated"]:
            name, values = e["options"][0][0], tuple(v for _n, v in e["options"])
            if len({squash(v) for v in values}) > 1 and set(positive[name]) == set(values):
                r.broad.append((" ".join(r.tokens[e["start"]:e["end"]]), values))
    out = [Condition(k, "in", tuple(v)) for k, v in positive.items()]
    out += [Condition(k, "not_in", tuple(v)) for k, v in negative.items()]
    for k, v in limits.items():
        if v.get("low") is not None and v.get("high") is not None and v["low"] > v["high"]:
            r.unresolved.append("limits that exclude everything")
        out.append(Condition(k, "range", low=v.get("low"), high=v.get("high"), low_open=v.get("low_open", False),
                             high_open=v.get("high_open", False)))
    return out


# ------------------------------------------------------------------------------------------------ spelling
def _distance(a, b, limit):
    """Edit distance with transpositions, or limit + 1 when larger."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous2, previous = None, list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            cost = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y))
            if previous2 is not None and i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, previous2[j - 2] + 1)
            current.append(cost)
        if min(current) > limit:
            return limit + 1
        previous2, previous = previous, current
    return previous[-1]


# Ordinary English words one letter away from common trade words; never "corrected" into them.
ORDINARY = frozenset("clash clashes crash glass grass glade trade spade shade thread-bare heal steal steel-capped sealed-in finished unfinished bold bolder "
                     "nuts-and-bolts plaid plane plainly please since sink link think thing plated-up paced space rate late".split())


def repair(text, lexicons, unknown):
    """(text, {typed: meant}) with unknown words corrected to the one close word of this business's own vocabulary.

    Never applied to a word that is ordinary English, to codes or to anything with a digit, and never when two different
    words are equally close, so a correction is always a word the business itself uses."""
    known = {}
    for words in lexicons:
        for name in words.names:
            for part in name.split():
                known.setdefault(part, None)
        for word in (*words.words, *(a for alias in words.aliases for a in alias)):
            if len(word) >= 4 and word.isalpha():
                known.setdefault(word, None)
        for options in words.recorded.values():
            for value in options:
                for part in re.split(r"[\s-]+", str(value or "").casefold()):
                    if len(part) >= 4 and part.isalpha():
                        known.setdefault(part, None)
    repaired = {}
    for typed in dict.fromkeys(unknown):
        if typed in ORDINARY:
            continue
        if len(typed) < 4 or not typed.isalpha() or typed in vocabulary.WORDS or typed in known:
            continue
        limit = 1 if len(typed) < 7 else 2
        scored = sorted({(min(_distance(typed, w, limit), _distance(_singular(typed), w, limit)), w) for w in known
                         if w[0] == typed[0] or sorted(w) == sorted(typed)})
        scored = [(d, w) for d, w in scored if d <= limit]
        ordinary = vocabulary.repair(typed)
        if ordinary in FUNCTION_WORDS and (not scored or scored[0][0] > 1) and sorted(ordinary) == sorted(typed):
            # Only swapped letters: "hole" is not a misspelt "whole", and dropping it would answer another question.
            repaired[typed] = ordinary          # "shwo me", "anythng": an ordinary word, misspelt
            continue
        if not scored or (len(scored) > 1 and scored[1][0] == scored[0][0] and _singular(scored[1][1]) != _singular(scored[0][1])):
            continue
        repaired[typed] = scored[0][1]
    for typed, meant in repaired.items():
        text = re.sub(r"(?<![\w-])" + re.escape(typed) + r"(?![\w-])", meant, text, flags=re.I)
    return text, repaired


# ------------------------------------------------------------------------------------------------ execution
def rows_of(workspace, family):
    return released_revisions(workspace).filter(item__family=family)


def simplified(conditions):
    """"stainless, not A2" is A4: an exclusion within stated alternatives leaves the remaining ones (unless none remain)."""
    out = []
    for c in conditions:
        if c.op == "in" and c.values and isinstance(c.values[0], str):
            gone = {squash(v) for x in conditions if x.field == c.field and x.op == "not_in" for v in x.values}
            left = tuple(v for v in c.values if squash(v) not in gone)
            c = replace(c, values=left) if left else c
        out.append(c)
    covered = {c.field: {squash(v) for v in c.values} for c in out if c.op == "in" and c.values and isinstance(c.values[0], str)}
    return tuple(c for c in out if not (c.op == "not_in" and c.field in covered and not covered[c.field] & {squash(v) for v in c.values}))


def select(workspace, query, only=None):
    """Approved revisions that satisfy every condition (exact decimal comparison), in a stable order."""
    found = []
    for family in query.families:
        rows = rows_of(workspace, family)
        if only is not None:
            rows = rows.filter(item_id__in=only)
        for c in query.conditions:
            if c.op == "in" and c.values and not isinstance(c.values[0], Decimal):
                rows = rows.filter(**{f"facts__{c.field}__in": list(c.values)})
        found += [rev for rev in rows if all(c.holds(rev.facts.get(c.field)) for c in query.conditions)]
    lead = {family: next(iter(leading_sizes(family)), None) for family in query.families}
    around = next((c for c in query.conditions if c.op == "near"), None)
    found.sort(key=lambda rev: (abs(decimal(rev.facts.get(around.field)) - around.values[0]) if around else 0, lead_value(rev, lead), rev.item.material_id))
    return found


def leading_sizes(family):
    if family in BUILT_IN:
        return ["nominal_mm"]
    spec = families.spec(family) or {"fields": []}
    # Public fields only: ordering by a restricted number (a cost) would disclose it through the order alone.
    return [f["key"] for f in spec["fields"] if f["type"] in ("decimal", "integer") and f["access"] == "public"
            and "pitch" not in f["key"]]


def lead_value(rev, lead):
    key = lead.get(rev.item.family)
    number = decimal(rev.facts.get(key)) if key else None
    return number if number is not None else Decimal(10) ** 9


def card(rev, conditions=()):
    """The same result card the existing searches produce."""
    facts, family = rev.facts, rev.item.family
    reasons = []
    if family in BUILT_IN:
        from .. import services
        dims = {k: facts.get(k, "") for k in ("nominal_mm", "outer_mm", "width_mm", "pack")
                if facts.get(k, "") not in services.EMPTY and k in services._fields("operator", family)}
        for c in conditions:
            if c.op == "in" and facts.get(c.field):
                unit = " mm" if c.field.endswith("_mm") else ""
                reasons.append(f"{BUILT_IN_FIELDS[c.field][0].capitalize()} {facts[c.field]}{unit}")
        return {"id": str(rev.item_id), "material_id": rev.item.material_id, "family": family, "number": rev.number,
                "classification": facts.get("classification", ""), "grade": facts.get("grade", ""), "dimensions": dims,
                "reasons": reasons, "cautions": [], "distance": 0.0}
    spec = families.spec(family)
    public = [f for f in spec["fields"] if f["access"] == "public" and f["key"] != "alt_names"]
    labels = {f["key"]: re.sub(r"\s*\(.*?\)", "", f["label"]) for f in public}
    return {"id": str(rev.item_id), "material_id": rev.item.material_id, "family": family, "number": rev.number,
            "classification": spec["label"], "grade": "", "dimensions": {},
            "summary": " · ".join(facts.get(f["key"], "") for f in public if facts.get(f["key"])),
            "facts": {f["key"]: facts.get(f["key"], "") for f in public}, "labels": labels,
            "reasons": [f"{labels.get(c.field, c.field)} {facts.get(c.field)}" for c in conditions
                        if c.op == "in" and facts.get(c.field) and c.field in labels], "cautions": [], "distance": 0}


# ------------------------------------------------------------------------------------------------ memory
def dump(query):
    def value(v):
        return {"n": str(v)} if isinstance(v, Decimal) else v
    return {"families": list(query.families), "conditions": [
        {"field": c.field, "op": c.op, "values": [value(v) for v in c.values], "low": None if c.low is None else str(c.low),
         "high": None if c.high is None else str(c.high), "low_open": c.low_open, "high_open": c.high_open}
        for c in query.conditions]}


def load(data):
    if not isinstance(data, dict) or not data.get("families"):
        return None
    conditions = []
    for c in data.get("conditions") or []:
        values = tuple(Decimal(v["n"]) if isinstance(v, dict) else v for v in c.get("values") or [])
        conditions.append(Condition(c["field"], c["op"], values, None if c.get("low") is None else Decimal(c["low"]),
                                    None if c.get("high") is None else Decimal(c["high"]), bool(c.get("low_open")),
                                    bool(c.get("high_open"))))
    return Query(tuple(data["families"]), tuple(conditions))


def from_legacy(criteria, configured, lexicons):
    """The active search of an earlier turn made by the older searches, as a Query. None when it can't be represented
    exactly (words that matched nothing), so nothing is guessed."""
    stored = load((configured or criteria or {}).get("query"))
    if stored is not None:
        return stored if all(f in lexicons for f in stored.families) else None
    if configured and configured.get("family") in lexicons:
        words, conditions = lexicons[configured["family"]], []
        for key, value in (configured.get("filters") or {}).items():
            if key not in words.fields:
                return None
            number = decimal(value) if words.fields[key][1] in ("decimal", "integer") else None
            conditions.append(Condition(key, "in", (number if number is not None else str(value),)))
        for key, values in (configured.get("any_of") or {}).items():
            conditions.append(Condition(key, "in", tuple(values)))
        limits = {}
        for key, (op, value) in (configured.get("ranges") or {}).items():
            side = "low" if op[0] == ">" else "high"
            limits.setdefault(key.split("__")[0], {}).update({side: decimal(value), side + "_open": len(op) == 1})
        conditions += [Condition(k, "range", **v) for k, v in limits.items()]
        return Query((configured["family"],), tuple(conditions))
    if criteria:
        targets = [criteria["family"]] if criteria.get("family") else [k for k in BUILT_IN if k in lexicons]
        built = []
        for family in targets:
            words = lexicons.get(family)
            conditions = []
            if words is None:
                return None
            if criteria.get("near"):
                # Session 27: "around 22", then "just the U-cups": still around 22, closest first.
                conditions.append(Condition("nominal_mm", "near" if criteria.get("approximate") else "in", (decimal(criteria["near"]),)))
            elif criteria.get("low") and criteria.get("low") == criteria.get("high"):
                conditions.append(Condition("nominal_mm", "in", (decimal(criteria["low"]),)))
            elif criteria.get("low") or criteria.get("high"):
                conditions.append(Condition("nominal_mm", "range", low=decimal(criteria.get("low") or "x"),
                                            high=decimal(criteria.get("high") or "x")))
            ok = True
            for key, value in (criteria.get("exact") or {}).items():
                if key not in words.fields:
                    ok = False
                    continue
                if words.fields[key][1] == "choice":
                    options = [v for n, v in words.values.get(squash(value), ()) if n == key]
                    ok = ok and bool(options)
                    conditions.append(Condition(key, "in", tuple(sorted(options))))
                else:
                    conditions.append(Condition(key, "in", (decimal(value),)))
            reading = read(" ".join(criteria.get("words") or []), words)
            if reading.leftover or not ok:
                continue
            conditions += [c for c in reading.query.conditions if c.field not in {x.field for x in conditions}]
            built.append((family, tuple(conditions)))
        if built and all(b[1] == built[0][1] for b in built):
            return Query(tuple(b[0] for b in built), built[0][1])
    return None


def to_legacy(query, lexicons):
    """The same search in the older memory shapes, for the follow-ups that still read them. Conditions they cannot hold
    (exclusions, alternatives for seals) stay in `query`, which this module reads first."""
    family = query.families[0] if len(query.families) == 1 else ""
    if family and family not in BUILT_IN:
        filters, any_of, ranges = {}, {}, {}
        for c in query.conditions:
            if c.op == "in" and len(c.values) == 1:
                filters[c.field] = plain(c.values[0])
            elif c.op == "in":
                any_of[c.field] = [plain(v) for v in c.values]
            elif c.op == "range":
                both = c.low is not None and c.high is not None
                if c.low is not None:
                    ranges[c.field + ("__min" if both else "")] = (">" if c.low_open else ">=", plain(c.low))
                if c.high is not None:
                    ranges[c.field + ("__max" if both else "")] = ("<" if c.high_open else "<=", plain(c.high))
        return {"configured_search": {"family": family, "filters": filters, "any_of": any_of, "ranges": ranges,
                                      "query": dump(query)}}
    if not all(f in BUILT_IN for f in query.families):
        return {"configured_search": {"family": "", "filters": {}, "any_of": {}, "ranges": {}, "query": dump(query)}}
    memory = {"family": family, "near": "", "low": "", "high": "", "approximate": False, "exact": {}, "words": [],
              "query": dump(query)}
    for c in query.conditions:
        if c.field == "nominal_mm" and c.numeric_equal:
            memory["near"] = plain(c.values[0])
        elif c.field == "nominal_mm" and c.op == "near":
            memory["near"], memory["approximate"] = plain(c.values[0]), True
        elif c.field == "nominal_mm" and c.op == "range":
            memory["low"], memory["high"] = plain(c.low) if c.low is not None else "", plain(c.high) if c.high is not None else ""
        elif c.op == "in" and (len(c.values) == 1 or len({squash(v) for v in c.values}) == 1):
            memory["exact"][c.field] = plain(c.values[0])
    return {"search_criteria": memory}


def merge(previous, reading, words):
    """The active search with what the employee just said: a stated field replaces its old value, an exclusion is added,
    a field said to stay "the same" is carried over."""
    said = {c.field for c in reading.query.conditions if c.op != "not_in"}
    kept = [c for c in previous.conditions if c.field not in said and c.field in words.fields]
    new = [c for c in reading.query.conditions]
    merged = []
    for c in kept:
        out = next((n for n in new if n.field == c.field and n.op == "not_in"), None)
        if out is not None and c.op == "not_in":
            new.remove(out)
            c = replace(c, values=tuple(dict.fromkeys([*c.values, *out.values])))
        merged.append(c)
    return replace(reading.query, conditions=tuple(merged + new)), kept
