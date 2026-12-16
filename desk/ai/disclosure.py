"""Separate, default-deny disclosure profile and structured tool projection."""
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied

from .. import services
from ..contract import DIMENSION_FIELDS, REUSE_FIELDS, validate_cell
from ..models import ImportBatch, Item
from .providers import ProviderUnavailable, _valid_text

MANUAL = {"rod": ("drawing", "drawing_rev"), "gasket": ("supplier",)}
PHYSICAL = (*DIMENSION_FIELDS, "pack")
EXTERNAL_FIELDS = (*REUSE_FIELDS, *PHYSICAL)
TOOL_ARGUMENTS = {
    "search_products": "material_id",
    "get_product": "result_id",
    "get_family_schema": "family",
    "get_draft_issues": "target",
    "get_authorized_import_facts": "target",
    "compare_products": "result_ids",
    "get_approved_rules": "family",
}
INVALID = "The assistant returned an invalid response."
EVIDENCE = "The assistant could not verify the source of those suggestions."


@dataclass(frozen=True)
class DisclosureProfile:
    """Administrator-selected synthetic messages and immutable record revisions.

    `extracted` is the synthetic-database pilot mode. Any employee message may be processed, but
    only its locally extracted claims and a canonical restatement can reach the provider (see
    `extract.py`). Approved and imported records are eligible dynamically because every record in
    a designated synthetic database is fictional. It is never enabled for the demonstration or a
    customer database: settings only set DATADESK_AI_SYNTHETIC for a `datadesk_synthetic_*` name.
    """
    messages: frozenset[str]
    approved: frozenset[tuple[str, int]] = frozenset()
    imported: frozenset[tuple[str, int]] = frozenset()
    public_text: frozenset[tuple[str, str]] = frozenset()
    extracted: bool = False


EXTRACTED = DisclosureProfile(frozenset(), extracted=True)


def permits(profile, text):
    return profile.extracted or text in profile.messages


def profile_for(workspace):
    profiles = getattr(settings, "DATADESK_AI_DISCLOSURE", {})
    profile = profiles.get(workspace) if isinstance(profiles, dict) else None
    if profile is None and getattr(settings, "DATADESK_AI_SYNTHETIC", False) is True:
        return EXTRACTED
    if (type(profile) is not DisclosureProfile or type(profile.messages) is not frozenset
            or any(not _valid_text(text) or not 0 < len(text) <= 1000 for text in profile.messages)
            or not all(_valid_pins(pins) for pins in (profile.approved, profile.imported))
            or type(profile.public_text) is not frozenset or not all(
                type(pair) is tuple and len(pair) == 2 and pair[0] in REUSE_FIELDS
                and _valid_text(pair[1]) and 0 < len(pair[1]) <= 96 for pair in profile.public_text
            ) or profile.extracted is not False):
        raise ProviderUnavailable("This workspace is not enabled for structured assistant requests.")
    return profile


def _valid_pins(pins):
    if type(pins) is not frozenset:
        return False
    for pin in pins:
        if type(pin) is not tuple or len(pin) != 2:
            return False
        product, revision = pin
        if _uuid(product) is None or type(revision) is not int or revision <= 0:
            return False
    return True


def _uuid(value):
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def approved_record(ctx, profile, product_id, revision=None):
    product = _uuid(product_id)
    if product is None:
        return None
    item = Item.objects.filter(pk=product, workspace_id=ctx.workspace).first()
    head = services.latest_release(item) if item else None
    if head and profile.extracted and revision in (None, head.number):
        return head
    if (head and (product_id, head.number) in profile.approved and revision in (None, head.number)
            and all(pair in profile.public_text for pair in copied_values(ctx, head).items())):
        return head
    return None


def copied_values(ctx, revision):
    from .. import families
    allowed = services._fields(ctx.role, revision.item.family)
    return {field: revision.facts[field] for field in families.reuse_fields(revision.item.family)
            if field in allowed and revision.facts.get(field, "") not in services.EMPTY}


def required_fields(family):
    if family not in services.FAMILY_FIELDS:
        from .. import families
        return families.required(family)
    return (*services.COMMON, *services.FAMILY_FIELDS[family])


def family_schema(family):
    return {"family": family, "required": required_fields(family), "manual": MANUAL[family],
            "reusable": REUSE_FIELDS, "dimensions_unit": "mm"}


def require_current_scope(ctx):
    try:
        if services.role_for(ctx.user, ctx.workspace) == ctx.role:
            return
    except PermissionDenied:
        pass
    raise ProviderUnavailable("Your workspace access changed. Reload and try again.")


def _current_draft(ctx, draft):
    if not draft:
        raise ProviderUnavailable(EVIDENCE)
    item = Item.objects.filter(pk=draft["id"], workspace_id=ctx.workspace, number=draft["number"]).first()
    if not item:
        raise ProviderUnavailable("The draft changed while the assistant was working.")
    return item.revisions.get(number=draft["number"])


