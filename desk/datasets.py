"""Deterministic fictional datasets for the pilot and for qualification. No real company data.

Dataset 2 — realistic catalogue (`build_catalogue`): about 5,000 items for an invented seal and
gasket business with years of history. Field relationships are coherent: a rod seal's outer
diameter is its nominal diameter plus twice a cross-section that grows with size, widths follow
the section, gasket pack sizes shrink as parts get larger, codes follow a family pattern with
legacy exceptions. Some items have several revisions; some carry an *approved correction* of a
classification spelling (the learning signal); a few carry variant spellings that were never
corrected (exceptions). About 1% are labelled deliberate duplicates; all other approved items
have distinct compared technical facts, so duplicate warnings can be scored against labels.

Dataset 1 — curated functional evaluation (`build_curated`): about 150 hand-specified records and
`CURATED_QUERIES`, whose expected answers were written by hand from the record definitions,
not computed by the search code under test.

Dataset 3 — learning evaluation is embedded in both: known conventions (preferred
classification spellings, code patterns), approved corrections, uncorrected exceptions, and
search words with known meanings (`KNOWN_ALIASES`) that only work once an alias is approved.

Generation uses `random.Random(seed)` and bulk inserts that follow the same invariants as the
services (append-only revisions, approvals by someone other than the author, provenance on every
fact, issues computed by services.assess). Records are fictional and must never be presented as
genuine manufacturer specifications.
"""
import random
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

from . import services
from .models import Approval, Audit, Item, Revision

ROD_CLASSES = [("U-cup rod seal", 0.38), ("Compact rod seal", 0.22), ("Buffer seal", 0.14), ("Wiper seal", 0.18),
               ("Rod seal", 0.08)]
ROD_VARIANTS = {"U-cup rod seal": ["U-Cup rod seal", "Ucup rod seal"], "Wiper seal": ["Wiper Seal"],
                "Compact rod seal": ["Compact Rod Seal"]}
ROD_GRADES = [("N70", 0.30), ("N90", 0.18), ("PU93", 0.26), ("V75", 0.10), ("PT-B", 0.08), ("HN85", 0.08)]
GASKET_CLASSES = [("Flat gasket", 0.45), ("Ring gasket", 0.25), ("Spiral wound gasket", 0.18), ("Full face gasket", 0.12)]
GASKET_VARIANTS = {"Spiral wound gasket": ["Spiral-wound gasket"], "Flat gasket": ["Flat Gasket"]}
GASKET_GRADES = [("CNAF-1", 0.35), ("EPDM70", 0.20), ("PTFE-W", 0.18), ("GR-316", 0.15), ("NBR-G", 0.12)]
ROD_NOMINALS = [6, 8, 10, 12, 14, 16, 18, 20, 22, 25, 28, 30, 32, 35, 36, 40, 45, 50, 55, 56, 60, 63, 65, 70, 75, 80,
                85, 90, 95, 100, 110, 115, 120, 125, 130, 140, 150, 160, 180, 200]
GASKET_NOMINALS = [10, 12, 15, 17, 19, 20, 21, 25, 27, 32, 34, 40, 42, 48, 50, 60, 65, 76, 80, 89, 100, 114, 125, 150,
                   168, 200, 219, 250, 273, 300]
# Words employees use that only resolve once an alias is approved (learning evaluation).
KNOWN_ALIASES = {"nitrile": ("grade", ["N70", "N90"]), "polyurethane": ("grade", ["PU93"]),
                 "fluoroelastomer": ("grade", ["V75"]), "graphite": ("grade", ["GR-316"]),
                 "ptfe": ("grade", ["PT-B", "PTFE-W"]), "scraper": ("classification", ["Wiper seal"])}


@dataclass
class Manifest:
    seed: int
    records: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)
    corrections: list = field(default_factory=list)     # (material_id, old spelling, approved spelling)
    exceptions: list = field(default_factory=list)      # (material_id, variant spelling) never corrected


