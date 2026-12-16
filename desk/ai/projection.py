"""Minimal, policy-controlled projections for the AI provider (Session 09).

Two requests can leave DataDesk, both tool-free and one per employee message at most:

- wording:   rewrite DataDesk's own result (see engine.wording_request)
- interpret: help understand a message the local engine could not place

Rules applied to both, verified by tests on the serialized HTTP body:

- Product codes never leave: every identifier is replaced by an opaque handle (P1, P2, ...)
  and replies are mapped back locally. A handle the model invents is rejected.
- Grades and classification wording leave only if the workspace policy shares them
  (`policy.ai_share`); otherwise they are replaced by "[withheld]". Dimension numbers leave
  only if "dimensions" is shared; otherwise no AI request is made at all.
- For interpretation the employee's words are reduced to a fixed vocabulary of common and
  task words. Every other word becomes "·", numbers become <N1>, codes become handles.
  Names, customers, prices and free text therefore never leave, even when the message is
  unusual. This is masking, not a guarantee that nothing can be inferred from word order.
"""
import re

from .. import policy
from . import vocabulary

IDENTIFIER = re.compile(r"(?<![\w-])(?=[A-Za-z0-9Δ._/-]*\d)(?=[A-Za-z0-9Δ._/-]*[A-Za-z])[A-Za-z0-9Δ][A-Za-z0-9Δ._/-]{2,}"
                        r"(?<![.,])")
HANDLE = re.compile(r"\bP\d{1,3}\b")      # Session 27: "C3" is a bearing clearance; every reply that said it was refused
NUMBER = re.compile(r"^\d+(?:[.,]\d+)?$")
VOCAB = set("""
a an the this that these those it its they them their there here i me my we our us you your he she
is are was were be been am do does did have has had can could would should will shall may might must
and or but not no yes if then than so also only just again still too very more less most least
what which who whom whose when where why how whatever anything something nothing everything
to of in on at by for with from into about around near over under between up down out off as
please thanks thank hi hello hey ok okay sure right wrong same different other another first second
third last next previous earlier later new old both all any some each every few many much one two
three four five
find search show look list get give tell want need like make create add change update correct fix
use using keep remove delete clear start again stop compare difference differ similar closest best
match nearest pick choose take copy clone based describe description explain mean means help know
check missing left remaining else submit approve export import send review ready status done
product products item items part parts record records seal seals rod rods gasket gaskets wiper
wipers ring rings bolt bolts nut nuts washer washers fitting fittings valve valves
size sizes diameter nominal outer inner width thick thickness wide length pack packs quantity per
grade material classification supplier drawing revision rev family type kind code codes
mm millimetre millimetres millimeter millimeters inch inches cm metre metres bigger smaller larger
wider narrower thicker thinner about roughly approximately
result results option options one ones catalogue list stock stocked sell sold
shaft housing bore groove piston cylinder od id height deep depth section cross
sorry meant actually instead should mistake typo rather oops earlier before original keep same everything
run through walk gap gaps handover hand finish complete prepare requirements required remaining reason
values numbers picked chose selected suggested owe blockers readiness
errand lunch meal order coffee burger unavailable busy failed wording technical specifications spec
""".split())
LEGACY_VOCAB = frozenset(VOCAB)       # masking-v1 (Sessions 09-14)
VOCAB |= vocabulary.WORDS


def configured_words(workspace, shared=False):
    """Words from configured family definitions that masking-v2 would newly reveal. They stay hidden, so the
    larger vocabulary never discloses more about a configured family than masking-v1 did (D-61).
    With the owner's "configured" share (D-76) only words of internal and restricted fields stay hidden."""
    from .schema import configured
    words, public = set(), set()
    for s in configured(workspace):
        texts = [] if shared else [s.key, s.label, s.plural]
        for f in s.fields:
            if shared and public_field(f):
                public.update(re.findall(r"[a-z][a-z'-]+", " ".join([f.key, f.label, *f.aliases, *map(str, f.choices),
                                                                       s.key, s.label, s.plural]).lower().replace("_", " ")))
                continue
            texts += [f.key, f.label, *f.aliases, *(str(c) for c in f.choices)]
        for text in texts:
            words.update(re.findall(r"[a-z][a-z'-]+", str(text).lower().replace("_", " ")))
    return frozenset(words - LEGACY_VOCAB - public)


def public_field(f):
    """A configured field whose values may be shared under "configured": customer-visible, typed (no free text)."""
    return f.access == "public" and f.type in ("choice", "decimal", "integer")


def configured_values(workspace):
    """Lower-cased allowed values of shareable configured fields ("m12", "a4-80", "stainless a4")."""
    from .schema import configured
    values = {str(c).lower() for s in configured(workspace) for f in s.fields if public_field(f) for c in f.choices}
    words = {w for s in configured(workspace) for f in s.fields if public_field(f)
             for w in re.findall(r"[a-z0-9][a-z0-9.'-]*", " ".join([f.label, *f.aliases, *map(str, f.choices), s.label,
                                                                    s.plural]).lower())}
    return frozenset(values | words)


