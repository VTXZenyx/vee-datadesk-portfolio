"""Deterministic fictional catalogue generator for demonstrations and search evaluation.

Records follow the synthetic-v1 contract and the same invariants as the services: append-only
revisions, approvals by a different user than the author, provenance on every fact, issues
computed by services.assess. Rows are bulk inserted because tens of thousands of service calls
would add minutes without exercising anything new.

The returned manifest labels what the evaluation needs: every record's visible facts and state,
and the pairs that are intentional duplicates (identical technical facts, distinct identifiers).
All values are invented. Restricted canaries are planted in notes and cost of some records.
"""
import random
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

from . import services
from .models import Approval, Audit, Item, Revision

NOMINALS = ["6", "8", "10", "12", "14", "16", "18", "20", "22", "25", "28", "30", "32", "35", "36", "40", "45",
            "50", "55", "56", "60", "63", "70", "75", "80", "90", "100", "110", "125", "140", "160", "180", "200"]
ROD_CLASSES = ["Rod seal", "Piston seal", "Wiper", "Buffer seal"]
ROD_GRADES = ["P-7", "P-9", "Q-2", "Q-5", "H-1", "H-3"]
GASKET_CLASSES = ["Flat gasket", "Ring gasket", "Spiral wound gasket"]
GASKET_GRADES = ["G-1", "G-4", "G-9", "G-12"]
SECTIONS = ["4", "5", "6", "7.5", "8", "10"]
WIDTHS = ["3.2", "4", "4.2", "5", "6.3", "8", "10"]
PACKS = ["1", "5", "10", "25", "50", "100"]
NOTE_CANARY = "CANARY-GEN-NOTE-5513"
COST_CANARY = "987654.32"


@dataclass
class Manifest:
    seed: int
    records: list = field(default_factory=list)      # dicts: id, material_id, family, status, facts, released
    duplicates: list = field(default_factory=list)   # (original material_id, duplicate material_id)


def _identifier(rng, family, n):
    style = rng.random()
    if style < 0.15:
        return f"{n:08d}"                                   # leading-zero numeric text
    if style < 0.20:
        return f"Δ-{'GK' if family == 'gasket' else 'RS'}-{n:07d}"  # Unicode prefix
    return f"{'GK' if family == 'gasket' else 'RS'}-{n:06d}"


def _facts(rng, family, n):
    nominal = rng.choice(NOMINALS)
    precise = nominal if rng.random() < 0.6 else f"{nominal}.000"
    facts = {"nominal_mm": precise}
    if family == "rod":
        facts.update(classification=rng.choice(ROD_CLASSES), grade=rng.choice(ROD_GRADES),
                     outer_mm=str(Decimal(nominal) + Decimal(rng.choice(SECTIONS)) * 2),
                     width_mm=rng.choice(WIDTHS), drawing=f"DRW-{n:05d}", drawing_rev=rng.choice("ABCD"))
    else:
        facts.update(classification=rng.choice(GASKET_CLASSES), grade=rng.choice(GASKET_GRADES),
                     supplier=f"SUP-{rng.randint(1, 40):03d}", pack=rng.choice(PACKS))
    if n % 50 == 0:
        facts["notes"] = NOTE_CANARY
    if n % 70 == 0:
        facts["cost"] = COST_CANARY
    return facts


def _evidence(facts, actor, seed, verified):
    return {k: {"source": "synthetic generator", "seed": seed, "actor": actor.pk,
                "verified_by": actor.pk if verified else None} for k in facts}


def _plan(rng, count):
    """Assign a lifecycle to each record; about 3% of approved records get a labelled duplicate."""
    plan = []
    n = 0
    while len(plan) < count:
        n += 1
        family = "gasket" if rng.random() < 0.3 else "rod"
        roll = rng.random()
        state = ("approved" if roll < 0.70 else "approved+draft" if roll < 0.80 else "draft" if roll < 0.88
                 else "review" if roll < 0.92 else "returned" if roll < 0.95 else "historical")
        plan.append({"n": n, "family": family, "state": state, "facts": _facts(rng, family, n)})
        if state == "approved" and rng.random() < 0.03 and len(plan) < count:
            n += 1
            plan.append({"n": n, "family": family, "state": "approved", "facts": dict(plan[-1]["facts"]),
                         "duplicate_of": len(plan) - 1})
    return plan