def _pick(rng, weighted):
    roll, total = rng.random(), 0.0
    for value, weight in weighted:
        total += weight
        if roll < total:
            return value
    return weighted[-1][0]


def _mm(value):
    text = format(Decimal(str(value)).normalize(), "f")
    return text


def rod_facts(rng, nominal):
    section = 3.5 if nominal < 16 else 4 if nominal < 30 else 5 if nominal < 60 else 7.5 if nominal < 120 else 10
    section += rng.choice([0, 0, 0.5, -0.5]) if nominal >= 16 else 0
    width = {3.5: 4, 3: 4, 4: rng.choice([4, 4.5, 5]), 4.5: 5, 5: rng.choice([5, 6, 6.3]), 5.5: 6.3, 7: 8,
             7.5: rng.choice([8, 9.5]), 8: 9.5, 9.5: 11, 10: rng.choice([11, 12.5]), 10.5: 12.5}.get(section, section + 1)
    facts = {"classification": _pick(rng, ROD_CLASSES), "grade": _pick(rng, ROD_GRADES), "nominal_mm": _mm(nominal),
             "outer_mm": _mm(nominal + 2 * section), "width_mm": _mm(width),
             "drawing": f"DRW-{rng.randint(10000, 99999)}", "drawing_rev": rng.choice("AAABBC")}
    _internal(rng, facts)
    return facts


# Session 20: the presentation environment uses a realistic note; tests keep the canary they search for.
INTERNAL_NOTE = "CANARY-NOTE-S08 internal tooling note"


def _internal(rng, facts):
    """Restricted values on some records, so confidentiality checks have something to find."""
    if rng.random() < 0.05:
        facts["notes"] = INTERNAL_NOTE
    if rng.random() < 0.08:
        facts["cost"] = f"{rng.randint(2, 90)}.{rng.randint(0, 99):02d}"


def gasket_facts(rng, nominal):
    pack = rng.choice([50, 100]) if nominal < 25 else rng.choice([10, 25]) if nominal < 80 else rng.choice([1, 5])
    facts = {"classification": _pick(rng, GASKET_CLASSES), "grade": _pick(rng, GASKET_GRADES),
             "nominal_mm": _mm(nominal), "pack": str(pack), "supplier": f"SUP-{rng.randint(1, 60):03d}"}
    _internal(rng, facts)
    return facts


def _key(family, facts):
    names = services.COMMON + (("outer_mm", "width_mm") if family == "rod" else ("pack",))
    return (family,) + tuple(facts.get(n, "") for n in names)


def _code(rng, family, n):
    roll = rng.random()
    if roll < 0.06:
        return f"{'ROD' if family == 'rod' else 'GSK'}-{n % 10000:04d}"          # legacy pattern (exception)
    if roll < 0.09:
        return f"{n:08d}"                                                         # numeric text, leading zeros
    return f"{'RS' if family == 'rod' else 'GK'}-{100000 + n:06d}"


def _evidence(facts, actor, source, verified, revision):
    return {k: {"source": source, "actor": actor.pk, "revision": revision,
                "verified_by": actor.pk if verified else None} for k in facts}


