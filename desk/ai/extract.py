"""Local, deterministic extraction of structured claims from an employee's own words.

This runs entirely inside DataDesk. In the synthetic browser pilot ("extracted" disclosure mode)
the external provider never receives the employee's raw text. It receives only:

- a canonical restatement built from recognised claims (fixed wording plus validated values),
- the claims themselves with their exact character spans in the stored message, and
- fixed-template notes about input that was recognised but withheld (for example a centimetre
  value or a comma decimal), which never repeat the withheld value.

Unrecognised words stay local. Drawing and supplier values are recognised so DataDesk can
propose them locally with exact employee evidence, but they are never part of the wire claims.

Extraction is pure (no database access), so a stored message always re-extracts to the same
claims and spans. Evidence bindings rely on that when a proposal is accepted later.

Keyword recognition cannot prove that a message is free of confidential content. The control is
that only validated, typed values in recognised positions can leave the application.
"""
import re

from ..contract import validate_cell

LOCAL_FIELDS = ("drawing", "drawing_rev", "supplier")
DIMENSIONS = ("nominal_mm", "outer_mm", "width_mm")
TERMS = {
    "family": "family", "material_id": "identifier", "reference": "reference",
    "nominal_mm": "nominal diameter", "outer_mm": "outer diameter", "width_mm": "width",
    "pack": "pack", "grade": "material grade", "classification": "classification",
    "drawing": "drawing reference", "drawing_rev": "drawing revision", "supplier": "supplier reference",
}
FAMILY_TERMS = {"rod": "manufactured rod seal", "gasket": "purchased gasket"}

NUM = r"(\d+(?:[.,]\d+)?)"
UNIT = r"(?:\s*(mm|millimet(?:re|er)s?|cm|centimet(?:re|er)s?|m|metres?|meters?|inch(?:es)?|in(?![\w])(?!\s+(?!(?:x|by|long|wide|thick|thk|dia\w*|od|id|bore|length|lg|and|or)\b)[a-z])|\"))?"
SEP = r"(?:\s*(?:[:=]|'s\b|\bof\b|\bis\b|\bto\b|\bat\b|\bshould be\b|\bbe\b|\bas\b))*\s*"
SEP_TEXT = SEP.replace("'s\\b|", "")       # "the supplier's RX-2028 row" names a row, not the product's supplier reference
DIMENSION_LABELS = {  # Order matters: specific labels claim their spans before the generic "diameter".
    "outer_mm": r"outer(?:\s+diameter)?|outside(?:\s+diameter)?|(?<![\w-])o\.?d\.?(?![\w-])|housing(?:\s+diameter)?",
    "width_mm": r"width|wide|thickness|thick",
    "nominal_mm": r"nominal(?:\s+(?:diameter|size|dia))?|rod\s+(?:diameter|size)|shaft(?:\s+(?:diameter|size))?|bore|(?<![\w-])rod(?!\s+seal)|"
                  r"inner(?:\s+diameter)?|inside\s+diameter|(?<![\w-])(?<!material\s)i\.?d\.?(?![\w-])|(?<!outer\s)(?<!outside\s)diameter|dia\.?|Ø",
}
ID_TOKEN = r"([A-Za-z0-9Δ][A-Za-z0-9Δ._/-]{0,95}?)"
ID_END = r"(?=$|[\s,;!?)]|\.(?:\s|$))"
IDENTITY_LABEL = re.compile(
    # Session 19 (R1): \b after "it" so "how do we name its products" never yields the code "s".
    r"\b(?:call\s+it\b|(?:code|number)\s+(?:it|this|that)\b|call\s+(?:the|this|that)\s+(?:new\s+)?(?:one|product|part|item|record|seal|gasket|rod\s+seal)|"
    r"name\s+(?:the|this|that)\s+(?:new\s+)?(?:one|product|part|item|record)|called|name\s+it\b|named|new\s+(?:material\s+)?id(?:entifier)?|material\s+id(?:entifier)?|"
    r"identifier|new\s+(?:part\s+)?(?:number|code)\b|(?<!supplier\s)product\s+code\b|"
    # Session 17: \b after "code" so "product codes for rod seals" never yields the code "s".
    r"(?<!supplier\s)(?<!supplier's\s)(?<!suppliers\s)(?<!supplier’s\s)(?<!vendor\s)(?<!vendor's\s)(?<!their\s)(?<!stock\s)"
    r"(?<!product\s)(?<!part\s)(?<!drawing\s)(?<!supplier\sref\s)\bcode\b)" + SEP + ID_TOKEN + ID_END, re.I)
