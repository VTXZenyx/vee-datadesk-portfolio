"""Authorized application tools for assistant providers (simulated now, a real model later).

Contract for every tool:
- Scope (user, workspace, role) comes from ToolContext, built by the backend from the
  authenticated session. Tool arguments can never name a workspace, user or role.
- Arguments are validated against a closed JSON schema (unknown keys rejected, bounded strings,
  bounded lists). Invalid input returns {"error": ...} without touching the database.
- Handlers call the same domain services as the browser, so role projections, workspace
  isolation and stale-revision checks are identical. No tool approves, publishes, exports,
  changes permissions, runs SQL or shell, fetches URLs or writes workbooks.
- Output is JSON-serializable, bounded in size and treated by the orchestrator as data, never
  as instructions.
"""
import json
from dataclasses import dataclass
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404

from .. import catalogue, services
from ..contract import HEADERS, PUBLIC_FIELDS, REUSE_FIELDS, validate_cell
from ..models import Item
from .providers import _valid_text

MAX_OUTPUT_CHARS = 20000
READERS = ("operator", "reviewer", "publisher", "steward")


@dataclass(frozen=True)
class ToolContext:
    user: object
    workspace: int
    role: str


@dataclass(frozen=True)
class Tool:
    name: str
    purpose: str
    schema: dict
    roles: tuple
    handler: object
    result_limit: int


REGISTRY: dict[str, Tool] = {}


def tool(name, purpose, properties, required=(), roles=READERS, result_limit=10):
    schema = {"type": "object", "properties": properties, "required": list(required),
              "additionalProperties": False}

    def register(handler):
        REGISTRY[name] = Tool(name, purpose, schema, tuple(roles), handler, result_limit)
        return handler
    return register


def describe(role):
    """Tool definitions offered to a provider for this role (name, purpose, input schema)."""
    return [{"name": t.name, "description": t.purpose, "parameters": t.schema}
            for t in REGISTRY.values() if role in t.roles]


class ToolInputError(ValueError):
    pass


def _check(schema, args, path="arguments"):
    if schema["type"] == "object":
        if not isinstance(args, dict):
            raise ToolInputError(f"{path} must be an object.")
        unknown = set(args) - set(schema["properties"])
        if unknown:
            raise ToolInputError(f"{path} has unsupported keys: {', '.join(sorted(unknown))}.")
        for key in schema.get("required", ()):
            if key not in args:
                raise ToolInputError(f"{path}.{key} is required.")
        for key, value in args.items():
            _check(schema["properties"][key], value, f"{path}.{key}")
    elif schema["type"] == "string":
        if not _valid_text(args) or len(args) > schema.get("maxLength", 96):
            raise ToolInputError(f"{path} must be text of at most {schema.get('maxLength', 96)} characters.")
        if "enum" in schema and args not in schema["enum"]:
            raise ToolInputError(f"{path} must be one of {', '.join(schema['enum'])}.")
    elif schema["type"] == "integer":
        if type(args) is not int or not schema.get("minimum", 1) <= args <= schema.get("maximum", 10):
            raise ToolInputError(f"{path} is outside the permitted range.")
    elif schema["type"] == "array":
        if not isinstance(args, list) or not schema.get("minItems", 0) <= len(args) <= schema["maxItems"]:
            raise ToolInputError(f"{path} must list {schema.get('minItems', 0)}–{schema['maxItems']} entries.")
        for index, value in enumerate(args):
            _check(schema["items"], value, f"{path}[{index}]")


def call(ctx: ToolContext, name: str, args: dict) -> dict:
    """Execute one tool call under the caller's authenticated scope."""
    spec = REGISTRY.get(name)
    if spec is None:
        return {"error": "Unknown tool."}
    if ctx.role not in spec.roles:
        return {"error": "This tool is not available for your role."}
    try:
        _check(spec.schema, args)
        result = spec.handler(ctx, **args)
    except ToolInputError as exc:
        return {"error": str(exc)}
    except ValidationError as exc:
        return {"error": " ".join(exc.messages)}
    except (PermissionDenied, Http404, Item.DoesNotExist):
        return {"error": "Not found or not permitted."}
    text = json.dumps(result, default=str, ensure_ascii=False)
    if len(text) > MAX_OUTPUT_CHARS:
        return {"error": "Result exceeded the tool output limit. Narrow the request."}
    return json.loads(text)


def _uuid(value):
    try:
        return UUID(value)
    except ValueError:
        raise ValidationError("Use a product identifier returned by search_products.") from None


TEXT = {"type": "string", "maxLength": 96}
FAMILY = {"type": "string", "enum": list(services.FAMILIES)}
PRODUCT = {"type": "string", "maxLength": 36}


@tool("search_products", "Find authorized products by identifier, classification, grade or nominal diameter range.",
      {"q": TEXT, "family": FAMILY, "nominal_min": TEXT, "nominal_max": TEXT,
       "limit": {"type": "integer", "minimum": 1, "maximum": 10}})
def search_products(ctx, q="", family="", nominal_min="", nominal_max="", limit=5):
    found = catalogue.search(ctx.user, ctx.workspace, catalogue.CatalogueQuery(
        q=q, family=family, nominal_min=nominal_min, nominal_max=nominal_max))
    return {"count": found["count"], "results": [
        {k: row[k] for k in ("id", "material_id", "family", "number", "status", "classification",
                             "grade", "nominal_mm", "matched")} for row in found["results"][:limit]]}


@tool("get_product", "Read the permitted facts, provenance, status and descriptions of one product.",
      {"product_id": PRODUCT}, required=("product_id",))