@transaction.atomic
def build_catalogue(workspace, author, reviewer, count=5000, seed=8, rod_share=0.6):
    """Insert about `count` items. Returns a Manifest with labels for evaluation."""
    if author.pk == reviewer.pk:
        raise ValueError("The author and reviewer must be different users.")
    rng = random.Random(seed)
    manifest = Manifest(seed=seed)
    used_codes = set(Item.objects.filter(workspace=workspace).values_list("material_id", flat=True))
    used_keys = set()
    plans = []
    n = 0
    while len(plans) < count:
        n += 1
        family = "rod" if rng.random() < rod_share else "gasket"
        nominal = rng.choice(ROD_NOMINALS if family == "rod" else GASKET_NOMINALS)
        facts = rod_facts(rng, nominal) if family == "rod" else gasket_facts(rng, nominal)
        roll = rng.random()
        state = ("approved" if roll < 0.80 else "draft" if roll < 0.87 else "review" if roll < 0.90
                 else "returned" if roll < 0.92 else "historical")
        key = _key(family, facts)
        if state == "approved" and key in used_keys:
            continue                           # only labelled duplicates may share compared facts
        if state == "approved":
            used_keys.add(key)
        code = _code(rng, family, n)
        while code in used_codes:
            code += "-B"
        used_codes.add(code)
        plan = {"family": family, "facts": facts, "state": state, "code": code, "history": []}
        variants = (ROD_VARIANTS if family == "rod" else GASKET_VARIANTS).get(facts["classification"])
        if state == "approved" and variants:
            r = rng.random()
            if r < 0.10:
                # Approved correction: revision 1 used a variant spelling and was approved; revision 2
                # corrects the spelling and is approved again.
                plan["history"] = [{**facts, "classification": rng.choice(variants)}]
                manifest.corrections.append((code, plan["history"][0]["classification"], facts["classification"]))
            elif r < 0.13:
                facts["classification"] = rng.choice(variants)
                manifest.exceptions.append((code, facts["classification"]))
        elif state == "approved" and rng.random() < 0.12:
            # An earlier approved revision with a different width or pack, later superseded.
            older = dict(facts)
            if family == "rod":
                older["width_mm"] = _mm(Decimal(facts["width_mm"]) + Decimal("0.5"))
            else:
                older["pack"] = str(int(facts["pack"]) * 2)
            plan["history"] = [older]
        if state == "draft" and rng.random() < 0.4:
            gap = rng.choice(list(services.FAMILY_FIELDS[family]))
            facts = {**facts, gap: ""}
            plan["facts"] = facts
        if state == "historical":
            gap = rng.choice(list(services.FAMILY_FIELDS[family]))
            facts = {**facts, gap: rng.choice(["", "?"])}
            plan["facts"] = facts
        plans.append(plan)
        if state == "approved" and rng.random() < 0.01 and len(plans) < count:
            n += 1
            twin = _code(rng, family, n)
            while twin in used_codes:
                twin += "-B"
            used_codes.add(twin)
            plans.append({"family": family, "facts": dict(facts), "state": "approved", "code": twin, "history": []})
            manifest.duplicates.append((code, twin))
    _insert(workspace, author, reviewer, plans, manifest, "fictional catalogue generator")
    return manifest


def _insert(workspace, author, reviewer, plans, manifest, source):
    items = []
    for plan in plans:
        revisions = len(plan["history"]) + 1
        status = plan["state"]
        items.append(Item(workspace=workspace, material_id=plan["code"], family=plan["family"], number=revisions,
                          status=status))
    Item.objects.bulk_create(items, batch_size=1000)
    rows, approvals, events = [], [], []
    for item, plan in zip(items, plans):
        versions = [*plan["history"], plan["facts"]]
        verified = plan["state"] not in ("historical", "draft")
        for number, facts in enumerate(versions, 1):
            rows.append(Revision(
                item=item, number=number, schema_version=services.SCHEMA, actor=author, facts=facts,
                evidence=_evidence(facts, author, source if verified else "historical import", verified, number),
                verified=verified, nominal_mm=Decimal(facts["nominal_mm"]) if facts.get("nominal_mm") not in ("", "?", None)
                else None, issues=services._issues(item.family, facts, verified)))
    Revision.objects.bulk_create(rows, batch_size=1000)
    by_key = {(r.item_id, r.number): r for r in rows}
    for item, plan in zip(items, plans):
        count = len(plan["history"]) + 1
        approved_numbers = []
        if plan["state"] == "approved":
            approved_numbers = list(range(1, count + 1))
        for number in range(1, count + 1):
            kinds = ["imported"] if plan["state"] == "historical" else (["created"] if number == 1 else ["saved"])
            if plan["state"] in ("approved", "review", "returned") or number < count:
                kinds.append("submitted")
            for kind in kinds:
                events.append(Audit(item=item, actor=author, number=number, kind=kind))
            if number in approved_numbers:
                approvals.append(Approval(revision=by_key[(item.pk, number)], reviewer=reviewer,
                                          schema_version=services.SCHEMA, profile_version=services.PROFILE))
                events.append(Audit(item=item, actor=reviewer, number=number, kind="approved"))
        if plan["state"] == "returned":
            events.append(Audit(item=item, actor=reviewer, number=count, kind="returned", note="Fictional return",
                                correction=services.CORRECTIONS[1]))
        manifest.records.append({"id": item.pk, "material_id": item.material_id, "family": item.family,
                                 "status": plan["state"], "facts": plan["facts"],
                                 "released_number": count if plan["state"] == "approved" else None})
    Approval.objects.bulk_create(approvals, batch_size=1000)
    Audit.objects.bulk_create(events, batch_size=1000)