def run_tool(ctx, profile, draft, target, claims, issued, name, args):
    """Use only checked handles and return explicit wire data plus local evidence metadata."""
    require_current_scope(ctx)
    key = TOOL_ARGUMENTS.get(name)
    if key is None or not isinstance(args, dict) or set(args) != {key}:
        raise ProviderUnavailable(INVALID)
    value = args[key]
    if name == "compare_products":
        if (not isinstance(value, list) or len(value) != 2
                or any(not _valid_text(handle) for handle in value) or len(set(value)) != 2):
            raise ProviderUnavailable(INVALID)
        products = [issued.get(handle, {}) for handle in value]
        if (any(p.get("kind") != "approved" for p in products)
                or {p["material_id"] for p in products} != {claims.get(f"compare_{i}", {}).get("value") for i in (1, 2)}):
            raise ProviderUnavailable(EVIDENCE)
        for product in products:
            source = approved_record(ctx, profile, product["product"], product["revision"])
            if not source or copied_values(ctx, source) != product["facts"]:
                raise ProviderUnavailable(EVIDENCE)
        return {"products": [{key: p[key] for key in ("material_id", "family", "revision", "facts")}
                             for p in products], "equivalence": "not assessed"}, {}
    if not _valid_text(value):
        raise ProviderUnavailable(INVALID)
    if name == "search_products":
        # A lookup may use the exact employee-supplied reference, never an arbitrary search term.
        if value not in {claims.get(key, {}).get("value") for key in ("reference", "compare_1", "compare_2")}:
            raise ProviderUnavailable(EVIDENCE)
        item = Item.objects.filter(workspace_id=ctx.workspace, material_id=value).first()
        source = approved_record(ctx, profile, str(item.pk)) if item else None
        if source is None:
            return {"found": False}, {}
        return {"found": True, "material_id": value, "family": item.family, "revision": source.number}, {
            "kind": "lookup", "product": str(item.pk), "revision": source.number,
        }
    if name == "get_product":
        lookup = issued.get(value, {})
        if lookup.get("kind") != "lookup":
            raise ProviderUnavailable(EVIDENCE)
        source = approved_record(ctx, profile, lookup["product"], lookup["revision"])
        if source is None:
            raise ProviderUnavailable(EVIDENCE)
        facts = copied_values(ctx, source)
        return {"family": source.item.family, "revision": source.number, "facts": facts}, {
            "kind": "approved", "product": str(source.item_id), "revision": source.number,
            "family": source.item.family, "facts": facts, "material_id": source.item.material_id,
        }
    if name in ("get_family_schema", "get_approved_rules"):
        if value not in MANUAL or value != (draft["family"] if draft else claims.get("family", {}).get("value")):
            raise ProviderUnavailable(EVIDENCE)
        if name == "get_approved_rules":
            from .tools import get_approved_rules
            return get_approved_rules(ctx, value), {}
        return family_schema(value), {}
    if value != target:
        raise ProviderUnavailable(EVIDENCE)
    revision = _current_draft(ctx, draft)
    family = revision.item.family
    allowed = services._fields(ctx.role, family)
    if name == "get_draft_issues":
        permitted = {key: revision.facts[key] for key in EXTERNAL_FIELDS
                     if key in allowed and key in revision.facts}
        issues = [{"field": issue["field"], "kind": issue["kind"]}
                  for issue in services.assess(family, permitted, revision.verified)
                  if issue["field"] in EXTERNAL_FIELDS]
        return {"family": family, "revision": revision.number, "issues": issues, "manual": MANUAL[family]}, {}
    return _import_facts(ctx, profile, revision, allowed), {}


def _import_facts(ctx, profile, revision, allowed):
    facts = []
    batches = {}
    if profile.extracted or (str(revision.item_id), revision.number) in profile.imported:
        for field in EXTERNAL_FIELDS:
            source = revision.evidence.get(field, {})
            row = source.get("row")
            batch = _uuid(source.get("batch"))
            value = revision.facts.get(field, "")
            if (field not in allowed or source.get("source") != "workbook"
                    or type(row) is not int or row < 2 or not batch or value in services.EMPTY
                    or (field in REUSE_FIELDS and not profile.extracted and (field, value) not in profile.public_text)):
                continue
            try:
                validate_cell(field, value)
            except ValueError:
                continue
            if batch not in batches:
                batches[batch] = ImportBatch.objects.filter(
                    pk=batch, workspace_id=ctx.workspace, status="confirmed", profile_version=services.PROFILE,
                ).values_list("rows", flat=True).first() or []
            rows = batches[batch]
            if row - 2 < len(rows):
                source_row = rows[row - 2]
                if source_row["material_id"] == revision.item.material_id and source_row.get(field) == value:
                    facts.append({"field": field, "value": value, "row": row, "batch": str(batch)})
    return {"revision": revision.number, "facts": facts, "read_only": True}