CLONE_AS = re.compile(r"\b(?:clone|copy|duplicate)\s+" + ID_TOKEN + r"\s+as\s+" + ID_TOKEN + ID_END, re.I)
REBASE = r"base\s+(?:it|(?:the|this|that)\s+(?:new\s+)?(?:product|part|item|record|plan))\s+on"
# Session 31 (D-198): "Drawing reference DRW-22295, revision A" and "supplier ref RX-1826" name a drawing or a supplier
# reference, never the product to copy. "reference"/"ref" right after "drawing" or "supplier" is that field's label.
OTHER_REFERENCE = (r"(?<!drawing\s)(?<!drawing's\s)(?<!supplier\s)(?<!supplier's\s)(?<!supplier’s\s)(?<!suppliers\s)"
                   r"(?<!vendor\s)(?<!vendor's\s)")
REFERENCE_LABEL = re.compile(
    r"\b(?:similar\s+to|based\s+on|based\s+off|off|like|same\s+as|copy\s+of|copy|from\s+reference|" + OTHER_REFERENCE +
    r"reference(?:\s+product)?|" + OTHER_REFERENCE + r"ref|using|use|from|" + REBASE +
    r")\s+(?:the\s+)?(?:product\s+|item\s+)?" + ID_TOKEN + ID_END, re.I)
SAME_AS = re.compile(r"\bsame\s+(?:[a-z]+\s+){0,4}?as\s+(?:the\s+)?(?:product\s+)?" + ID_TOKEN + ID_END, re.I)
COMPARE = re.compile(
    r"\b(?:compare|difference\s+between|differences\s+between)\s+" + ID_TOKEN +
    r"\s+(?:and|with|to|against|vs\.?)\s+(?:the\s+)?" + ID_TOKEN + ID_END, re.I)
MENTION = re.compile(r"(?<![\w./-])([A-Za-z0-9Δ][A-Za-z0-9Δ._/-]{1,95}?)" + ID_END)
# Session 27: "FIC-P26 from the supplier", "it's NBS-12095 for the supplier": the whole message is the supplier's reference.
REV_ONLY = re.compile(r"^\W*(?:(?:oops|no|nope|sorry|actually|wait|make\s+(?:it|that)|it'?s|should\s+be|i\s+meant|and)[\s,.]+)*rev(?:ision)?\.?\s+[A-Za-z0-9]{1,3}(?:\s+(?:sorry|please|then|not\s+\w{1,3}))?\W*$", re.I)
SUPPLIER_LAST = re.compile(r"^\W*(?:(?:it'?s|that'?s|and|ok(?:ay)?|then|yep|yes)[\s,]+)*(?=[\w./-]*\d)([A-Za-z0-9][A-Za-z0-9._/-]{1,40}?)\s+(?:is\s+|as\s+|for\s+|from\s+)(?:the\s+|our\s+|their\s+)?"
                           r"(?:supplier|vendor)(?:'?s)?(?:\s+(?:ref(?:erence)?|part(?:\s+number)?|code|number|one))?\W*$", re.I)