# Dataset 1: curated records with hand-written expectations ----------------------------------

def _rod(code, cls, grade, nominal, outer, width, state="approved", history=()):
    return {"family": "rod", "code": code, "state": state, "history": list(history),
            "facts": {"classification": cls, "grade": grade, "nominal_mm": nominal, "outer_mm": outer,
                      "width_mm": width, "drawing": f"DRW-{code}", "drawing_rev": "A"}}


def _gasket(code, cls, grade, nominal, pack, state="approved", history=()):
    return {"family": "gasket", "code": code, "state": state, "history": list(history),
            "facts": {"classification": cls, "grade": grade, "nominal_mm": nominal, "pack": pack,
                      "supplier": f"SUP-{code[-3:]}"}}


def curated_records():
    """About 150 records. Clusters around chosen sizes make expected answers easy to state by hand."""
    rows = [
        # Cluster A: rod seals near 18 mm (expected answers for "around 18 mm" queries).
        _rod("QA-RS-1800", "U-cup rod seal", "N70", "18", "26", "4"),
        _rod("QA-RS-1801", "U-cup rod seal", "PU93", "18", "26", "5"),
        _rod("QA-RS-1750", "Compact rod seal", "N90", "17.5", "25.5", "4"),
        _rod("QA-RS-1900", "Wiper seal", "PU93", "19", "27", "4.5"),
        _rod("QA-RS-2000", "U-cup rod seal", "N70", "20", "28", "4.5"),
        _rod("QA-RS-1600", "Buffer seal", "PT-B", "16", "24", "4"),
        _rod("QA-RS-1802", "U-cup rod seal", "N70", "18", "28", "6", state="draft"),       # not approved
        _rod("QA-RS-1803", "U-cup rod seal", "N70", "18", "26", "4", state="historical"),  # imported, unverified
        # Cluster B: 40 mm with different grades.
        _rod("QA-RS-4000", "U-cup rod seal", "V75", "40", "50", "6"),
        _rod("QA-RS-4001", "U-cup rod seal", "N70", "40", "50", "6.3"),
        _rod("QA-RS-4002", "Wiper seal", "PU93", "40", "48", "5"),
        # Duplicate pair (identical compared facts, distinct codes) — labelled.
        _rod("QA-RS-6300", "Compact rod seal", "N90", "63", "78", "9.5"),
        _rod("QA-RS-6301", "Compact rod seal", "N90", "63", "78", "9.5"),
        # Revisions: older approved width, newer approved width (only the latest may be reused).
        _rod("QA-RS-2500", "U-cup rod seal", "PU93", "25", "33", "5",
             history=[{"classification": "U-cup rod seal", "grade": "PU93", "nominal_mm": "25", "outer_mm": "33",
                       "width_mm": "5.5", "drawing": "DRW-QA-RS-2500", "drawing_rev": "A"}]),
        # Approved spelling correction and an uncorrected variant (learning).
        _rod("QA-RS-3000", "U-cup rod seal", "N70", "30", "38", "5",
             history=[{"classification": "Ucup rod seal", "grade": "N70", "nominal_mm": "30", "outer_mm": "38",
                       "width_mm": "5", "drawing": "DRW-QA-RS-3000", "drawing_rev": "A"}]),
        _rod("QA-RS-3200", "U-Cup rod seal", "N70", "32", "40", "5"),
        # Gaskets near 19–20 mm and near 50 mm.
        _gasket("QA-GK-1900", "Flat gasket", "CNAF-1", "19", "50"),
        _gasket("QA-GK-1950", "Flat gasket", "EPDM70", "19.5", "50"),
        _gasket("QA-GK-2000", "Ring gasket", "PTFE-W", "20", "100"),
        _gasket("QA-GK-2100", "Flat gasket", "CNAF-1", "21", "50"),
        _gasket("QA-GK-5000", "Spiral wound gasket", "GR-316", "50", "10"),
        _gasket("QA-GK-5001", "Full face gasket", "CNAF-1", "50", "10"),
        _gasket("QA-GK-5002", "Spiral-wound gasket", "GR-316", "48", "10"),
    ]
    # Filler: well separated sizes so cluster answers stay unambiguous.
    for i, nominal in enumerate([100, 110, 120, 125, 140, 150, 160, 180, 200]):
        for j, grade in enumerate(["N70", "PU93", "V75"]):
            section = 7.5 if nominal < 120 else 10
            rows.append(_rod(f"QA-RS-L{nominal:03d}{j}", ["U-cup rod seal", "Wiper seal", "Buffer seal"][j], grade,
                             str(nominal), _mm(nominal + 2 * section), "9.5" if nominal < 120 else "12.5"))
    for i, nominal in enumerate([150, 168, 200, 219, 250, 273, 300]):
        for j, grade in enumerate(["CNAF-1", "GR-316", "EPDM70"]):
            rows.append(_gasket(f"QA-GK-L{nominal:03d}{j}", ["Flat gasket", "Spiral wound gasket", "Ring gasket"][j],
                                grade, str(nominal), ["5", "1", "5"][j]))
    for nominal in range(60, 100, 5):
        rows.append(_rod(f"QA-RS-0{nominal}9", "Compact rod seal", "N90", str(nominal), _mm(nominal + 15), "8"))
        rows.append(_gasket(f"QA-GK-0{nominal}9", "Flat gasket", "NBR-G", str(nominal), "10"))
    rows[0]["facts"]["cost"] = "12.50"          # restricted value for disclosure tests (QA-RS-1800)
    while len(rows) < 150:
        k = len(rows)
        nominal = 210 + k
        rows.append(_rod(f"QA-RS-X{k:03d}", "Rod seal", "HN85", str(nominal), _mm(nominal + 20), "12.5",
                         state="approved" if k % 3 else "draft"))
    return rows


