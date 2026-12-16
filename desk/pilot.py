"""Fictional catalogue for the synthetic browser pilot. Every value here is invented."""
from . import services

WORKSPACE = "Synthetic pilot workshop"
ROLES = ("operator", "reviewer", "publisher", "steward")
NOTE = "Fictional pilot record"
RODS = (
    ("PILOT-ROD-016", "16", "24", "4", "P-7", "DRW-PILOT-116"),
    ("PILOT-ROD-018", "18", "26", "4", "P-7", "DRW-PILOT-118"),
    ("PILOT-ROD-020", "20", "28", "4.5", "P-9", "DRW-PILOT-120"),
    ("PILOT-ROD-025", "25", "33", "5", "P-9", "DRW-PILOT-125"),
    ("PILOT-ROD-040", "40", "50", "6", "H-2", "DRW-PILOT-140"),
)
GASKETS = (
    ("PILOT-GK-012", "12", "G-9", "10", "SUP-PILOT-012"),
    ("PILOT-GK-019", "19", "G-9", "8", "SUP-PILOT-019"),
    ("PILOT-GK-020", "20", "G-4", "12", "SUP-PILOT-020"),
    ("PILOT-GK-032", "32", "G-4", "6", "SUP-PILOT-032"),
)


def seed(workspace, users):
    """Create independently approved fictional references plus one open draft. Idempotent per identifier."""
    from .models import Item
    operator, reviewer = users["operator"], users["reviewer"]
    created = 0
    records = [(mid, "rod", {"classification": "Seal", "grade": grade, "nominal_mm": nominal, "outer_mm": outer,
                             "width_mm": width, "drawing": drawing, "drawing_rev": "A", "notes": NOTE})
               for mid, nominal, outer, width, grade, drawing in RODS]
    records += [(mid, "gasket", {"classification": "Gasket", "grade": grade, "nominal_mm": nominal, "pack": pack,
                                 "supplier": supplier, "notes": NOTE})
                for mid, nominal, grade, pack, supplier in GASKETS]
    for material_id, family, facts in records:
        if Item.objects.filter(workspace=workspace, material_id=material_id).exists():
            continue
        item = services.create(operator, workspace.pk, material_id, family)
        revision = services.save(operator, workspace.pk, item.pk, item.number, facts, True)
        services.submit(operator, workspace.pk, item.pk, revision.number, _existing_catalogue=True)
        services.review(reviewer, workspace.pk, item.pk, revision.number, True)
        created += 1
    if not Item.objects.filter(workspace=workspace, material_id="PILOT-ROD-DRAFT").exists():
        item = services.create(operator, workspace.pk, "PILOT-ROD-DRAFT", "rod")
        services.save(operator, workspace.pk, item.pk, item.number,
                      {"classification": "Seal", "grade": "P-7", "nominal_mm": "22"}, False)
        created += 1
    return created