FIELD_TEXT = {
    "pack": (re.compile(r"\bpack(?:s)?(?:\s+(?:of|qty|quantity|size))?\s*[:=]?\s*(?:is\s+|to\s+)?(\d+)\b", re.I),
             re.compile(r"\b(\d+)\s*(?:per|/|a|in\s+a)\s*(?:pack|box|bag|carton|packet)\b", re.I),
             # Session 26: "in a box of 10", "bags of 25".
             re.compile(r"\b(?:box|bag|carton|packet|bundle)(?:es|s)?\s+of\s+(\d+)\b", re.I)),
    "grade": (re.compile(r"\b(?:material\s+)?grade" + SEP + r"([A-Za-z0-9][A-Za-z0-9._-]{0,40}?)" + ID_END, re.I),),
    "classification": (re.compile(r"\bclassification\b" + SEP + r"([A-Za-z][A-Za-z-]*(?:\s+[A-Za-z][A-Za-z-]*){0,3}?)"
                                  r"(?=\s*(?:$|[,.;!?]|\band\b|\bwith\b|\bgrade\b))", re.I),),
    # Session 31 (D-198): the word boundary after "rev"/"revision" stops "revision" with no value from yielding "ision".
    "drawing_rev": (re.compile(r"\b(?:drawing\s+)?rev(?:ision)?\b\.?" + SEP + r"([A-Za-z0-9]{1,8})\b", re.I),),
    "drawing": (re.compile(r"\bdrawing(?:\s+(?:ref(?:erence)?|number|no\.?))?" + SEP +
                           r"(?!rev)([A-Za-z0-9][A-Za-z0-9-]{0,40}?)" + ID_END, re.I),
                # Session 27: "DRW-75085, rev A for the drawing", "it's DRW-75085".
                re.compile(r"(?<![\w-])([A-Za-z]{1,6}-?\d[A-Za-z0-9-]{0,34})[\s,]+(?:rev(?:ision)?\.?\s+\w{1,8}[\s,]+)?(?:for|is|as|on)\s+(?:the\s+|its\s+)?drawing\b", re.I),
                re.compile(r"(?<![\w-])((?:DRW|DWG|DRG)-?\d[A-Za-z0-9-]{0,34})" + ID_END, re.I)),
    "supplier": (SUPPLIER_LAST,
                 re.compile(r"\b(?:put|use|add|set|enter|record)\s+([A-Za-z0-9][A-Za-z0-9._/-]{1,40}?)\s+(?:as|for|in)\s+(?:the\s+|its\s+)?supplier"
                            r"(?:'s)?(?:\s+(?:ref(?:erence)?|part(?:\s+number)?|code|number))?\b", re.I),
                 re.compile(r"\bsupplier(?:\s+(?:ref(?:erence)?|part(?:\s+number)?|code|number))?" + SEP_TEXT +
                            r"(?!(?:list|file|sheet|document|data|table|catalogue|catalog|rows?|lines?|price|"
                            r"parts?|documents?)\b)([A-Za-z0-9][A-Za-z0-9._/-]{0,40}?)" + ID_END, re.I),),
}
APPROXIMATE = re.compile(r"(?:around|about|approx(?:imately)?\.?|roughly|near|close\s+to|~)\s*$", re.I)
# Session 25: a range at the end of the message needs no unit ("N70 wipers 18 to 22"), and "from 18 up to 22" counts.
RANGE = re.compile(r"(?<![\w.-])(?:between\s+(\d+(?:\.\d+)?)\s*(?:mm)?\s*(?:-|–|to|and)|(?:from\s+)?(\d+(?:\.\d+)?)\s*(?:mm)?\s*"
                   r"(?:-|–|to|up\s+to))\s*(\d+(?:\.\d+)?)(?:\s*mm\b|(?=\s*(?:$|[?.,!;]|(?:mm|nominal|rod|shaft)\b)))", re.I)
NOMINAL_PHRASE_BEFORE = re.compile(r"\b(?:make\s+it|it(?:'s|\s+is|\s+should\s+be)|set\s+it\s+to|size(?:\s+is)?|"
                                   r"an?|(?:an?\s+)?new|"
                                   # Session 18: "like GK-100119 but 52 mm" - the new product's size.
                                   r"but(?:\s+(?:with\s+)?(?:an?|in))?|except(?:\s+in)?)\s*$", re.I)       # Session 17: "a new 22 mm one"
NOMINAL_PHRASE_AFTER = re.compile(r"\s*(?:manufactured\s+|purchased\s+)?(?:rod[\s-]*seals?|gaskets?|seals?)\b", re.I)
APPROX_NUMBER = re.compile(r"\b(?:around|about|approx(?:imately)?\.?|roughly|near|close\s+to)\s*~?\s*"
                           r"(\d+(?:\.\d+)?)(?![\d.,]|\s*(?:cm|m\b|in\b|inch|\"|mm))", re.I)
MIL = re.compile(r"(?<![\w.-])(\d+(?:\.\d+)?)\s*mils?\b", re.I)
# Session 18: "a 1 inch rod", "3/4 in.", "1-1/2\"" are search hints in millimetres (exact, never a field value).
INCH_HINT = re.compile(r"(?<![\w.-])(\d+(?:\.\d+)?|\d+/\d+|\d+[\s-]\d+/\d+)\s*(?:inch(?:es)?\b|in(?:\.|\b)(?!\s+[a-z])|\")", re.I)
BARE = re.compile(r"(?<![\w.-])" + NUM + r"\s*mm\b", re.I)
INTENTS = (
    ("create", r"\b(?:create|new|make|add|set\s+up|raise|start)\b"),
    ("find", r"\b(?:find|search|show|list|look\s*up|lookup|any|do\s+we\s+have|existing|which)\b"),
    ("similar", r"\b(?:similar|comparable|alternatives?|close\s+to|like)\b"),
    ("compare", r"\b(?:compare|difference|differences|differ|vs\.?|versus)\b"),
    ("missing", r"\b(?:missing|still\s+need|outstanding|what\s+else|left|remaining)\b"),
    ("correct", r"\b(?:correct|change|update|fix|instead|should\s+be)\b"),
)
STOPWORDS = {"it", "the", "a", "an", "this", "that", "same", "one", "me", "us", "product", "item", "seal", "rod",
             "gasket", "similar", "existing", "reference", "and", "with", "of", "to", "as", "for", "new"}