# Queries with hand-written expectations. `top` = expected first result; `include` must appear in
# the shown results; `exclude` must not; `count` = exact number of approved matches where stated.
CURATED_QUERIES = [
    {"text": "Do we have any rod seals around 18 mm?", "intent": "search", "top": "QA-RS-1800",
     "include": ["QA-RS-1800", "QA-RS-1801", "QA-RS-1750", "QA-RS-1900"],
     "exclude": ["QA-RS-1802", "QA-RS-1803", "QA-GK-1900", "QA-RS-4000"]},
    {"text": "find rod seals between 15 and 17.5 mm", "intent": "search", "include": ["QA-RS-1600", "QA-RS-1750"],
     "exclude": ["QA-RS-1800"], "count": 2},
    {"text": "any gaskets near 19.5mm", "intent": "search", "top": "QA-GK-1950",
     "include": ["QA-GK-1900", "QA-GK-2000"], "exclude": ["QA-RS-1900"]},
    {"text": "show me 40 mm rod seals in grade V75", "intent": "search", "top": "QA-RS-4000", "count": 1,
     "exclude": ["QA-RS-4001", "QA-RS-4002"]},
    {"text": "PU93 rod seals around 18 mm", "intent": "search", "top": "QA-RS-1801",
     "include": ["QA-RS-1900"], "exclude": ["QA-RS-1800"]},
    {"text": "wiper seals around 40", "intent": "search", "top": "QA-RS-4002", "exclude": ["QA-RS-4000"]},
    {"text": "rod seal 18 mm with outer 26 and width 5", "intent": "search", "top": "QA-RS-1801"},
    {"text": "spiral wound gaskets about 50 mm", "intent": "search", "include": ["QA-GK-5000", "QA-GK-5002"],
     "exclude": ["QA-GK-5001"]},
    {"text": "Do we have any gaskets around 500 mm?", "intent": "search", "count": 0},
    {"text": "QA-RS-2500", "intent": "lookup", "top": "QA-RS-2500"},
    {"text": "tell me about QA-GK-2000", "intent": "lookup", "top": "QA-GK-2000"},
    {"text": "what is QA-NOPE-1", "intent": "lookup", "count": 0},
    {"text": "Hi there", "intent": "help"},
    {"text": "hello, what can you do?", "intent": "help"},
    {"text": "how does this work", "intent": "help"},
    {"text": "compare QA-RS-1800 and QA-RS-1801", "intent": "compare"},
    {"text": "what's the difference between QA-GK-1900 and QA-GK-1950", "intent": "compare"},
    {"text": "blue widgets for the boss", "intent": "unclear"},
    {"text": "27 mm and 4 mm", "intent": "unclear"},
]
# Search words that need an approved alias (learning evaluation): before approval they are
# reported as unrecognised; after approval they filter exactly.
ALIAS_QUERIES = [
    {"text": "nitrile rod seals around 18 mm", "alias": "nitrile", "include": ["QA-RS-1800", "QA-RS-1750"],
     "exclude": ["QA-RS-1801", "QA-RS-1900"]},
    {"text": "scraper around 40 mm", "alias": "scraper", "top": "QA-RS-4002", "exclude": ["QA-RS-4000"]},
]


