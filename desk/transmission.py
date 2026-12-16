"""Fictional Business C uses the same configured schema and record services as any workspace."""
from . import families, services

COMPANY = "Fictional Bearings & Power Transmission Ltd"


def field(key, label, kind="decimal", *, choices=(), synonyms=(), access="public", required=True, depends_on=()):
    found = {"key": key, "label": label, "type": kind, "access": access, "required": required,
             "choices": list(choices), "synonyms": list(synonyms),
             "unit": "mm" if key.endswith("_mm") else ""}
    if depends_on:
        found["depends_on"] = list(depends_on)
    return found


BORE = field("bore_mm", "Bore (mm)", synonyms=("shaft size", "bore diameter", "shaft"))
OUTSIDE = field("outer_mm", "Outside diameter (mm)", synonyms=("outside", "outer diameter"), depends_on=("bore_mm",))
# Session 18 (D-75): a pulley's outside diameter follows from its tooth count and pitch, not its bore.
PULLEY_OUTSIDE = field("outer_mm", "Outside diameter (mm)", synonyms=("outside", "outer diameter"),
                       depends_on=("teeth", "pitch_mm"))
SUPPLIER = field("supplier_code", "Supplier reference", "text", synonyms=("supplier stock code", "supplier"),
                 access="internal")
TYPES = [
    {"key": "bearing", "label": "Bearing", "fields": [
        BORE, OUTSIDE, field("width_mm", "Overall width (mm)", synonyms=("race width", "width"),
                            depends_on=("bore_mm", "outer_mm")),
        field("bearing_type", "Bearing construction", "choice", choices=("Deep groove", "Angular contact"),
              synonyms=("construction",)),
        field("seal_type", "Closure", "choice", choices=("Open", "Rubber sealed", "Metal shielded"),
              synonyms=("shielding", "seal configuration")),
        field("clearance", "Clearance class", "choice", choices=("CN", "C3", "C4"), required=False), SUPPLIER,
    ], "description": "BRG {bore_mm}×{outer_mm}×{width_mm} {bearing_type} {seal_type}",
     "rules": [{"type": "greater_than", "field": "outer_mm", "than": "bore_mm"}]},
    {"key": "housing", "label": "Bearing housing", "fields": [
        field("seat_mm", "Seat diameter (mm)", synonyms=("seat", "insert size")),
        field("fixings", "Fixing holes", "integer", synonyms=("fixings", "mounting holes"), depends_on=("seat_mm",)),
        field("mount", "Mount style", "choice", choices=("Foot mount", "Flange mount")), SUPPLIER,
    ], "description": "HSG {mount} {seat_mm} mm {fixings} fixings"},
    {"key": "pulley", "label": "Pulley", "fields": [
        BORE, PULLEY_OUTSIDE, field("teeth", "Tooth count", "integer", synonyms=("teeth",)),
        field("pitch_mm", "Tooth pitch (mm)", synonyms=("tooth spacing",)), SUPPLIER,
    ], "description": "PLY {teeth}T {pitch_mm} mm pitch {bore_mm} mm bore",
     "rules": [{"type": "greater_than", "field": "outer_mm", "than": "bore_mm"}]},
]


def seed(workspace, employee, owner, count):
    """Seed intentionally comparable approved records and incomplete/conflicting drafts."""
    families.install(workspace, TYPES)
    plan = []
    for i, (bore, outer, width) in enumerate(((15, 35, 11), (17, 40, 12), (20, 47, 14), (25, 52, 15))):
        for seal in ("Open", "Rubber sealed", "Metal shielded"):
            suffix = {"Open": "O", "Rubber sealed": "R", "Metal shielded": "M"}[seal]
            code = f"BRG-{bore}-{suffix}"
            plan.append((code, "bearing", {"bore_mm": str(bore), "outer_mm": str(outer), "width_mm": str(width),
                         "bearing_type": "Deep groove", "seal_type": seal, "clearance": "CN",
                         "supplier_code": f"FIC-R{i}{suffix}"}, True))
    plan.extend([
        ("HSG-47-F2", "housing", {"seat_mm": "47", "fixings": "2", "mount": "Foot mount", "supplier_code": "FIC-H47"}, True),
        ("HSG-52-F4", "housing", {"seat_mm": "52", "fixings": "4", "mount": "Flange mount", "supplier_code": "FIC-H52"}, True),
        ("PLY-24-5-15", "pulley", {"bore_mm": "15", "outer_mm": "38.2", "teeth": "24", "pitch_mm": "5",
                                  "supplier_code": "FIC-P24"}, True),
        ("PLY-30-5-20", "pulley", {"bore_mm": "20", "outer_mm": "47.7", "teeth": "30", "pitch_mm": "5",
                                  "supplier_code": "FIC-P30"}, True),
        ("BRG-20-R-OLD", "bearing", dict(next(facts for code, _family, facts, _ok in plan if code == "BRG-20-R")), True),
        ("HSG-DRAFT-001", "housing", {"seat_mm": "47", "mount": "Foot mount"}, False),
        ("BRG-DRAFT-002", "bearing", {"bore_mm": "25", "outer_mm": "20", "width_mm": "14"}, False),
    ])
    for code, family, facts, approved in plan[:count]:
        item = services.create(employee, workspace, code, family)
        revision = services.save(employee, workspace, item.pk, item.number, facts, approved)
        if approved:
            services.submit(employee, workspace, item.pk, revision.number, _existing_catalogue=True)
            services.review(owner, workspace, item.pk, revision.number, approve=True)
    return min(count, len(plan))