def _id_like(token):
    """An unlabelled token is a possible product identifier only if it looks like a code."""
    if token.lower() in STOPWORDS or len(token) < 3 or re.fullmatch(r"\d+(?:st|nd|rd|th|ish)", token, re.I):
        return False
    has_digit = any(c.isdigit() for c in token)
    if token.isdigit():
        return token.startswith("0") and len(token) >= 4
    if has_digit and any(c.isalpha() for c in token):
        return not re.fullmatch(r"\d+(?:\.\d+)?(?:mm|cm|m|in)", token, re.I)
    return "-" in token and token.upper() == token and any(c.isalpha() for c in token)


def _ordinary_words():
    from .vocabulary import WORDS
    return WORDS


def _valid(field, value):
    try:
        validate_cell("material_id" if field in ("reference", "compare_1", "compare_2") else field, value)
    except ValueError:
        return False
    return True


class _Collector:
    def __init__(self, text):
        self.text = text
        self.claims = {}
        self.conflicts = set()
        self.notes = []
        self.used = []

    def overlaps(self, start, end):
        return any(start < e and s < end for s, e in self.used)

    def add(self, field, value, start, end, claim_span=None):
        self.used.append(claim_span or (start, end))
        if field in self.conflicts:
            return
        existing = self.claims.get(field)
        if existing and existing["value"] != value:
            self.conflicts.add(field)
            del self.claims[field]
            self.note(f"conflicting {TERMS.get(field, field)} values were withheld")
            return
        if not existing:
            self.claims[field] = {"id": field, "value": value, "span": [start, end]}

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)


REFERENCE_DESCRIPTION = re.compile(r"\b(?:from|off|on|like|copy(?:ing)?|of|use|using)\s+(?P<phrase>the\s+(?:[\w.-]+\s+){1,7}?ones?)\b", re.I)


def extract(text):
    """Return {claims, intents, search, notes} for one employee message."""
    from .schema import without_replaced
    text = without_replaced(text)
    found, conflicts = _extract(text)
    if conflicts and REFERENCE_DESCRIPTION.search(text):
        # Session 26 (S25-53): "base it on the widest of the 46 OD ones, but make the OD 47": the size inside the reference's
        # description is not a second value for the new product. The description is blanked; every span stays exact.
        blank = REFERENCE_DESCRIPTION.sub(lambda m: m[0][:m.start("phrase") - m.start()] + " " * len(m["phrase"]), text)
        again, still = _extract(blank)
        if not still:
            return again
    return found