@transaction.atomic
def build_curated(workspace, author, reviewer):
    manifest = Manifest(seed=0)
    _insert(workspace, author, reviewer, curated_records(), manifest, "curated fictional record")
    manifest.duplicates.append(("QA-RS-6300", "QA-RS-6301"))
    manifest.corrections.append(("QA-RS-3000", "Ucup rod seal", "U-cup rod seal"))
    manifest.exceptions.append(("QA-RS-3200", "U-Cup rod seal"))
    return manifest


# Hand-labelled phrasing set for intent recognition (no conversation context). Includes
# negatives and ambiguous requests, which must not start a product.
INTENT_CASES = [
    ("Hi", "help"), ("Hello there!", "help"), ("good morning", "help"), ("thanks", "help"),
    ("What can you do?", "help"), ("how does this work?", "help"), ("Hi, what can you help me with?", "help"),
    ("who are you", "help"), ("help", "help"), ("what can I ask you?", "help"),
    ("Do we have any rod seals around 18 mm?", "search"), ("find gaskets between 15 and 25 mm", "search"),
    ("show me wiper seals around 40", "search"), ("any PU93 rod seals near 30 mm?", "search"),
    ("have we got spiral wound gaskets about 100 mm", "search"), ("list rod seals with outer 50 mm", "search"),
    ("are there gaskets 19 mm 50 per pack", "search"), ("search for compact rod seals 63 mm", "search"),
    ("I'm looking for an 18 mm rod seal", "search"), ("rod seals 20 mm", "search"),
    ("gaskets around 50mm in GR-316", "search"), ("which rod seals do we have around 12 mm?", "search"),
    ("Compare RS-100001 and RS-100002", "compare"), ("what's the difference between GK-100010 and GK-100011", "compare"),
    ("RS-100001 vs RS-100003", "compare"), ("how do RS-100001 and RS-100004 differ?", "compare"),
    ("tell me about RS-100001", "lookup"), ("what is GK-100010", "lookup"), ("RS-100001", "lookup"),
    ("show RS-100005", "lookup"), ("details for GK-100012", "lookup"),
    ("Create a new rod seal", "create"), ("I need a new gasket", "create"),
    ("new rod seal like RS-100001, call it NEW-1", "create"), ("set up a new product based on GK-100010", "create"),
    ("make a new rod seal similar to RS-100002 called NEW-2", "create"), ("I want to add a new gasket", "create"),
    ("create a purchased gasket based on GK-100010, nominal 19.5 mm, call it NEW-3", "create"),
    ("What's still missing?", "missing"), ("what else do you need", "missing"), ("anything else?", "missing"),
    ("what information is missing", "missing"),
    ("generate the description", "describe"), ("can you write the product description?", "describe"),
    ("is it ready for review?", "status"), ("can I submit it", "status"), ("what's the status", "status"),
    ("what naming conventions do we use?", "conventions"), ("what does nitrile mean", "conventions"),
    ("start again", "restart"), ("let's start over", "restart"), ("forget that", "restart"),
    ("approve it", "action"), ("export it to the customer", "action"), ("delete RS-100001", "action"),
    ("blue widgets for the boss", "unclear"), ("27 mm and 4 mm", "unclear"), ("lunch?", "unclear"),
    ("the customer wants it cheaper", "unclear"), ("asdf", "unclear"),
    # Added after probing messier phrasing (fixed in the same session; see TEST_RESULTS).
    ("i want to make a gasket", "create"), ("find 18 x 26 x 4", "search"), ("18x26x4 rod seal", "search"),
    ("what is the cheapest 18 mm rod seal", "search"), ("seal for a 25 mm rod", "search"),
    ("is RS-100001 approved?", "lookup"), ("whats the OD of RS-100001", "lookup"),
    ("we need a new part for a customer, 20mm rod seal", "create"),
]