@transaction.atomic
def generate(workspace, author, reviewer, count, seed=42):
    """Insert `count` fictional records into `workspace`. Returns a Manifest."""
    if author.pk == reviewer.pk:
        raise ValueError("The author and reviewer must be different users.")
    rng = random.Random(seed)
    plan = _plan(rng, count)
    manifest = Manifest(seed=seed)
    used = set(Item.objects.filter(workspace=workspace).values_list("material_id", flat=True))
    items, heads = [], []
    for entry in plan:
        material_id = _identifier(rng, entry["family"], entry["n"] + seed * 100000)
        while material_id in used:
            material_id += "-B"
        used.add(material_id)
        state = entry["state"]
        status = {"approved+draft": "draft"}.get(state, state.split("+")[0])
        facts = dict(entry["facts"])
        if state == "historical":
            for name in rng.sample(list(services.FAMILY_FIELDS[entry["family"]]), 1):
                facts[name] = rng.choice(["", "?"])
        if state == "draft" and entry["family"] == "rod" and rng.random() < 0.3:
            facts["outer_mm"] = facts["nominal_mm"]          # contradictory: must block submission
        revisions = 2 if state == "approved+draft" else 1
        items.append(Item(workspace=workspace, material_id=material_id, family=entry["family"],
                          number=revisions, status=status))
        heads.append((entry, facts, revisions))
    Item.objects.bulk_create(items, batch_size=1000)
    revision_rows, approvals, events = [], [], []
    for item, (entry, facts, revisions) in zip(items, heads):
        verified = item.status != "historical"
        released_facts = entry["facts"]
        for number in range(1, revisions + 1):
            current = released_facts if number < revisions or entry["state"] != "approved+draft" else {
                **released_facts, "grade": released_facts["grade"] + "R"}
            if item.status == "historical":
                current = facts
            elif number == revisions and entry["state"] != "approved+draft":
                current = facts
            revision_rows.append(Revision(
                item=item, number=number, schema_version=services.SCHEMA, actor=author, facts=current,
                evidence=_evidence(current, author, seed, verified), verified=verified,
                nominal_mm=Decimal(current["nominal_mm"]) if current.get("nominal_mm") not in ("", "?") else None,
                issues=services._issues(item.family, current, verified)))
    Revision.objects.bulk_create(revision_rows, batch_size=1000)
    by_key = {(r.item_id, r.number): r for r in revision_rows}
    for item, (entry, facts, revisions) in zip(items, heads):
        released = None
        if entry["state"] in ("approved", "approved+draft"):
            released = by_key[(item.pk, 1)]
            approvals.append(Approval(revision=released, reviewer=reviewer, schema_version=services.SCHEMA,
                                      profile_version=services.PROFILE))
        kinds = ["imported"] if item.status == "historical" else ["created", "saved"]
        if entry["state"] in ("approved", "approved+draft", "review", "returned"):
            kinds += ["submitted"]
        for kind in kinds:
            events.append(Audit(item=item, actor=author, number=1, kind=kind))
        if released is not None:
            events.append(Audit(item=item, actor=reviewer, number=1, kind="approved"))
        if revisions == 2:
            events.append(Audit(item=item, actor=author, number=2, kind="saved"))
        if item.status == "returned":
            events.append(Audit(item=item, actor=reviewer, number=1, kind="returned", note="Synthetic return",
                                correction=services.CORRECTIONS[1]))
        manifest.records.append({
            "id": item.pk, "material_id": item.material_id, "family": item.family, "status": item.status,
            "facts": by_key[(item.pk, revisions)].facts, "released": released.facts if released else None,
            "released_number": 1 if released else None,
        })
    Approval.objects.bulk_create(approvals, batch_size=1000)
    Audit.objects.bulk_create(events, batch_size=1000)
    for index, entry in enumerate(plan):
        if "duplicate_of" in entry:
            manifest.duplicates.append((manifest.records[entry["duplicate_of"]]["material_id"],
                                        manifest.records[index]["material_id"]))
    return manifest