def _extract(text):
    out = _Collector(text)
    for change in RELATIVE_CHANGE.finditer(text):
        # "2 mm wider" is a change, not a value: never claim its number as a dimension.
        out.used.append(change.span())
        out.note("a relative change was recognised; it is calculated only from a known current value")
    _family(out)
    _compare(out)
    clone = CLONE_AS.search(text)
    if clone and _valid("reference", clone[1]) and _valid("material_id", clone[2]) and clone[1] != clone[2] and _id_like(clone[2]):
        # Session 26: "copy BRG-25-O as a C3" names a value, not a new product called "a".
        out.add("reference", clone[1], *clone.span(1))
        out.add("material_id", clone[2], *clone.span(2))
    for pattern, field in ((IDENTITY_LABEL, "material_id"), (SAME_AS, "reference"), (REFERENCE_LABEL, "reference")):
        for match in pattern.finditer(text):
            value = match[1]
            if value.lower() in STOPWORDS or out.overlaps(*match.span(1)):
                continue
            if field == "material_id" and re.match(r"(?:code|number)\s+(?:it|this|that)\b", match[0], re.I) \
                    and not re.search(r"\d", value):
                continue      # Session 22: "code it properly" is not a product code; "code it RS-145002" is
            if field == "material_id" and (
                    len(value) < 2 or (value.islower() and value in _ordinary_words())
                    or re.search(r"\b(?:no|not|without|don'?t\s+have|haven'?t\s+got|need)\s+(?:the\s+|a\s+|any\s+)?"
                                 r"(?:new\s+)?(?:product\s+)?(?:code|number|id)\s*(?:is\s+|for\s+it\s+)?$",
                                 text[:match.start(1)], re.I)):
                continue      # "no code yet": an ordinary word or a negated label is never a product code (Session 16)
            if _valid(field, value) and (field == "material_id" or _id_like(value)
                                         or (value[0].isdigit() and not re.fullmatch(r"\d{1,3}(?:\.\d+)?", value))):
                out.add(field, value, *match.span(1), claim_span=match.span())
    _dimensions(out)
    _fields(out)
    search = _search(out)
    _mentions(out)
    # Identifier tokens such as DRW-NEW-77 must not trigger intents.
    words = re.sub(r"[A-Za-z0-9Δ]+(?:[-_/.][A-Za-z0-9Δ]+)+", " ", text)
    intents = [name for name, pattern in INTENTS if re.search(pattern, words, re.I)]
    return {"claims": out.claims, "intents": intents, "search": search, "notes": out.notes}, out.conflicts


def _family(out):
    rod = re.search(r"(?<![\w-])(?:rod[\s-]*seals?|rods?)(?![\w-])", out.text, re.I)
    gasket = re.search(r"(?<![\w-])(?:gaskets?|gask[ie]ts?|gaskts?|gaskest?|gasgets?)(?![\w-])", out.text, re.I)
    if rod and gasket:
        out.note("both product families were mentioned; the family was withheld")
    elif rod or gasket:
        match, family = (rod, "rod") if rod else (gasket, "gasket")
        out.claims["family"] = {"id": "family", "value": family, "span": list(match.span())}


def _compare(out):
    match = COMPARE.search(out.text)
    code_like = lambda v: bool(re.search(r"\d", v) or (re.search(r"[-_/.]", v) and v.upper() == v))
    # Session 16: "the difference between you and ChatGPT" names no products.
    if match and match[1] != match[2] and all(_valid("reference", v) and code_like(v) for v in (match[1], match[2])):
        out.add("compare_1", match[1], *match.span(1))
        out.add("compare_2", match[2], *match.span(2))


SIZE_TRIPLE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)(?:\s*[x×]\s*(\d+(?:\.\d+)?))?\s*(mm)?(?![\w.])",
                         re.I)


def _dimensions(out):
    # Seal size notation "d x D x H" (nominal × outer × width), the usual way rod seals are written.
    for match in SIZE_TRIPLE.finditer(out.text):
        fields = ("nominal_mm", "outer_mm", "width_mm")
        for index, field in enumerate(fields, 1):
            if match[index] and _valid(field, match[index]):
                out.add(field, match[index], *match.span(index), claim_span=match.span(index))
        out.used.append(match.span())
    # Each value may be named by the word before it ("OD 30") or after it ("30 OD"). A number that
    # sits between two dimension words ("18 id 30 od 4 wide") is settled by the style the rest of
    # the message uses unambiguously; without such evidence it is withheld and the employee asked.
    for field, label in DIMENSION_LABELS.items():
        # "change outer from 28 to 30": the new value is the one after "to".
        moved = re.compile(r"(?:" + label + r")\s+(?:from\s+)" + NUM + UNIT + r"\s+to\s+" + NUM + UNIT + r"(?![\w./])", re.I)
        for match in moved.finditer(out.text):
            if not out.overlaps(*match.span()):
                _quantity(out, field, _Match(match, 3))
                out.used.append(match.span())
    candidates = []
    for field, label in DIMENSION_LABELS.items():
        before = re.compile(r"(" + label + r")" + SEP + r"(?<![\w.-])" + NUM + UNIT + r"(?![\w.])", re.I)
        after = re.compile(r"(?<![\w.-])" + NUM + UNIT + r"\s+(?:(?:on|in|for|at)\s+(?:the\s+)?)?(" + label + r")\b", re.I)
        for match in before.finditer(out.text):
            candidates.append((field, "before", match, match.span(2), match.span(1), 2))
        for match in after.finditer(out.text):
            candidates.append((field, "after", match, match.span(1), match.span(3), 1))
    unsafe = []
    for c in candidates:
        start, end = c[3]
        after, before = out.text[end:end + 16], out.text[max(0, start - 6):start]
        if (re.match(r"\s*/\s*\d|\s*(?:is|was)\s+wrong|\s*isn'?t|\s*or\s+\d", after, re.I)
                or re.search(r"\d\s*/\s*$|\bnot\s+$", before, re.I)):
            unsafe.append(c[3])
    for span in unsafe:
        out.used.append(span)
        out.note("a value that was a fraction, marked wrong, or one of two alternatives was withheld; give the "
                 "exact value in millimetres")
    candidates = [c for c in candidates if not out.overlaps(*c[3])]
    by_number, by_label = {}, {}
    for c in candidates:
        by_number.setdefault(c[3], []).append(c)
        by_label.setdefault(c[4], []).append(c)
    sure = [c for c in candidates if len(by_number[c[3]]) == 1 or len(by_label[c[4]]) == 1]
    votes = {style: sum(1 for c in sure if c[1] == style) for style in ("before", "after")}
    style = max(votes, key=votes.get) if votes["before"] != votes["after"] else None
    used_labels = set()
    for number, options in sorted(by_number.items()):
        fields = {c[0] for c in options}
        pick = options[0] if len(fields) == 1 else next((c for c in options if c[1] == style), None)
        if pick is None or pick[4] in used_labels:
            out.used.append(number)
            names = " or ".join(sorted(TERMS[c[0]] for c in options))
            out.note(f"it wasn't clear whether a value is the {names}, so it was withheld; name each dimension "
                     "before its value")
            continue
        used_labels.add(pick[4])
        field, _style, match, _n, _l, group = pick
        _quantity(out, field, _Match(match, group))