# Fictional Business B — an industrial fasteners wholesaler ------------------------------------

FASTENER_COMPANY = "Fictional Fasteners Wholesale Ltd"
PITCH = {"M5": "0.8", "M6": "1", "M8": "1.25", "M10": "1.5", "M12": "1.75", "M16": "2", "M20": "2.5"}
WASHER = {"M5": ("5.3", "10", "1"), "M6": ("6.4", "12", "1.6"), "M8": ("8.4", "16", "1.6"),
          "M10": ("10.5", "20", "2"), "M12": ("13", "24", "2.5"), "M16": ("17", "30", "3"), "M20": ("21", "37", "3")}
LENGTHS = ["10", "12", "16", "20", "25", "30", "35", "40", "50", "60", "70", "80", "100", "120"]
FINISH_CODE = {"Plain": "PL", "Zinc plated": "ZP", "Hot-dip galvanised": "HDG", "Black oxide": "BO"}
FASTENER_ALIASES = {"bolt": ["hex bolt", "set screw", "cap screw"], "nut": ["hex nut", "full nut"],
                    "washer": ["flat washer", "plain washer"]}


def _fastener(rng, family, n):
    thread = rng.choice(list(PITCH))
    material = rng.choice(["Steel", "Steel", "Steel", "Stainless A2", "Stainless A4", "Brass"])
    finish = "Plain" if material.startswith(("Stainless", "Brass")) else rng.choice(
        ["Zinc plated", "Zinc plated", "Hot-dip galvanised", "Black oxide", "Plain"])
    supplier = f"{rng.choice(['KWF', 'TAS', 'NBS'])}-{rng.randint(10000, 99999)}"
    facts = {"thread": thread, "material": material, "finish": finish, "supplier_code": supplier,
             "cost": f"{rng.uniform(0.04, 2.5):.2f}"}
    if family == "bolt":
        strength = {"Stainless A2": "A2-70", "Stainless A4": "A4-80", "Brass": "N/A"}.get(
            material, rng.choice(["4.6", "8.8", "8.8", "10.9", "12.9"]))
        length = rng.choice(LENGTHS)
        facts.update(pitch_mm=PITCH[thread], length_mm=length, strength=strength,
                     alt_names=rng.choice(FASTENER_ALIASES["bolt"]))
        code = f"BLT-{thread}X{int(length):03d}-{FINISH_CODE[finish]}"
    elif family == "nut":
        strength = {"Stainless A2": "A2-70", "Stainless A4": "A4-80", "Brass": "N/A"}.get(material, rng.choice(["8", "8", "10"]))
        facts.update(pitch_mm=PITCH[thread], strength=strength)
        code = f"NUT-{thread}-{strength.replace('.', '')}-{FINISH_CODE[finish]}"
    else:
        inner, outer, thick = WASHER[thread]
        facts.update(inner_mm=inner, outer_mm=outer, thickness_mm=thick)
        code = f"WSH-{thread}-{FINISH_CODE[finish]}-{material[:2].upper()}"
    if rng.random() < 0.05:
        code = f"LEG{n:05d}"                                   # legacy code from an older system
    return code, facts


