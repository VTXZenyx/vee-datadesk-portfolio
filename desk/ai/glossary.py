"""Short, general trade-term definitions for answers without an AI model (Session 17).

Written from the same well-established background as desk/ai/domain.py.
These are general explanations, never company facts or suitability advice; replies say so. Approved
company terms (Business knowledge) always take precedence.
"""
import re

ENTRIES = [
    (("c3", "c3 clearance"), "C3 is a bearing internal clearance class larger than normal (CN). It leaves room for "
     "expansion when a bearing runs warm or has a tight fit; C4 is larger again."),
    (("cn", "normal clearance"), "CN is normal bearing internal clearance, the default when no class is given."),
    (("c4",), "C4 is a bearing internal clearance class larger than C3, used for hotter running or tighter fits."),
    (("2rs", "rs", "rubber sealed"), "RS / 2RS means a bearing with a rubber seal on one / both sides: better at "
     "keeping dirt out and grease in than a metal shield, with a little more friction."),
    (("zz", "z", "metal shielded", "shielded"), "Z / ZZ means a metal shield on one / both sides of a bearing: low "
     "friction, less protection than a rubber seal."),
    (("deep groove",), "A deep groove ball bearing is the general-purpose bearing type, carrying mainly radial load "
     "with some axial load in both directions."),
    (("angular contact",), "An angular contact bearing also carries axial load in one direction; they are often used "
     "in pairs."),
    (("nbr", "nitrile", "buna"), "NBR (nitrile rubber) is a common general-purpose seal material with good resistance "
     "to mineral oils."),
    (("hnbr",), "HNBR is hydrogenated nitrile: like NBR but with better heat and wear resistance."),
    (("fkm", "viton"), "FKM is a fluoroelastomer (Viton is a trade name) used for higher temperatures and many "
     "chemicals."),
    (("epdm",), "EPDM is a rubber suited to water, steam and weathering, but not to mineral oils."),
    (("ptfe", "teflon"), "PTFE is a low-friction, chemically resistant plastic used in seals and gaskets."),
    (("pu", "polyurethane", "pu93"), "PU (polyurethane) is a tough, wear-resistant seal material common in hydraulic "
     "rod and piston seals; the number usually indicates hardness."),
    (("shore a", "shore"), "Shore A is a hardness scale for rubber; higher numbers are harder."),
    (("cnaf",), "CNAF is compressed non-asbestos fibre sheet, widely cut into flat gaskets."),
    (("eptfe",), "ePTFE is expanded PTFE sheet or tape, a soft, conformable gasket material."),
    (("full face",), "A full-face gasket covers the whole flange face, including the bolt holes."),
    (("ibc", "inner bolt circle"), "An IBC (inner bolt circle) gasket sits inside the bolts of a flange."),
    (("spiral wound",), "A spiral wound gasket winds a metal strip with a soft filler such as graphite or PTFE, for "
     "demanding joints."),
    (("u-cup", "u cup", "ucup"), "A U-cup (lip) seal has a U-shaped profile whose lips press against the surfaces "
     "it seals."),
    (("rod seal",), "A rod seal seals around a moving piston rod where it leaves a cylinder."),
    (("piston seal",), "A piston seal seals across the piston inside the cylinder bore."),
    (("wiper", "wiper seal", "scraper"), "A wiper (scraper) keeps dirt out of a cylinder as the rod retracts."),
    (("buffer seal",), "A buffer seal protects the main rod seal from pressure peaks."),
    (("o-ring", "o ring", "oring"), "An O-ring is a round-section ring seated in a groove and squeezed between parts."),
    (("pitch", "thread pitch"), "Thread pitch is the distance between threads in millimetres; coarse pitch is the "
     "default (for example 1.5 mm for M10)."),
    (("8.8", "10.9", "12.9", "property class"), "Property classes such as 8.8, 10.9 and 12.9 describe the strength "
     "of steel bolts; higher numbers are stronger."),
    (("a2", "a4", "a2-70", "a4-80"), "A2 and A4 are stainless steel fastener grades; A4 (marine grade) is more "
     "corrosion resistant. The number after the dash (70, 80) is the strength class."),
    (("zinc plated", "zinc"), "Zinc plating is a thin corrosion-protective coating for steel fasteners, for indoor "
     "or mild conditions."),
    (("hot-dip galvanised", "hot dip galvanised", "hdg", "galvanised", "galvanized"), "Hot-dip galvanising is a thick "
     "zinc coating for outdoor and harsher conditions."),
    (("black oxide",), "Black oxide is a thin black finish with limited corrosion protection, usually oiled."),
    (("bore",), "Bore is the inner diameter of a bearing or pulley, which fits the shaft."),
    # Session 18: fastener and housing styles employees ask about.
    (("set screw", "grub screw"), "A set screw is threaded along its whole length; a headless (grub) set screw "
     "presses its tip against a shaft to hold a part in place."),
    (("cap screw", "socket head cap screw", "socket cap"), "A cap screw usually means a socket head cap screw: a "
     "cylindrical head driven with a hex key, used where a spanner can't reach."),
    (("hex bolt", "hex head bolt"), "A hex bolt has a six-sided head for a spanner; a bolt often has an unthreaded "
     "shank, while a set screw is threaded all the way."),
    (("flange mount", "flanged housing"), "A flange-mount bearing housing bolts flat against a wall or frame."),
    (("foot mount", "pillow block", "plummer block"), "A foot-mount (pillow block) housing bolts down onto a base, "
     "holding the bearing above it."),
    (("sku", "material number", "part number"), "A material number (SKU, product code) identifies one product record "
     "exactly; it must be unique and is kept exactly as written."),
]
_TERMS = sorted(((t, text) for names, text in ENTRIES for t in names), key=lambda x: -len(x[0]))
LEAD = (r"(?:what(?:'s|’s|\s+is|\s+are)|whats|explain|define|meaning\s+of|difference\s+between|"
        r"tell\s+me\s+about|what\s+(?:does|do))\s+(?:an?\s+|the\s+)?")
QUESTION = re.compile(LEAD, re.I)


def lookup(text):
    """(term, definition) when the message asks what a known trade term means: the term must be the
    subject of the question ("what's a C3 clearance", "what does NBR mean", "explain ePTFE"), not a
    word inside a product search ("what is the cheapest 18 mm rod seal")."""
    lowered = text.lower()
    if not QUESTION.search(lowered):
        return None
    for term, definition in _TERMS:
        if re.search(LEAD + re.escape(term) + r"(?![\w-])", lowered):
            return term, definition
    return None


def terms(text):
    """Every glossary term named in a "difference between A and B" style question, in order."""
    lowered = text.lower()
    found, seen = [], set()
    for term, definition in _TERMS:
        match = re.search(r"(?<![\w-])" + re.escape(term) + r"(?![\w-])", lowered)
        if match and term not in seen and not any(match.start() < e and s < match.end() for s, e, _ in found):
            found.append((match.start(), match.end(), (term, definition)))
            seen.add(term)
    return [entry for _s, _e, entry in sorted(found)]


def compared(text):
    """[(term, definition), ...] when the message asks how two or more trade terms differ."""
    if not re.search(r"\b(?:difference|differ|versus|vs\.?|compare[ds]?|better|or|over|instead\s+of|rather\s+than)\b",
                     text, re.I):
        return []
    found = terms(text)
    return found if len(found) >= 2 else []


def answer(found):
    if isinstance(found, list):
        body = " ".join(dict.fromkeys(definition for _term, definition in found))
    else:
        body = found[1]
    return (f"General background (not company data): {body} Whether one suits a particular job depends on the "
            f"application and the manufacturer's data.")