class _Match:
    """Present a candidate's number and unit groups as groups 1 and 2 for _quantity()."""

    def __init__(self, match, group):
        self.match, self.group = match, group

    def __getitem__(self, index):
        return self.match[self.group + index - 1] if index else self.match[0]

    def span(self, index=0):
        return self.match.span(self.group + index - 1) if index else self.match.span()


RELATIVE_CHANGE = re.compile(r"(?<![\w.-])\d+(?:[.,]\d+)?\s*(?:mm|cm|in(?:ch(?:es)?)?)?\s*(?:wider|narrower|bigger|"
                             r"smaller|larger|thicker|thinner|longer|shorter)\b|\b(?:increase|decrease|reduce|"
                             r"raise|lower|drop|cut|bump|add|take|push|bring|widen|lengthen|extend|shorten|trim|shrink|grow)\s+(?:the\s+)?"
                             r"[a-z ]{2,30}?\s+by\s+\d|"
                             r"\b(?:longer|shorter|wider|narrower|thicker|thinner)\s+by\s+\d+(?:\.\d+)?|"
                             r"\b(?:another|extra|further|additional)\s+\d+(?:\.\d+)?\s*(?:mm)?\s+(?:on|onto|to)\s+(?:the\s+)?[a-z]|"
                             # Session 26: "bore up by 1", "width down by 0.5", "OD plus 2".
                             r"\b(?:[a-z/.]+\s+){0,2}[a-z/.]{2,12}\s+(?:up|down)\s+by\s+\d|\b(?:width|od|o/d|id|bore|length|nominal|diameter|thickness|size)\s+(?:plus|minus)\s+\d|"
                             # Session 21: "0.5 mm less", "take 1 mm off the width", "add 2 mm to the length".
                             r"(?<![\w.-])\d+(?:[.,]\d+)?\s*mm\s*(?:less|more)\b|"
                             r"\b(?:take|knock|shave|trim|add|put)\s+\d+(?:[.,]\d+)?\s*mm\s+(?:off|onto|on\s*to|to)\b", re.I)


# Session 27.1: "OD 1.5 less", "the width 1 up", "drop the OD 1.5": the number is the size of a change. schema._relative reads the
# change; this reader had taken the same number as the new total.
CHANGE_AFTER = re.compile(r"\s*(?:mm|mils?|millimet(?:re|er)s?)?\s*(?:less|more|extra|smaller|bigger|larger|wider|narrower|longer|shorter|thicker|thinner|up(?!\s+to\b)|down(?!\s+to\b)|under|over|off|"
                          r"lower|higher|greater)\b(?!\s+(?:a|the)\s+\w+\s+(?:rod|shaft|bore))", re.I)