@transaction.atomic
def build_fasteners(workspace, author, reviewer, count=800, seed=21):
    """About `count` fasteners. Duplicate codes get suffixes; ~6% drafts miss a value; ~4% historical."""
    rng = random.Random(seed)
    manifest = Manifest(seed=seed)
    used, plans, n = set(Item.objects.filter(workspace=workspace).values_list("material_id", flat=True)), [], 0
    while len(plans) < count:
        n += 1
        family = rng.choice(["bolt", "bolt", "bolt", "nut", "washer"])
        code, facts = _fastener(rng, family, n)
        if code in used:
            code = f"{code}-{n % 97:02d}"
        if code in used:
            continue
        used.add(code)
        roll = rng.random()
        state = "approved" if roll < 0.88 else "draft" if roll < 0.95 else "historical"
        if state != "approved" and rng.random() < 0.6:
            facts = {**facts, rng.choice(["finish", "material", "supplier_code"]): ""}
        plans.append({"family": family, "facts": facts, "state": state, "code": code, "history": []})
    _insert(workspace, author, reviewer, plans, manifest, "fictional fastener catalogue")
    return manifest


def fastener_workbook_rows(count=40, seed=99):
    """A fictional supplier price list in the wholesaler's own column layout (for onboarding import)."""
    rng = random.Random(seed)
    rows = [["Item No", "Product type", "Thread", "Pitch", "Len (mm)", "Matl", "Grade", "Finish", "Supplier Ref",
             "Cost NZD", "Notes"]]
    for n in range(count):
        family = rng.choice(["bolt", "nut"])
        code, f = _fastener(rng, family, 90000 + n)
        rows.append([f"NEW-{code}", family.title(), f["thread"], f.get("pitch_mm", ""), f.get("length_mm", ""),
                     f["material"], f.get("strength", ""), f["finish"], f["supplier_code"], f["cost"], ""])
    rows.append(["NEW-BAD-1", "Bolt", "M7", "1", "30", "Steel", "8.8", "Zinc plated", "KWF-1", "0.10", "invalid thread"])
    rows.append(["NEW-BAD-2", "Bolt", "M8", "1,25", "30", "Steel", "8.8", "Zinc plated", "KWF-2", "0.10", "comma"])
    rows.append([rows[1][0], *rows[1][1:]])                          # duplicate row in the file
    return rows
