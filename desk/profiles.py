"""Session 23 (DD23/BR20, D-126): versioned, governed export profiles.

A profile is a named column layout (which fields, in which order, under which headings) for one audience and one
product family. It can only SELECT from the fields that audience may already receive: the audience projection is
the ceiling, and cost, notes, drawings and supplier identifiers can never be added to a customer profile (cost and
notes are excluded from every profile). The fixed products-v1 contract stays exactly as it was and remains the
default.

Lifecycle: draft (owner) -> active (approved by someone other than its author) -> retired. A change is a new
version; versions are immutable (database trigger). Every export records the exact profile version, and the
fields are re-checked against the current ceiling at export time: drift fails clearly instead of silently dropping
or adding a column. Profiles created on fictional data are fictional examples, never customer requirements.
"""
import re

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import families, services
from .contract import HEADERS, PUBLIC_DESCRIPTIONS, PUBLIC_FIELDS
from .models import ExportProfile

NEVER = {"cost", "notes"}
CUSTOMER_NEVER = {"cost", "notes", "drawing", "drawing_rev", "supplier", "supplier_code"}
KEY = re.compile(r"[a-z][a-z0-9-]{1,15}\Z")
UNSAFE_HEADING = re.compile(r"^[=+\-@\t\r]")


def ceiling(family, audience, family_version=None):
    """The fields a profile for this audience may use, in a stable order."""
    if family in services.FAMILIES:
        fields = list(PUBLIC_FIELDS) if audience == "customer" else [f for f in HEADERS if f not in NEVER]
    else:
        access = ("public",) if audience == "customer" else ("public", "internal")
        version = family_version if family_version is not None else families.current_version(family)
        fields = ["material_id", "family", *families.export_keys(family, access, version)]
    fields += list(PUBLIC_DESCRIPTIONS)
    if audience == "internal":
        fields.append("internal_description")
    banned = CUSTOMER_NEVER if audience == "customer" else NEVER
    return [f for f in dict.fromkeys(fields) if f not in banned]


def _manage(user, workspace):
    role = services.role_for(user, workspace)
    if "manage" not in services.caps_of(role):
        raise PermissionDenied()
    return role


def parse_columns(text):
    """'field | Heading' per line (the owner's form) -> [{"field", "heading"}]."""
    columns = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        field, _sep, heading = line.partition("|")
        columns.append({"field": field.strip(), "heading": heading.strip() or field.strip()})
    return columns


def choices(family, audience, start=None):
    """The permitted fields in words, for the owner's picker: ticked, ordered and headed as in the layout it starts from."""
    labels = {**services.TERMS, **families.labels(family), "material_id": "Product code", "family": "Product family", "short_description": "Short description",
              "customer_description": "Customer description", "internal_description": "Internal description"}
    chosen = {c["field"]: (n, c["heading"]) for n, c in enumerate(start.columns, 1)} if start else {}
    allowed = ceiling(family, audience)
    preset = [f for f in allowed if f not in ("family", "internal_description")]
    rows = []
    for field in sorted(allowed, key=lambda f: chosen.get(f, (99,))[0]):
        label = str(labels.get(field, field.replace("_", " ")))
        label = label[:1].upper() + label[1:]
        n, heading = chosen.get(field, (preset.index(field) + 1 if not start and field in preset else "", label))
        rows.append({"key": field, "label": label, "heading": heading, "pos": n, "on": field in chosen if start else field in preset,
                     "always": field == "material_id"})
    return rows


def picked_columns(data):
    """The ticked fields of the picker, in the order of their position numbers."""
    picked = []
    for key in data:
        if key.startswith("use_") or key == "heading_material_id":
            field = key.split("_", 1)[1]
            pos = data.get("pos_" + field, "")
            picked.append((int(pos) if pos.isdigit() else 99, len(picked), {"field": field, "heading": data.get("heading_" + field, "").strip()}))
    unique = {c["field"]: c for _p, _n, c in sorted(picked, key=lambda x: x[:2])}
    return list(unique.values())