CHANGE_BEFORE = re.compile(r"\b(?:drop|reduce|cut|lower|raise|increase|trim|shrink|bump|knock|shave)\s+(?:the\s+|its\s+)?$", re.I)


def _quantity(out, field, match):
    value, unit = match[1], (match[2] or "").lower()
    term = TERMS[field]
    if CHANGE_AFTER.match(out.text, match.span(1)[1]) or (CHANGE_BEFORE.search(out.text[:match.span()[0]])
                                                                       and not re.search(r"\bto\b", match[0], re.I)):
        return
    if "," in value:
        out.used.append(match.span())
        out.note(f"the {term} uses a comma decimal; it was withheld until confirmed in millimetres")
        return
    if unit and not unit.startswith(("mm", "millim")):
        out.used.append(match.span())
        out.note(f"the {term} was not given in millimetres; it was withheld without conversion")
        return
    if _valid(field, value):
        out.add(field, value, *match.span(1), claim_span=match.span())


def _fields(out):
    for field, patterns in FIELD_TEXT.items():
        for pattern in patterns:
            for match in pattern.finditer(out.text):
                value = match[1]
                if out.overlaps(*match.span(1)) or (field != "drawing_rev" and value.lower() in STOPWORDS):
                    continue
                if field == "drawing_rev" and not re.search(r"\bdrawing\b|\b(?:DRW|DWG|DRG)-?\d", out.text, re.I) and not REV_ONLY.match(out.text):
                    continue
                if field in ("supplier", "drawing") and not re.search(r"\d", value):
                    continue    # "whats the supplier part again": a reference always contains a digit
                if field == "classification" and re.search(r"\b(?:wrong|right|correct|incorrect|mine|yours|different|same|missing|blank|empty|not|should|ok(?:ay)?|fine|there|on|it|that|what)\b", value, re.I):
                    continue    # Session 27.1: "the classification's wrong on mine, should be wiper" names no classification there
                if field == "grade" and (value.lower() in _ordinary_words() or re.match(r"grade[a-z]", match[0][match[0].lower().rfind(
                        "grade"):], re.I) or len(value) < 2):
                    continue    # Session 26: "what's the grade on that?", "what grades do we ..." state no grade
                if _valid(field, value):
                    out.add(field, value, *match.span(1), claim_span=match.span())


from .vocabulary import NUMBER_PHRASE, number_phrase_value  # noqa: E402


def inch_mm(raw):
    """Exact millimetres for an inch quantity ("1", "0.75", "3/4", "1 1/2"), or None if not exact to 0.001 mm."""
    from decimal import Decimal, InvalidOperation
    try:
        total = Decimal(0)
        for part in re.split(r"[\s-]+", raw.strip()):
            if "/" in part:
                top, bottom = part.split("/")
                total += Decimal(top) / Decimal(bottom)
            else:
                total += Decimal(part)
    except (InvalidOperation, ZeroDivisionError, ValueError):
        return None
    value = total * Decimal("25.4")
    if value <= 0 or value != value.quantize(Decimal("0.001")):
        return None
    return format(value.quantize(Decimal("0.001")).normalize(), "f")