def shared_terms(workspace, share):
    """{"galv": "Hot-dip galvanised", "u cup": "U-cup rod seal"}: words DataDesk already reads as one recorded value of a field
    the owner shares (Session 27, D-162). The employee's word is replaced by that value, so the model gets the meaning and
    nothing leaves that a search result would not already carry. Ordinary listed words are only replaced when they are the
    business's own short form of a value."""
    from .query import lexicon
    from .schema import configured
    public = {(s.key, f.key) for s in configured(workspace) for f in s.fields if public_field(f)} if "configured" in share else set()
    found = {}
    for family, words in lexicon(workspace).items():
        for source in (words.values, words.words):
            for word, owners in source.items():
                for name, value in owners:
                    allowed = name in share if family in ("rod", "gasket") else (family, name) in public
                    key = word if allowed and re.search(r"[a-z]{2}", word) else None
                    if key:
                        found.setdefault(key, set()).add(words.display.get(re.sub(r"[^a-z0-9]", "", value.casefold()), value))
                    else:
                        found.setdefault(word, set()).add("")        # also something that is not shared: never replaced
    return {word: next(iter(values)) for word, values in found.items() if len(values) == 1 and "" not in values}


class Mask:
    def __init__(self, workspace, codes=()):
        self.share = policy.ai_share(workspace)
        self.configured = "configured" in self.share
        self.hidden = configured_words(workspace, shared=self.configured)
        self.revealed = configured_values(workspace) if self.configured else frozenset()
        if "grade" in self.share:
            # S18-F13: a shared grade typed by the employee ("only the ones in PU93") is a grade, not a product
            # handle; otherwise the model cannot connect it to the grades it sees in the results.
            from ..catalogue import facets, released_revisions
            self.revealed = self.revealed | {g.lower() for g in facets(released_revisions(workspace))["grade"]}
        self.terms = shared_terms(workspace, self.share)
        self.handles = {}
        self.withheld = {}
        hidden = [c for c in ("grade", "classification") if c not in self.share]
        if hidden:
            # Session 26 (S26-11, D-157): every grade or classification this business records is withheld from any text that leaves,
            # not only those of the rows being projected. A comparison summary ("they differ in classification (Wiper seal vs
            # ...)") carried the values of rows that were projected without them.
            from ..catalogue import facets, released_revisions
            found = facets(released_revisions(workspace))
            for category in hidden:
                for value in found[category]:
                    self.withheld[value] = "[withheld]"
                    if value.lower() not in ("rod seal", "gasket", "seal"):      # the family's own name is not a classification
                        self.withheld[value.lower()] = "[withheld]"
        for code in codes:
            self.handle(code)

    def handle(self, code):
        if code not in self.handles:
            self.handles[code] = f"P{len(self.handles) + 1}"
        return self.handles[code]

    def withhold(self, field, value):
        if value and field not in self.share:
            self.withheld[value] = "[withheld]"
        return value if field in self.share else ("[withheld]" if value else "")

    def text(self, text):
        for code in sorted(self.handles, key=len, reverse=True):
            text = re.sub(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", self.handles[code], text)
        for value in sorted(self.withheld, key=len, reverse=True):
            text = re.sub(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", "[withheld]", text)
        # Anything else that still looks like a code is replaced too.
        return IDENTIFIER.sub(lambda m: m[0] if HANDLE.fullmatch(m[0]) else self.handle(m[0]), text)

    def unmask(self, text):
        reverse = {h: c for c, h in self.handles.items()}
        unknown = [h for h in HANDLE.findall(text) if h not in reverse]
        if unknown:
            return None
        return HANDLE.sub(lambda m: reverse[m[0]], text)


SIZES = re.compile(r"(?<![\w./-])((?:M)?\d+(?:\.\d+)?)((?:\s?[x×]\s?\d+(?:\.\d+)?){1,2})(?=mm\b|[\s,;:!?)]|\.(?:\s|$)|$)", re.I)


def apart(text):
    """"45x55x5.5" and "M8x40" as separate sizes ("45 x 55 x 5.5"), never as one product code (Session 27). Same characters, only
    spaces are added, so each number keeps its order."""
    return SIZES.sub(lambda m: m[1] + re.sub(r"\s?[x×]\s?", " x ", m[2], flags=re.I), text)


def _term(tokens, index, mask):
    """(shared value, number of words) when one or two words here are the business's own name for a shared value."""
    terms = getattr(mask, "terms", None)
    for size in (2, 1) if terms else ():
        words = [t.strip(".,;:!?()\"'") for t in tokens[index:index + size]]
        if len(words) < size or any(re.search(r"\d", w) for w in words) or (size == 2 and tokens[index][-1:] in ",;.?!"):
            continue
        joined = "".join(re.sub(r"[^a-z]", "", w.lower()) for w in words)
        for form in (joined, joined[:-1] if joined.endswith("s") else ""):
            value = mask.terms.get(form) if form else None
            if value and (size == 2 or form not in _PLAIN):
                return value, size
        if size == 1 and len(joined) >= 4 and joined not in VOCAB and joined not in _PLAIN:
            starts = {v for k, v in mask.terms.items() if k.startswith(joined)}       # "galv"
            if len(starts) == 1:
                return next(iter(starts)), 1
    return None, 0


# Single words that are far more often ordinary English than a product value ("open a new one", "that's plain wrong").
_PLAIN = frozenset("open plain full face flat ring standard general set cap hex square round light heavy foot mount metal hot dip wound cup pt gr".split()) \
    | vocabulary.MATERIAL_WORDS | vocabulary.CLASSIFICATION_WORDS      # already sent as the trade word they are


def masked_words(text, mask, *, include_numbers=True):
    """The employee message reduced to known words, number placeholders and code handles."""
    numbers, out = {}, []
    opening = True                # the next word starts a sentence, where a capital letter says nothing
    text = re.sub(r"\b(I|we|you|they|it|that|what)[’'](m|re|ve|ll|d|s)\b",
                  lambda match: match[1] + " " + {"m": "am", "re": "are", "ve": "have", "ll": "will",
                                                   "d": "would", "s": "is"}[match[2].lower()], text, flags=re.I)
    text = text.replace("’", "'")
    if include_numbers:
        # "twenty millimetres" is a size like "20 mm" (Session 16); its value stays local behind a placeholder.
        # Session 22: fractions in words ("half a millimetre") too, in the same order DataDesk resolves them.
        text = vocabulary.substitute_numbers(text)
    tokens = apart(text).split()[:100]
    skip = 0
    for index, raw in enumerate(tokens):
        if skip:
            skip -= 1
            continue
        core = raw.strip(".,;:!?()\"'")
        lower = core.lower()
        term, length = _term(tokens, index, mask)
        if term:
            out.append(term)
            skip, opening = length - 1, False
            continue
        first, opening = opening, bool(re.search(r"[.!?:]$", raw))
        # masking-v3: a word added in Session 27 that is written like a name inside a sentence stays hidden.
        named = not first and core[:1].isupper() and not core.isupper() and lower in vocabulary.ADDED
        unit = re.fullmatch(r"(\d+(?:\.\d+)?)(mm|cm|in)", lower)
        plural = re.fullmatch(r"(\d{1,3}(?:\.\d+)?)'?s", lower)       # "what about the 17s?": sizes, not a product code
        if not include_numbers and (unit or NUMBER.fullmatch(core)):
            out.append("number")
        elif unit:
            numbers[f"<N{len(numbers) + 1}>"] = unit[1]
            out += [f"<N{len(numbers)}>", unit[2]]
        elif plural and plural[1] not in mask.revealed:
            if include_numbers:
                numbers[f"<N{len(numbers) + 1}>"] = plural[1]
                out += [f"<N{len(numbers)}>", "ones"]
            else:
                out += ["number", "ones"]
        elif NUMBER.match(core):
            numbers[f"<N{len(numbers) + 1}>"] = core
            out.append(f"<N{len(numbers)}>")
        elif lower in mask.revealed:
            out.append(core)        # an allowed value of a shared configured field, e.g. "M12" or "A4-80" (D-76)
        elif lower.endswith("s") and re.search(r"\d", lower) and lower[:-1] in mask.revealed:
            out.append(core[:-1])   # Session 27: "any N70s" names the shared grade N70, not a product code
        elif IDENTIFIER.fullmatch(core):
            out.append(mask.handle(core))
        elif lower in mask.hidden or lower.rstrip("s") in mask.hidden:
            out.append("·")
        elif named:
            out.append("·")
        elif lower in VOCAB or lower.replace("'", "") in VOCAB or lower == "x":
            out.append(lower)
        elif lower.endswith("'s") and lower[:-2] in VOCAB and (first or not core[:1].isupper()):
            out.append(lower)       # Session 27.1: "shaft's 15, housing's 35"
        elif (lower in vocabulary.CLASSIFICATION_WORDS or lower.rstrip("s") in vocabulary.CLASSIFICATION_WORDS) \
                and "classification" in mask.share:
            out.append(lower)
        elif lower in vocabulary.MATERIAL_WORDS and "grade" in mask.share:
            out.append(lower)
        elif (core[:1].islower() or core.lower() in vocabulary.SHORTHAND) and (fixed := vocabulary.repair(lower)) \
                and fixed not in mask.hidden:
            # masking-v2: an obvious misspelling of a listed word is sent as that listed word.
            out.append(fixed)
        else:
            out.append("·")
    return " ".join(out), numbers