def get_product(ctx, product_id):
    view = services.detail(ctx.user, ctx.workspace, _uuid(product_id))
    return {k: view[k] for k in ("id", "material_id", "family", "number", "status", "released_number",
                                 "facts", "evidence", "verified", "descriptions", "issues")}


@tool("compare_products", "Compare 2–4 authorized products attribute by attribute.",
      {"product_ids": {"type": "array", "items": PRODUCT, "minItems": 2, "maxItems": 4}},
      required=("product_ids",))
def compare_products(ctx, product_ids):
    result = catalogue.compare(ctx.user, ctx.workspace, [_uuid(p) for p in product_ids])
    return {"products": result["products"], "rows": result["rows"]}


@tool("find_similar_products", "Rank approved same-family products against target facts and explain matches.",
      {"family": FAMILY, "facts": {"type": "object", "additionalProperties": False,
                                   "properties": {k: TEXT for k in HEADERS if k not in ("material_id", "family", "notes", "cost")}},
       "limit": {"type": "integer", "minimum": 1, "maximum": 5}}, required=("family", "facts"))
def find_similar_products(ctx, family, facts, limit=5):
    # Session 25: "different_values" (added for DataDesk's own duplicate wording) is not part of this tool's output, so
    # what a provider can receive is unchanged.
    return {"candidates": [{k: v for k, v in row.items() if k != "different_values"}
                           for row in catalogue.similar(ctx.user, ctx.workspace, family, facts, limit=limit)]}


@tool("get_family_schema", "List the fields, types, units, requirements and reuse policy of a product family.",
      {"family": FAMILY}, required=("family",))
def get_family_schema(ctx, family):
    permitted = services._fields(ctx.role, family)
    required = (*services.COMMON, *services.FAMILY_FIELDS[family])
    fields = []
    for name in dict.fromkeys(("material_id", "family", *permitted)):
        if True:
            fields.append({
                "field": name,
                "type": {"nominal_mm": "decimal mm", "outer_mm": "decimal mm", "width_mm": "decimal mm",
                         "pack": "integer", "cost": "decimal NZD"}.get(name, "text"),
                "required_for_release": name in required or name in ("material_id", "family"),
                "reuse": "may be copied from an approved reference" if name in REUSE_FIELDS
                         else "new identifier" if name == "material_id" else "enter and verify",
                "customer_visible": name in PUBLIC_FIELDS,
            })
    return {"family": family, "schema_version": services.SCHEMA, "fields": fields}


@tool("get_approved_rules", "Return the code-defined validation and reuse rules that apply to a family.",
      {"family": FAMILY}, required=("family",))
def get_approved_rules(ctx, family):
    rules = [
        "Material identifiers are exact, case-sensitive text; leading zeros are kept.",
        "Blank means missing, ? means unknown, N/A means not applicable; all block release for required fields.",
        "Only classification and material grade may be copied from an approved reference; everything else is entered and verified.",
        "Every technical fact must be verified by an employee before submission.",
        "The customer short description may not exceed 40 Unicode code points; it is never truncated.",
        "An independent reviewer approves the exact submitted revision.",
    ]
    if family == "rod":
        rules.append("Outer diameter must exceed nominal diameter; drawing reference and revision are required.")
    else:
        rules.append("Supplier reference and a pack quantity from 1 to 999999 are required.")
    return {"source": f"Code-defined contract {services.SCHEMA}. Not learned; changes need a reviewed release.",
            "rules": rules}


@tool("get_authorized_import_facts", "List workbook-imported facts and their source rows for one product.",
      {"product_id": PRODUCT}, required=("product_id",), roles=("operator", "reviewer", "steward"))
def get_authorized_import_facts(ctx, product_id):
    view = services.detail(ctx.user, ctx.workspace, _uuid(product_id))
    item = Item.objects.get(pk=view["id"])
    revision = item.revisions.get(number=view["number"])
    permitted = set(services._fields(ctx.role, item.family))
    imported = [{"field": k, "value": revision.facts.get(k, ""), "row": v.get("row"), "batch": v.get("batch", "")[:8]}
                for k, v in revision.evidence.items() if v.get("source") == "workbook" and k in permitted]
    return {"product_id": str(item.pk), "revision": revision.number, "imported": imported}


@tool("get_draft_issues", "List missing, unknown, conflicting and unverified information on a draft.",
      {"product_id": PRODUCT}, required=("product_id",), roles=services.EDITORS + ("reviewer",))
def get_draft_issues(ctx, product_id):
    view = services.detail(ctx.user, ctx.workspace, _uuid(product_id))
    return {"product_id": str(view["id"]), "revision": view["number"], "issues": view["assessment"]}


UPDATE = {"type": "object", "additionalProperties": False, "required": ["field", "value", "origin"],
          "properties": {"field": {"type": "string", "maxLength": 24}, "value": {"type": "string", "maxLength": 500},
                         "origin": {"type": "string", "enum": ["supplied", "reused"]},
                         "source_product_id": PRODUCT}}


@tool("propose_draft_updates",
      "Validate candidate field values for the employee to review. Writes nothing; returns accepted and rejected candidates.",
      {"product_id": PRODUCT, "family": FAMILY, "updates": {"type": "array", "items": UPDATE, "maxItems": 13}},
      required=("updates",), roles=services.EDITORS)
def propose_draft_updates(ctx, updates, product_id="", family=""):
    from .proposals import check_update
    item = None
    if product_id:
        item = Item.objects.get(pk=_uuid(product_id), workspace_id=ctx.workspace)
        family = item.family
    if family not in services.FAMILIES:
        raise ValidationError("Name the product family or the draft for these updates.")
    checked = [check_update(ctx, family, item, u) for u in updates]
    return {"product_id": str(item.pk) if item else None, "family": family,
            "revision": item.number if item else None, "candidates": checked}