def _search(out):
    """Bounded numeric search hints. These guide local retrieval only and are never evidence."""
    search = {}
    rng = RANGE.search(out.text)
    if rng and not out.overlaps(*rng.span()):
        low, high = sorted((rng[1] or rng[2], rng[3]), key=float)
        search = {"nominal_min": low, "nominal_max": high}
        out.used.append(rng.span())
    else:
        nominal = out.claims.get("nominal_mm")
        bare = [m for m in BARE.finditer(out.text) if not out.overlaps(*m.span())]
        if nominal:
            search = {"near": nominal["value"]}
        elif len(bare) == 1 and "," not in bare[0][1]:
            match = bare[0]
            search = {"near": match[1]}
            approximate = APPROXIMATE.search(out.text[:match.start()])
            sized = NOMINAL_PHRASE_BEFORE.search(out.text[:match.start()]) or \
                NOMINAL_PHRASE_AFTER.match(out.text[match.end():])
            if sized and not approximate and _valid("nominal_mm", match[1]):
                # "make it 18 mm" / "an 18 mm rod seal": the size of a seal or gasket is its nominal diameter.
                out.add("nominal_mm", match[1], *match.span(1), claim_span=match.span())
            else:
                out.used.append(match.span())
                if not approximate:
                    out.note("a millimetre value without a dimension name was used only to search")
        elif len(bare) > 1:
            out.note("several unnamed millimetre values were withheld; name each dimension")
        elif MIL.search(out.text) and not out.overlaps(*MIL.search(out.text).span(1)):
            # NZ/AU workshop slang: "20 mil" means 20 millimetres. Used only as a search hint, never as a value.
            mil = MIL.search(out.text)
            search = {"near": mil[1]}
            out.used.append(mil.span())
            out.note(f"“{mil[0].strip()}” was read as {mil[1]} mm for searching")
        elif INCH_HINT.search(out.text) and inch_mm(INCH_HINT.search(out.text)[1]):
            hint = INCH_HINT.search(out.text)
            search = {"near": inch_mm(hint[1])}
            out.used.append(hint.span())
            out.note(f"“{hint[0].strip()}” was read as {search['near']} mm for searching")
        else:
            loose = APPROX_NUMBER.search(out.text)
            spelled = NUMBER_PHRASE.search(out.text)
            if loose and not out.overlaps(*loose.span(1)) and _valid("nominal_mm", loose[1]):
                search = {"near": loose[1]}
                out.used.append(loose.span())
            elif spelled and number_phrase_value(spelled) and not out.overlaps(*spelled.span()):
                # Session 15: "near twenty millimetres". A search hint only, never a field value.
                value = str(number_phrase_value(spelled))
                search = {"near": value}
                out.used.append(spelled.span())
                out.note(f"“{spelled[0].strip()}” was read as {value} mm for searching")
    fit = FIT_SIZE.search(out.text)
    if search and search.get("near") and fit and fit[1] == search["near"] and not APPROXIMATE.search(out.text[:fit.start()]):
        # Session 24 (F23-01): "for a 40 rod", "to fit a 25 shaft" names the exact size the seal must fit, not a
        # neighbourhood; nearby sizes are not listed as if they were matches.
        search = {"nominal_min": fit[1], "nominal_max": fit[1]}
    if search and "family" in out.claims:
        search["family"] = out.claims["family"]["value"]
    return search or None


FIT_SIZE = re.compile(r"\b(?:for|fit|fits|suit|suits|on)\s+(?:a|an|the)\s+(\d+(?:\.\d+)?)\s*(?:mm\s+)?(?:rod|shaft|piston\s+rod)\b",
                      re.I)


def _mentions(out):
    known = {c["value"] for c in out.claims.values()}
    count = 0
    for match in MENTION.finditer(out.text):
        token = match[1]
        if token in known or out.overlaps(*match.span(1)) or not _id_like(token) or not _valid("reference", token):
            continue
        count += 1
        if count > 3:
            break
        key = f"mention_{count}"
        out.claims[key] = {"id": key, "value": token, "span": list(match.span(1))}
        known.add(token)


def field_of(handle):
    """Claim keys are field names, optionally numbered (mention_1) for repeatable roles."""
    return re.sub(r"_\d$", "", handle) if handle.startswith(("mention_", "compare_")) else handle


def canonical(extraction, *, local=True):
    """Fixed-wording restatement. This replaces the raw message on the wire."""
    claims = extraction["claims"]
    parts = []
    if extraction["intents"]:
        parts.append("intent: " + ", ".join(extraction["intents"]))
    for key, claim in claims.items():
        field = field_of(key)
        if field in LOCAL_FIELDS:
            continue
        if field == "family":
            parts.append(f"family: {FAMILY_TERMS[claim['value']]}")
        elif field in DIMENSIONS:
            parts.append(f"{TERMS[field]}: {claim['value']} mm")
        elif field == "mention":
            parts.append(f"mentioned identifier: {claim['value']}")
        elif field == "compare":
            parts.append(f"compare: {claim['value']}")
        else:
            parts.append(f"{TERMS[field]}: {claim['value']}")
    search = extraction["search"]
    if search:
        if "near" in search:
            parts.append(f"search: nominal near {search['near']} mm")
        else:
            parts.append(f"search: nominal {search['nominal_min']} to {search['nominal_max']} mm")
    held = [TERMS[f] for f in LOCAL_FIELDS if f in claims]
    if held and local:
        parts.append("supplied locally, value withheld: " + ", ".join(held))
    parts.extend(f"note: {note}" for note in extraction["notes"])
    return "; ".join(parts) or "no recognised product details"


def wire_claims(extraction):
    return {key: {"id": key, "value": c["value"], "span": c["span"]}
            for key, c in extraction["claims"].items() if field_of(key) not in LOCAL_FIELDS}