def new_key(workspace, name):
    """A short stable key made from the layout's name; the owner never has to invent one."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-").lstrip("0123456789-")[:12].strip("-") or "layout"
    base = base if len(base) > 1 else base + "-1"
    taken = set(ExportProfile.objects.filter(workspace_id=workspace).values_list("key", flat=True))
    return next(k for k in (base, *(f"{base}-{n}" for n in range(2, 100))) if k not in taken)


def check(family, audience, columns, family_version=None):
    allowed = set(ceiling(family, audience, family_version))
    if not columns:
        raise ValidationError("List at least one column.")
    if len(columns) > 40:
        raise ValidationError("Use at most 40 columns.")
    fields = [c.get("field") for c in columns]
    headings = [str(c.get("heading", "")).strip() for c in columns]
    if "material_id" not in fields:
        raise ValidationError("A profile must include the product code (material_id).")
    if len(set(fields)) != len(fields):
        raise ValidationError("Each field can appear only once.")
    refused = [f for f in fields if f not in allowed]
    if refused:
        raise ValidationError(f"Not allowed for a {audience} workbook: {', '.join(map(str, refused))}. A profile can "
                              "only use fields this audience may already receive.")
    for heading in headings:
        if not heading or len(heading) > 60:
            raise ValidationError("Each heading needs 1 to 60 characters.")
        if UNSAFE_HEADING.match(heading):
            raise ValidationError("A heading cannot start with =, +, -, @ or a control character.")
    if len(set(h.casefold() for h in headings)) != len(headings):
        raise ValidationError("Headings must be different from each other.")
    return [{"field": f, "heading": h} for f, h in zip(fields, headings)]


@transaction.atomic
def create(user, workspace, key, name, audience, family, columns):
    _manage(user, workspace)
    key = (key or "").strip().lower()
    if not KEY.match(key):
        raise ValidationError("Use a short key: 2 to 16 lowercase letters, digits or hyphens, starting with a letter.")
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise ValidationError("Give the profile a name (up to 80 characters).")
    if audience not in ("customer", "internal"):
        raise ValidationError("Choose the customer or internal audience.")
    if family not in services.FAMILIES and family not in [k for k, _l in families.workspace_families(workspace)]:
        raise ValidationError("Choose a product family of this business.")
    checked = check(family, audience, columns)
    previous = ExportProfile.objects.filter(workspace_id=workspace, key=key).order_by("-version").first()
    if previous and (previous.audience, previous.family) != (audience, family):
        raise ValidationError("A new version keeps the same audience and family. Use a new key for another layout.")
    try:
        return ExportProfile.objects.create(workspace_id=workspace, key=key, version=(previous.version + 1) if previous
                                            else 1, name=name, audience=audience, family=family, columns=checked,
                                            created_by=user)
    except IntegrityError:
        raise ValidationError("Someone else just saved this profile. Reload and try again.") from None


@transaction.atomic
def activate(user, workspace, profile_id):
    """Approve a draft version. Needs approval permission and someone other than its author; the previously
    active version of the same key is retired in the same transaction."""
    role = services.role_for(user, workspace)
    if not services.caps_of(role) & {"approve", "manage"}:
        raise PermissionDenied()
    profile = ExportProfile.objects.select_for_update().filter(pk=profile_id, workspace_id=workspace).first()
    if profile is None:
        raise PermissionDenied()
    if profile.status != "draft":
        raise ValidationError("Only a draft version can be activated.")
    if profile.created_by_id == user.pk:
        raise PermissionDenied()
    check(profile.family, profile.audience, profile.columns)
    now = timezone.now()
    for current in ExportProfile.objects.select_for_update().filter(workspace_id=workspace, key=profile.key,
                                                                    status="active"):
        current.status, current.retired_at = "retired", now
        current.save(update_fields=["status", "retired_at"])
    profile.status, profile.activated_by, profile.activated_at = "active", user, now
    profile.save(update_fields=["status", "activated_by", "activated_at"])
    return profile


@transaction.atomic
def retire(user, workspace, profile_id):
    _manage(user, workspace)
    profile = ExportProfile.objects.select_for_update().filter(pk=profile_id, workspace_id=workspace).first()
    if profile is None:
        raise PermissionDenied()
    if profile.status == "retired":
        raise ValidationError("This version is already retired.")
    profile.status, profile.retired_at = "retired", timezone.now()
    profile.save(update_fields=["status", "retired_at"])
    return profile


def active_for(workspace, family, audience):
    return list(ExportProfile.objects.filter(workspace_id=workspace, family=family, audience=audience,
                                             status="active").order_by("name"))


def for_export(workspace, profile_id, family, audience, family_version):
    """The active profile to export with, re-checked against today's ceiling (drift fails clearly)."""
    profile = ExportProfile.objects.filter(pk=profile_id, workspace_id=workspace).first()
    if profile is None or profile.status != "active":
        raise ValidationError("That export profile is not active. Choose an active profile or the standard layout.")
    if (profile.family, profile.audience) != (family, audience):
        raise ValidationError("That export profile is for another family or audience.")
    try:
        check(family, audience, profile.columns, family_version)
    except ValidationError as exc:
        raise ValidationError(f"Export profile {profile.name} (version {profile.version}) no longer matches the fields "
                              f"this record may export: {' '.join(exc.messages)} Create a new version of the profile."
                              ) from None
    return profile


def preview(profile, row):
    return [{"heading": c["heading"], "value": row.get(c["field"], "")} for c in profile.columns]
