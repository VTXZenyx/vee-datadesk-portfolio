"""The authenticated boundary for the synthetic catalogue and its release workflow."""

from decimal import Decimal
from hashlib import sha256

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Max, OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .contract import (
    HEADERS,
    PROFILE_VERSION,
    PUBLIC_FIELDS,
    REUSE_FIELDS,
    STATE_MARKERS,
    validate_cell,
)
from .models import Approval, Audit, Export, ImportBatch, Item, Revision
from .workbook import read_workbook, write_workbook


SCHEMA = "synthetic-v1"
PROFILE = PROFILE_VERSION
FAMILIES = {"rod": "Rod seal", "gasket": "Gasket"}
COMMON = ("classification", "grade", "nominal_mm")
FAMILY_FIELDS = {
    "rod": ("outer_mm", "width_mm", "drawing", "drawing_rev"),
    "gasket": ("supplier", "pack"),
}
EMPTY = STATE_MARKERS
# Employee wording for issues. Field keys stay internal.
TERMS = {
    "classification": "classification", "grade": "material grade", "nominal_mm": "nominal diameter",
    "outer_mm": "outer diameter", "width_mm": "width", "drawing": "drawing reference",
    "drawing_rev": "drawing revision", "supplier": "supplier reference", "pack": "pack quantity",
}
EDITORS = ("operator", "steward")
# Operator-visible return instructions. Fixed text, so a reviewer cannot disclose restricted
# values to an operator through a correction. The free-text note stays reviewer/steward only.
CORRECTIONS = (
    "Other correction: ask your steward for details.",
    "Check the dimensions against the source drawing.",
    "Check the drawing reference and revision.",
    "Check the material grade and classification.",
    "Check the supplier reference and pack quantity.",
    "Resolve missing or unknown information.",
)


class Role(str):
    """The account type, carrying its capabilities (see access.py)."""
    caps = frozenset()


def role_for(user, workspace):
    from .access import capabilities, membership
    found = membership(user, workspace)
    role = Role(found.role)
    role.caps = frozenset(capabilities(found))
    return role


def caps_of(role):
    from .access import FIXED
    return getattr(role, "caps", None) or frozenset(FIXED.get(role, ()))


# Original role groups and the capability that now grants the same access.
EQUIVALENT = {EDITORS: "edit", ("reviewer",): "approve", ("publisher", "steward"): "export"}


def _require(user, workspace, roles, cap=None):
    role = role_for(user, workspace)
    needed = cap or EQUIVALENT.get(tuple(roles))
    if role in roles or (needed and needed in role.caps):
        return role
    raise PermissionDenied()


def public_view(role):
    """Accounts that may only see approved, customer-visible information."""
    caps = caps_of(role)
    return "export" in caps and not caps & {"edit", "approve", "view"}


def _fields(role, family):
    if family not in FAMILIES:
        from . import families
        if not families.exists(family):
            raise ValidationError("Choose a supported product family.")
        access = ("public",) if public_view(role) else ("public", "internal") + (
            ("restricted",) if "view_restricted" in caps_of(role) else ())
        return families.field_keys(family, access)
    if public_view(role):
        return tuple(PUBLIC_FIELDS)
    fields = (*COMMON, *FAMILY_FIELDS[family], "notes")
    if "view_restricted" in caps_of(role):
        fields += ("cost",)
    return fields


def editable_fields(user, workspace, family):
    return _fields(_require(user, workspace, EDITORS), family)


def _valid(name, value):
    try:
        if not isinstance(value, str):
            raise ValueError
        validate_cell(name, value)
    except ValueError:
        raise ValidationError(
            f"Invalid {name}. Check its type, units, and permitted length."
        ) from None


def _field_problem(name, value):
    """Return a value-free explanation for one invalid field, or None."""
    try:
        if not isinstance(value, str):
            raise ValueError("Use a text value.")
        validate_cell(name, value)
    except ValueError as exc:
        text = str(exc).split(": ", 1)[-1]
        return text[:1].upper() + text[1:]
    return None


def _known(facts):
    """Blank means missing, so an absent key and an empty value are the same fact."""
    return {k: v for k, v in facts.items() if v != ""}


def _description(family, facts, internal=False, workspace=None, version=None, family_version=None):
    """Deterministic descriptions from an explicit public projection, using approved business
    knowledge for the workspace (built-in defaults when there is none). `version` pins the
    knowledge version, so an approved revision always renders exactly as it was approved."""
    if family not in FAMILIES:
        from . import families
        public_keys = families.export_keys(family, ("public",), family_version)
        public = {key: facts.get(key, "") for key in public_keys}
        result = families.describe(family, public, family_version)
        if workspace is not None:
            # Session 17 (D-71): an approved description format for this family, pinned by knowledge version.
            from .knowledge import configured_description, current_version
            learned = configured_description(workspace, family, {"label": (families.spec(family, family_version)
                                                                           or {}).get("label", family), **public},
                                             current_version(workspace) if version is None else version)
            if learned:
                result = {"short": learned, "long": learned + "."}
        if internal:
            internal_keys = families.field_keys(family, ("internal",), family_version)
            result["internal"] = " · ".join([result["short"]] + [facts.get(k, "") for k in internal_keys if facts.get(k)])
        return result
    from .knowledge import describe
    if workspace is None:
        version = 0
    return describe(workspace, family, facts, internal=internal, version=version)[0]


SHORT_LIMIT = 40


def assess(family, facts, verified, workspace=None, evidence=None, *, exclude=None):
    """Structured validation state for one set of facts. Each entry names its kind:
    missing, unknown, not_applicable, incompatible, conflict, dependent, length or unverified.
    With `evidence`, values copied from a reference after their basis changed are reported (D-75)."""
    found = []
    if family not in FAMILIES:
        from . import families
        found = families.assess(family, facts)
        if evidence:
            found += families.stale_dependents(family, facts, evidence)
        limit = int((families.spec(family) or {}).get("short_limit", SHORT_LIMIT))
        if limit and not any(a["kind"] in ("missing", "unknown") for a in found):
            short = _description(family, facts, workspace=workspace)["short"]
            if len(short) > limit:
                found.append({"kind": "length", "field": "short_description",
                              "message": f"Short description has {len(short)} characters; the limit is {limit}. "
                                         "Review the wording or the description format; nothing is cut off."})
        if not verified:
            found.append({"kind": "unverified", "field": None, "message": _unverified_message(family, facts, evidence)})
        return found

    def add(kind, field, message):
        found.append({"kind": kind, "field": field, "message": message})

    for name in (*COMMON, *FAMILY_FIELDS[family]):
        value = facts.get(name, "")
        term = TERMS[name]
        if value == "":
            add("missing", name, f"Enter the {term}. It is required for release.")
        elif value == "?":
            add("unknown", name, f"The {term} is recorded as unknown. Provide a verified value.")
        elif value == "N/A":
            add("not_applicable", name, f"The {term} is marked not applicable but this family requires it.")
    for name in FAMILY_FIELDS["gasket" if family == "rod" else "rod"]:
        if facts.get(name, "") not in ("", "N/A"):
            add("incompatible", name, f"Clear the {TERMS[name]}. It does not apply to this product family.")
    if family == "rod" and all(
        facts.get(k, "") not in EMPTY for k in ("nominal_mm", "outer_mm")
    ):
        if Decimal(facts["outer_mm"]) <= Decimal(facts["nominal_mm"]):
            add("conflict", "outer_mm", "Outer diameter must exceed nominal diameter.")
    if all(facts.get(k, "") not in EMPTY for k in ("grade", "nominal_mm")):
        if len(_description(family, facts, workspace=workspace)["short"]) > 40:
            add("length", "short_description",
                "Short description exceeds 40 Unicode code points. Review verified wording.")
    if not verified:
        add("unverified", None, _unverified_message(family, facts, evidence))
    return found


from contextlib import contextmanager  # noqa: E402


@contextmanager
def memoized():
    """Read each knowledge version and family definition once during a scan over many products."""
    from .families import MEMO
    token = MEMO.set({})
    try:
        yield
    finally:
        MEMO.reset(token)


def _describable(family, facts):
    if family in FAMILIES:
        return all(facts.get(k, "") not in EMPTY for k in ("grade", "nominal_mm"))
    from . import families
    return all(facts.get(k, "") not in EMPTY for k in families.required(family)
               if k in families.field_keys(family, ("public",)))


# Session 32 (D-203): values that are not part of the technical specification. Two products that differ only in these
# are technically the same product. Restricted fields are never compared (they are never shown to most roles).
NOT_TECHNICAL = ("material_id", "family", "notes", "cost", "alt_names", "drawing", "drawing_rev", "supplier",
                 "supplier_code")


def _technical_fields(family):
    from . import families
    if family in FAMILIES:
        keys, labels = (*COMMON, *FAMILY_FIELDS[family]), TERMS
    else:
        keys = families.field_keys(family, ("public", "internal"))
        labels = {k: v.lower() for k, v in families.labels(family).items()}
    return [(k, labels.get(k, k)) for k in keys if k not in NOT_TECHNICAL]


def _same_value(a, b):
    a, b = str(a if a is not None else ""), str(b if b is not None else "")
    if a == b:
        return True
    try:
        return Decimal(a) == Decimal(b)
    except ArithmeticError:
        return False


def _standing_decisions(item_id, others):
    """The decision lifecycle.standing_decision would use for each pair, in one query: the latest recorded from this
    product's side, otherwise the latest recorded from the other product's side. {other_id: decision}. The caller
    checks that the decision still applies to the current values (its fingerprint)."""
    from django.db.models import Q
    from .models import DuplicateDecision
    mine, theirs = {}, {}
    rows = (DuplicateDecision.objects.filter(Q(item_id=item_id, other_id__in=others) | Q(item_id__in=others, other_id=item_id))
            .select_related("actor").order_by("-created", "-pk"))
    for decision in rows:
        if decision.item_id == item_id:
            mine.setdefault(decision.other_id, decision)
        else:
            theirs.setdefault(decision.item_id, decision)
    return {**theirs, **mine}


def description_collisions(workspace, family, facts, exclude=None):
    """Other active, approved products of this business whose customer short or long description is exactly the one
    this draft would get (Session 31, D-196). Products of other businesses, withdrawn products and the product itself
    are ignored. The other product's description is the one it was approved with (its pinned knowledge and family
    versions), which is what its customers receive.

    Session 32 (D-203): a customer description is not a product identifier. Many industrial businesses publish a short
    customer description and keep sizes, drawings and suppliers internal, so two legitimate products can share it; the
    product code tells them apart. Two kinds of finding:

    - "same_description" (a notice, not a validation item): the other product differs in at least one technical
      value. Submission asks the employee to confirm it is a separate product; the confirmation is recorded as a
      duplicate decision ("Legitimately distinct product") that the reviewer sees. Once recorded for the current
      values, it is not asked again.
    - "technical_duplicate" (blocks submission): the other product has the same description AND the same technical
      values, or the pair was recorded as a confirmed duplicate. Change a value, or record on the product page why it
      is a distinct product."""
    if not _describable(family, facts):
        return []
    mine = _description(family, facts, workspace=workspace)
    if not mine.get("short"):
        return []
    rows = (Approval.objects.filter(revision__item__workspace_id=workspace, revision__item__family=family,
                                    revision__schema_version=SCHEMA, schema_version=SCHEMA, profile_version=PROFILE)
            .exclude(revision__item__lifecycle="retired")
            .values_list("revision__item_id", "revision__item__material_id", "revision__number", "revision__facts",
                         "knowledge_version", "family_version"))
    if exclude is not None:
        rows = rows.exclude(revision__item_id=exclude)
    latest = {}
    for item_id, code, number, other, kv, fv in rows:
        if item_id not in latest or number > latest[item_id][1]:
            latest[item_id] = (code, number, other, kv, fv)
    same = []
    with memoized():
        for item_id, (code, number, other, kv, fv) in latest.items():
            if not _describable(family, other):
                continue
            theirs = _description(family, other, workspace=workspace, version=kv, family_version=fv)
            short, long = theirs.get("short") == mine["short"], theirs.get("long") == mine["long"]
            if short or long:
                same.append((code, item_id, number, other, short, long))
    if not same:
        return []
    same.sort()
    from .lifecycle import _comparison
    from .models import DuplicateDecision
    decisions = _standing_decisions(exclude, [row[1] for row in same]) if exclude is not None else {}
    technical = _technical_fields(family)
    overlaps, duplicates = [], []
    for code, item_id, number, other, short, long in same:
        differs = [label for key, label in technical if not _same_value(facts.get(key, ""), other.get(key, ""))]
        decision = decisions.get(item_id)
        current = False
        if decision is not None:
            fingerprint = (_comparison(facts, other) if decision.item_id == exclude else _comparison(other, facts))[2]
            current = decision.fingerprint == fingerprint
        entry = {"id": item_id, "material_id": code, "revision": number, "differs": differs,
                 "decision": DuplicateDecision.DECISIONS[decision.decision] if current else "",
                 "decided_by": decision.actor.get_username() if current else "",
                 "acknowledged": current and decision.decision in ("distinct", "variant")}
        if current and decision.decision == "duplicate":
            duplicates.append({**entry, "confirmed_duplicate": True})
        elif not differs and not entry["acknowledged"]:
            duplicates.append(entry)
        else:
            overlaps.append(entry)
    which = ("customer short and long descriptions" if any(s and lg for *_r, s, lg in same)
             else "customer short description" if any(s for *_r, s, _lg in same) else "customer long description")
    found = []
    if duplicates:
        codes = _codes([d["material_id"] for d in duplicates])
        confirmed = any(d.get("confirmed_duplicate") for d in duplicates)
        found.append({"kind": "technical_duplicate", "field": "short_description", "others": duplicates,
                      "message": (f"{codes} {'was' if len(duplicates) == 1 else 'were'} recorded as a confirmed duplicate of "
                                  "this product. Change a value or withdraw one of them." if confirmed else
                                  f"{codes} {'has' if len(duplicates) == 1 else 'have'} the same {which} and the same "
                                  "technical values, so this may be a duplicate. Change a value, or record under "
                                  "Possible duplicate why it is a distinct product.")})
    if overlaps:
        codes = _codes([o["material_id"] for o in overlaps])
        waiting = [o for o in overlaps if not o["acknowledged"]]
        deciders = {o["decided_by"] for o in overlaps if o["acknowledged"]}
        found.append({"kind": "same_description", "field": "short_description", "others": overlaps,
                      "acknowledged": not waiting, "waiting_codes": _codes([o["material_id"] for o in waiting]),
                      # One name when every pair was confirmed by the same person (the usual case: at submission).
                      "confirmed_by": deciders.pop() if not waiting and len(deciders) == 1 else "",
                      "message": f"Customers will see the same description as {codes}. They are separate products "
                                 "(see below) and customers tell them apart by product code."
                                 + (" Confirm this when you submit." if waiting else "")})
    return found


def _codes(codes):
    return ", ".join(codes[:3]) + (f" and {len(codes) - 3} more" if len(codes) > 3 else "")


def _unverified_message(family, facts, evidence):
    """Session 31 (D-200): name the values still to verify, so the employee knows which boxes are left."""
    if evidence is None:
        return "Confirm current technical facts against your source."
    from . import families
    labels = {**TERMS, **{k: v.lower() for k, v in families.labels(family).items()}} if family not in FAMILIES else TERMS
    hidden = set(families.field_keys(family, ("restricted",))) if family not in FAMILIES else {"cost"}
    waiting = [labels[k] for k in labels if facts.get(k, "") not in EMPTY and k not in hidden
               and not (evidence.get(k) or {}).get("verified_by")]
    if not waiting:
        return "Confirm current technical facts against your source."
    return (f"Not yet verified: {', '.join(waiting)}. Check each against its source and tick Verify beside it.")


def _issues(family, facts, verified, workspace=None, evidence=None, exclude=None):
    return [entry["message"] for entry in assess(family, facts, verified, workspace, evidence, exclude=exclude)]


def latest_release(item):
    """The newest approval under the current policy. A newer pending draft does not replace it."""
    return eligible_revisions().filter(item=item).order_by("-number").first()


def _event(user, item, kind, note=""):
    Audit.objects.create(
        actor=user, item=item, number=item.number, kind=kind, note=note
    )


def _new_revision(user, item, facts, evidence, verified):
    number = facts.get("nominal_mm", "")
    return Revision.objects.create(
        item=item,
        number=item.number,
        schema_version=SCHEMA,
        actor=user,
        facts=facts,
        evidence=evidence,
        verified=verified,
        nominal_mm=None if number in EMPTY else Decimal(number),
        issues=_issues(item.family, facts, verified, item.workspace_id, evidence, exclude=item.pk),
    )


def _lock(workspace, pk):
    return get_object_or_404(
        Item.objects.select_for_update(), pk=pk, workspace_id=workspace
    )


def _head(item, expected):
    if item.number != expected:
        raise ValidationError(
            "This revision changed. Refresh and review the current values."
        )
    return item.revisions.get(number=item.number)


def _insert(workspace, material_id, family, **extra):
    _valid("material_id", material_id)
    from . import families
    if not families.exists(family):
        _valid("family", family)
    if family not in FAMILIES and family not in [k for k, _l in families.workspace_families(workspace)]:
        # A configured family belongs to the business that defined it (review M2).
        raise ValidationError("Choose a product family set up for this business.")
    try:
        with transaction.atomic():
            return Item.objects.create(
                workspace_id=workspace, material_id=material_id, family=family, **extra
            )
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.__cause__, "diag", None), "constraint_name", "")
            == "desk_exact_identity"
        ):
            raise ValidationError(
                "This material identifier already exists in this workspace."
            ) from None
        raise


def eligible_exports(workspace):
    """Exports of this workspace's eligible revisions, as joins (Session 28, D-183). The same conditions as eligible_revisions; written as
    "revision in (subquery)" the database could plan it per row and took tens of seconds whenever its statistics were stale."""
    return Export.objects.filter(approval__revision__item__workspace_id=workspace, approval__revision__schema_version=SCHEMA,
                                 approval__schema_version=SCHEMA, approval__profile_version=PROFILE)


def eligible_revisions():
    """Reconsider the current schema and disclosure policy each time a release is used."""
    return Revision.objects.filter(
        schema_version=SCHEMA, approval__schema_version=SCHEMA, approval__profile_version=PROFILE,
    )


@transaction.atomic
def create(
    user, workspace, material_id, family, reference_id=None, reference_number=None, *, _assistant_reference=None,
    changing=(),
):
    """A new draft, optionally copying the reusable fields of an approved reference. `changing` names fields
    the caller is about to set to new values: values that depend on them are not copied (D-75)."""
    _require(user, workspace, EDITORS)
    reference = None
    facts, evidence = {}, {}
    if reference_id:
        # Lock the source so a concurrent approval cannot supersede the chosen release mid-copy.
        source = _lock(workspace, reference_id)
        from .lifecycle import ensure_active
        ensure_active(source, "a new product reference")   # Session 23: a withdrawn product is never reused
        if source.family != family:
            raise ValidationError("Choose an approved reference in the same family.")
        reference = latest_release(source)
        if reference is None:
            raise ValidationError("The reference has no approval under the current policy.")
        if reference_number is not None and reference_number != reference.number:
            raise ValidationError(
                "That approved revision has been superseded. Reopen the reference and use its latest approval."
            )
        from . import families
        withheld = families.dependents(family, changing)
        for field in families.reuse_fields(family):
            if field in withheld or field in changing:
                continue
            if reference.facts.get(field, "") not in EMPTY:
                facts[field] = reference.facts[field]
                evidence[field] = {
                    "source": "approved reference",
                    "item": str(source.pk),
                    "revision": reference.number,
                }
                if _assistant_reference:
                    evidence[field]["assistant_proposal"] = _assistant_reference["proposal"]
                    evidence[field]["assistant_evidence"] = {
                        "kind": "approved", "product": str(source.pk), "revision": reference.number,
                        "field": field, "value": facts[field], "result": _assistant_reference["result"],
                    }
    item = _insert(workspace, material_id, family, reference=reference)
    _new_revision(user, item, facts, evidence, False)
    _event(user, item, "created")
    return item


@transaction.atomic
def save(user, workspace, item_id, expected, values, verified, *, _evidence=None, verified_fields=None):
    """Save a revision. Internal callers may provide already validated source evidence.

    Session 31 (D-200): `verified_fields` (the draft form, and applied suggestions) verifies value by value: a value is
    verified only when its own box is ticked and it is unchanged in this save, so changing a verified value makes it
    unverified again. The revision counts as verified only when every value the employee can see is verified.
    Without `verified_fields`, `verified` attests every value at once (seeding, imports and older callers)."""
    role = _require(user, workspace, EDITORS)
    item = _lock(workspace, item_id)
    from .lifecycle import ensure_active
    ensure_active(item, "a new revision")
    previous = _head(item, expected)
    fields = _fields(role, item.family)
    if not isinstance(values, dict) or set(values) - set(fields):
        raise PermissionDenied()
    if type(verified) is not bool:
        raise ValidationError("Provide an explicit verification decision.")
    from . import families
    problems = {
        name: problem for name, value in values.items()
        if (problem := (_field_problem(name, value) if item.family in FAMILIES
                        else families.check(item.family, name, value)))
    }
    if problems:
        raise ValidationError(problems)
    facts, evidence = previous.facts.copy(), previous.evidence.copy()
    for name, value in values.items():
        if value != facts.get(name, ""):
            evidence[name] = (_evidence or {}).get(name, {
                "source": "employee",
                "actor": user.pk,
                "revision": item.number + 1,
            })
        facts[name] = value
    if verified_fields is not None:
        ticked = set(verified_fields)
        if ticked - set(fields):
            raise PermissionDenied()
        if type(verified) is not bool:
            raise ValidationError("Provide an explicit verification decision.")
    for name in fields:
        if name in facts and facts[name] not in EMPTY:
            # Preserve lineage when an imported or inherited value is affirmed unchanged.
            entry = dict(evidence.get(name, {"source": "employee", "actor": user.pk}))
            if verified_fields is None:
                entry["verified_by"] = user.pk if verified else None
            else:
                unchanged = facts[name] == previous.facts.get(name, "")
                earlier = previous.evidence.get(name, {}).get("verified_by") if unchanged else None
                entry["verified_by"] = (earlier or user.pk) if (name in ticked and unchanged) else None
            evidence[name] = entry
    if verified_fields is not None:
        verified = all(evidence.get(name, {}).get("verified_by") for name in fields
                       if facts.get(name, "") not in EMPTY) and any(facts.get(name, "") not in EMPTY for name in fields)
    # A save that changes no fact and adds no attestation would only withdraw the current
    # submission or approval. Reject it. A returned revision may be re-saved unchanged.
    if item.status != "returned" and _known(facts) == _known(previous.facts) and (
        evidence == previous.evidence if verified_fields is not None else
        (not verified or (previous.verified and evidence == previous.evidence))
    ):
        raise ValidationError(
            "Nothing changed. Edit a value, or tick verification to attest the current facts."
        )
    item.number += 1
    item.status = "draft"
    item.save(update_fields=["number", "status"])
    revision = _new_revision(user, item, facts, evidence, verified)
    _event(user, item, "saved")
    return revision


def reference_notice(item):
    """Plain warning when the approved revision a draft copied from has since been superseded or
    withdrawn (Session 12, KI-11). A warning, not a block: the employee decides whether the copied
    values are still right and verifies them."""
    if not item.reference_id or item.status == "approved":
        return ""
    source = item.reference.item
    current = latest_release(source)
    if current is None:
        return (f"{source.material_id} revision {item.reference.number}, which this draft copied from, is no longer "
                "approved. Check the copied values before you verify.")
    if current.number != item.reference.number:
        changed = [k for k in REUSE_FIELDS if current.facts.get(k) != item.reference.facts.get(k)]
        detail = f" Changed since then: {', '.join(TERMS.get(k, k) for k in changed)}." if changed else ""
        return (f"{source.material_id} has a newer approved revision ({current.number}) than the one this draft copied "
                f"from ({item.reference.number}).{detail} Check the copied values before you verify.")
    return ""


@transaction.atomic
def submit(user, workspace, item_id, expected, *, shared_description_confirmed=False, _existing_catalogue=False):
    """Submit the current draft for an independent decision.

    A draft whose customer description is the same as another approved product's is submitted only when the employee
    confirms it is a separate product (`shared_description_confirmed`); the confirmation is recorded for the reviewer
    as a duplicate decision per product. The same description with the same technical values is refused (D-203).

    `_existing_catalogue` is only for the scripts that build a fictional business's EXISTING approved catalogue (demo
    and test seeding), where many approved products legitimately share a customer description; no page, form or
    assistant path passes it (Session 31, D-196)."""
    _require(user, workspace, EDITORS)
    item = _lock(workspace, item_id)
    from .lifecycle import ensure_active
    ensure_active(item, "review")
    rev = _head(item, expected)
    if item.status != "draft" or rev.issues or rev.schema_version != SCHEMA:
        raise ValidationError(
            "Resolve validation issues and save a current draft before submission."
        )
    # Checked again here: another product approved since this draft was saved may now share its description.
    found = [] if _existing_catalogue else description_collisions(workspace, item.family, rev.facts, exclude=item.pk)
    duplicate = next((f for f in found if f["kind"] == "technical_duplicate"), None)
    if duplicate:
        raise ValidationError(duplicate["message"])
    shared = next((f for f in found if f["kind"] == "same_description"), None)
    waiting = [o for o in shared["others"] if not o["acknowledged"]] if shared else []
    if waiting and shared_description_confirmed is not True:
        raise ValidationError(f"Customers will see the same description as {_codes([o['material_id'] for o in waiting])}. "
                              "Confirm that this is a separate product, told apart by its product code, then submit.")
    if waiting:
        _record_shared_description(user, workspace, item, rev, waiting)
    item.status = "review"
    item.save(update_fields=["status"])
    _event(user, item, "submitted")
    return rev


def _record_shared_description(user, workspace, item, rev, others):
    """Record the employee's confirmation, one duplicate decision per product, bound to the compared values."""
    from .lifecycle import _comparison
    from .models import DuplicateDecision
    for other in others:
        theirs = Revision.objects.get(item_id=other["id"], number=other["revision"])
        matched, differing, fingerprint = _comparison(rev.facts, theirs.facts)
        note = (f"Confirmed at submission: same customer description as {other['material_id']}; differs in "
                f"{', '.join(other['differs'])}. Customers tell them apart by product code.")
        DuplicateDecision.objects.create(
            workspace_id=workspace, item=item, other_id=other["id"], item_revision=rev.number,
            other_revision=theirs.number, matched=matched, differing=differing, fingerprint=fingerprint,
            decision="distinct", justification=note[:300], actor=user, policy="shared-description-v1")
    _event(user, item, "duplicate_decided")


@transaction.atomic
def review(user, workspace, item_id, expected, approve, reason="", correction=""):
    _require(user, workspace, ("reviewer",), cap="approve")
    item = _lock(workspace, item_id)
    rev = _head(item, expected)
    if (
        item.status != "review"
        or rev.issues
        or rev.schema_version != SCHEMA
        or type(approve) is not bool
    ):
        raise ValidationError("Only the current submitted revision can be reviewed.")
    # Separation of duties: anyone who authored or submitted a revision since the last
    # approval contributed to this content and cannot approve it.
    cycle_start = (
        item.revisions.filter(approval__isnull=False).aggregate(n=Max("number"))["n"] or 0
    )
    if (
        item.revisions.filter(number__gt=cycle_start, actor=user).exists()
        or item.events.filter(number__gt=cycle_start, kind="submitted", actor=user).exists()
    ):
        raise PermissionDenied()
    if not approve and (not isinstance(reason, str) or not reason.strip()):
        raise ValidationError("Provide a correction note for the steward.")
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValidationError("Use at most 500 characters for the review note.")
    if correction and (approve or correction not in CORRECTIONS):
        raise ValidationError("Choose one of the listed correction instructions.")
    if approve:
        from .knowledge import current_version
        from . import families
        from .lifecycle import ensure_active, open_issues
        ensure_active(item, "approval")
        # Session 25 (D-143): a "blocking" data issue (labelled "Blocks approval", D-123) is enforced here. It was shown
        # to employees and reviewers but an approval could still be recorded while it was open.
        if any(issue.severity == "blocking" for issue in open_issues(item)):
            raise ValidationError("An open blocking data issue must be resolved before this revision can be approved. "
                                  "Resolve it on the product's data issues, or return the revision with a note.")
        Approval.objects.create(
            revision=rev, reviewer=user, schema_version=SCHEMA, profile_version=PROFILE,
            knowledge_version=current_version(workspace),
            family_version=0 if item.family in FAMILIES else families.current_version(item.family),
        )
    item.status = "approved" if approve else "returned"
    item.save(update_fields=["status"])
    if approve:
        _event(user, item, "approved")
    else:
        Audit.objects.create(
            actor=user, item=item, number=item.number, kind="returned",
            note=reason, correction=correction or CORRECTIONS[0],
        )
    return rev


def _amount(value, unit):
    return f"{value} {unit}" if unit else str(value)


def _source_label(source, names=None, replaced=None, people=None, unit="", shown=None):
    """The plain source of one saved value (Session 31, D-197). An applied assistant suggestion keeps what it was:
    calculated (formula, reference code and revision), kept or copied from the reference, from the employee's message
    or from a supplier row. Only a value typed into the form is an "Employee entry". Verification is added after the
    source and never replaces it."""
    names, people = names or {}, people or {}
    shown = shown or (lambda item, number: f"revision {number}")
    label = source.get("source", "")
    binding = source.get("assistant_evidence") or {}
    if label == "workbook":
        text = f"Workbook import {source['batch'][:8]} · row {source['row']}"
    elif label == "supplier document":
        text = f"Supplier document {source.get('name', '')} · row {source.get('row')}"
        newer = (replaced or {}).get(str(source.get("document")))
        if newer:
            text += f" (since replaced by {newer})"
    elif label == "approved reference":
        name = names.get(source["item"], "approved reference")
        text = f"Copied from {name} · {shown(source['item'], source['revision'])}"
    elif label == "employee" and source.get("assistant_proposal") and binding:
        base = binding.get("base") or {}
        delta = str(binding.get("delta", ""))
        who = people.get(source.get("actor"))
        message = f"From {who}'s assistant message" if who else "From the employee's assistant message"
        if binding.get("kind") == "relative" and base:
            if base.get("kind") == "reference":
                origin = f"{names.get(base.get('product'), 'the reference')} · {shown(base.get('product'), base.get('revision'))}"
            elif base.get("kind") == "draft":
                origin = f"this draft · {shown(base.get('item'), base.get('revision'))}"
            else:
                origin = "an earlier suggestion"
            try:
                unchanged = Decimal(delta) == 0
            except ArithmeticError:
                unchanged = False
            if unchanged and base.get("kind") == "reference":
                text = f"Kept the same as {origin}"
            else:
                sign = "−" if delta.startswith("-") else "+"
                text = (f"Calculated from {_amount(base.get('value', ''), unit)} ({origin}) "
                        f"{sign} {_amount(delta.lstrip('-+'), unit)}")
        else:
            text = message
        if source.get("assistant_interpreted"):
            text += " · read by AI"
    else:
        text = "Employee entry"
    verifier = source.get("verified_by")
    if verifier:
        text += f" · verified by {people.get(verifier, 'an employee')}"
    return text


def _is_uuid(value):
    import uuid
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _unit(family, field):
    if family in FAMILIES:
        return "mm" if field.endswith("_mm") else ""
    from . import families
    found = next((f for f in (families.spec(family) or {}).get("fields", []) if f["key"] == field), None)
    return families.field_unit(found) if found else ""


def first_submitted(item):
    """The stored revision number at which this product was first submitted or approved, or None (Session 31, D-201)."""
    numbers = list(item.events.filter(kind="submitted").values_list("number", flat=True)) + list(
        Approval.objects.filter(revision__item=item).values_list("revision__number", flat=True))
    return min(numbers) if numbers else None


def shown_revision(number, first):
    """What employees see for a stored revision number. Storage stays append-only and every save is still a stored
    revision; only the label changes. Before the first submission there are only draft saves; numbered revisions count
    from the first submitted (or approved) one."""
    if first is None or number < first:
        return "Created" if number <= 1 else f"Draft save {number - 1}"
    return f"Revision {number - first + 1}"


def revision_labels(item_ids):
    """{item id: first submitted number} for several products in two queries."""
    from django.db.models import Min
    firsts = {}
    for row in Audit.objects.filter(item_id__in=item_ids, kind="submitted").values("item_id").annotate(n=Min("number")):
        firsts[row["item_id"]] = row["n"]
    for row in Approval.objects.filter(revision__item_id__in=item_ids).values("revision__item_id").annotate(
            n=Min("revision__number")):
        key = row["revision__item_id"]
        firsts[key] = min(firsts.get(key, row["n"]), row["n"])
    return firsts


def public_number(number, first):
    """The user-facing revision number of a stored revision (Session 32, D-204): counted from the first submission,
    as on the product page. A stored revision before the first submission has none (it is a draft save) and keeps
    its stored number here. Stored numbers remain the internal identifiers (links, audit, approvals)."""
    number = int(number)
    return number if first is None or number < first else number - first + 1


def public_numbers(pairs):
    """{(item id as text, stored number): user-facing number} for several revisions, in two queries."""
    pairs = [(str(item), int(number)) for item, number in pairs if item is not None and number not in (None, "")]
    if not pairs:
        return {}
    firsts = {str(k): v for k, v in revision_labels(list({item for item, _n in pairs})).items()}
    return {(item, number): public_number(number, firsts.get(item)) for item, number in pairs}


def revision_no(item_id, number):
    """One revision's user-facing number (assistant replies, workbook names)."""
    if item_id is None or number in (None, ""):
        return number
    return public_numbers([(item_id, number)]).get((str(item_id), int(number)), number)


def revision_no_for_code(workspace, code, number):
    """revision_no for a product named by its code in this business (proposal sources keep the code)."""
    item = Item.objects.filter(workspace_id=workspace, material_id=code).values_list("pk", flat=True).first() if code else None
    return revision_no(item, number) if item else number


def head_label(item, first=None):
    """The header label: "Draft · 3 saves" until the first submission, then "Revision N"."""
    if first is None:
        if item.status == "historical":
            return "Imported record · not yet submitted"
        saves = item.number - 1
        return "Draft" if saves <= 0 else f"Draft · {saves} save{'s' if saves != 1 else ''}"
    return shown_revision(item.number, first)


def detail(user, workspace, item_id):
    role = role_for(user, workspace)
    item = get_object_or_404(Item, pk=item_id, workspace_id=workspace)
    eligible = eligible_revisions().filter(item=item)
    released = eligible.order_by("-number").first()
    if public_view(role) and not released:
        raise Http404
    rev = released if public_view(role) else item.revisions.get(number=item.number)
    allowed = _fields(role, item.family)
    facts = {
        k: rev.facts.get(k, "") for k in allowed if k not in ("material_id", "family")
    }
    names = {}
    if item.reference_id:
        names[str(item.reference.item_id)] = item.reference.item.material_id
    # Session 31 (D-197): every product an applied value was calculated from or copied from, and every person who
    # entered or verified one, so the source label names them.
    cited_items, cited_people = set(), set()
    for entry in rev.evidence.values():
        if not isinstance(entry, dict):
            continue
        cited_people.update(p for p in (entry.get("actor"), entry.get("verified_by")) if p)
        if entry.get("item"):
            cited_items.add(str(entry["item"]))
        base = (entry.get("assistant_evidence") or {}).get("base") or {}
        for key in ("product", "item"):
            if base.get(key):
                cited_items.add(str(base[key]))
    firsts = {}
    if cited_items and not public_view(role):
        known = Item.objects.filter(workspace_id=workspace, pk__in=[i for i in cited_items if _is_uuid(i)])
        names.update({str(pk): code for pk, code in known.values_list("pk", "material_id")})
        firsts = {str(k): v for k, v in revision_labels(list(known.values_list("pk", flat=True))).items()}
    from django.contrib.auth import get_user_model
    people = dict(get_user_model().objects.filter(pk__in=cited_people).values_list("pk", "username")) if (
        cited_people and not public_view(role)) else {}

    def shown(product, number):
        try:
            return shown_revision(int(number), firsts.get(str(product))).lower().replace("created", "revision 1")
        except (TypeError, ValueError):
            return "an earlier revision"
    replaced = {}
    cited = {str(v.get("document")) for v in rev.evidence.values()
             if isinstance(v, dict) and v.get("source") == "supplier document" and v.get("document")}
    if cited and not public_view(role):
        from .models import SourceDocument
        replaced = {str(pk): name for pk, name in SourceDocument.objects.filter(
            workspace_id=workspace, pk__in=cited, superseded_by__isnull=False).values_list("pk", "superseded_by__name")}
    evidence = (
        {}
        if public_view(role)
        else {k: _source_label(v, names, replaced, people, _unit(item.family, k), shown)
              for k, v in rev.evidence.items() if k in allowed and isinstance(v, dict)}
    )
    descriptions = {}
    if rev.verified and (item.family not in FAMILIES or all(
        facts.get(k, "") not in EMPTY for k in ("grade", "nominal_mm")
    )):
        pinned, family_pin = Approval.objects.filter(revision=rev).values_list(
            "knowledge_version", "family_version").first() or (None, None)
        descriptions = _description(item.family, facts, internal=not public_view(role), workspace=workspace,
                                    version=pinned, family_version=family_pin)
    history = item.events.order_by("-created", "-pk")
    if public_view(role):
        history = history.filter(kind="approved", number__in=eligible.values("number"))
    history_fields = ["kind", "created", "number", "correction", "actor__username"]
    if "view_restricted" in caps_of(role):
        history_fields.append("note")
    correction = ""
    if not public_view(role) and item.status == "returned":
        correction = (
            item.events.filter(kind="returned", number=item.number)
            .order_by("-pk").values_list("correction", flat=True).first() or ""
        )
    # Continuation (workflow qualification): exports made with one of this workspace's versioned profiles (D-126,
    # D-142) are listed too, with their layout; before, the product page offered only standard-layout files.
    exports = Export.objects.filter(approval__revision__in=eligible).select_related("profile").order_by("-created")
    if "export_internal" not in caps_of(role):
        exports = (
            exports.filter(audience="customer")
            if "export" in caps_of(role)
            else exports.none()
        )
    timeline = revision_timeline(item, eligible, released, role)
    first = first_submitted(item)
    for row in timeline:
        row["shown"] = shown_revision(row["number"], first)
    # Session 32 (D-203): products sharing this draft's customer description, for the employee and the reviewer.
    clashes = (description_collisions(workspace, item.family, rev.facts, exclude=item.pk)
               if not public_view(role) and item.status in ("draft", "returned", "review") and rev.number == item.number
               else [])
    differences = []
    if item.reference_id and not public_view(role):
        for field in allowed:
            old, new = item.reference.facts.get(field, ""), facts.get(field, "")
            if old != new:
                differences.append({"field": field, "reference": old, "current": new})
    return dict(
        id=item.pk,
        material_id=item.material_id,
        family=item.family,
        number=rev.number,
        status="approved" if public_view(role) else item.status,
        current=rev.number == item.number,
        released_number=released.number if released else None,
        facts=facts,
        evidence=evidence,
        issues=[] if public_view(role) else rev.issues,
        assessment=[] if public_view(role) else assess(item.family, rev.facts, rev.verified, workspace, rev.evidence,
                                                       exclude=item.pk) + [c for c in clashes if c["kind"] == "technical_duplicate"],
        shared_description=next((c for c in clashes if c["kind"] == "same_description"), None),
        role=role,
        timeline=timeline,
        reference=(
            {"id": item.reference.item_id, "material_id": item.reference.item.material_id,
             "number": item.reference.number, "notice": reference_notice(item)}
            if item.reference_id and not public_view(role) else None
        ),
        correction=correction,
        verified=rev.verified,
        descriptions=descriptions,
        history=[{**event, "shown": shown_revision(event["number"], first)} for event in history.values(*history_fields)],
        revision_label=shown_revision(rev.number, first) if public_view(role) else head_label(item, first),
        shown_number=shown_revision(rev.number, first),
        verified_fields=[] if public_view(role) else [k for k, v in rev.evidence.items()
                                                      if k in allowed and isinstance(v, dict) and v.get("verified_by")],
        released_label=shown_revision(released.number, first) if released else "",
        differences=differences,
        exports=[
            {"id": e.pk, "audience": e.audience, "sha256": e.sha256, "reconciled": e.reconciled, "created": e.created,
             "number": e.approval.revision.number, "shown": shown_revision(e.approval.revision.number, first), "layout": e.profile.name if e.profile_id else "",
             "layout_version": e.profile.version if e.profile_id else None}
            for e in exports.select_related("approval__revision")
            if e.profile_version == PROFILE or (e.profile_id and e.profile.workspace_id == workspace
                                                and e.profile_version == e.profile.label)
        ],
    )


HEAD_LABELS = {
    "draft": "Pending draft", "review": "In review", "returned": "Returned for correction",
    "historical": "Historical import (unverified)", "approved": "Current approval",
}


def revision_timeline(item, eligible, released, role, limit=50):
    """Label every revision so employees can tell which information is authoritative."""
    approved = set(eligible.values_list("number", flat=True))
    rows = item.revisions.order_by("-number")
    if public_view(role):
        rows = rows.filter(number__in=approved)
    timeline = []
    for row in rows.values("number", "created", "verified", "actor__username")[:limit]:
        number = row["number"]
        if number in approved:
            label, state = (("Current approval", "approved") if released and number == released.number
                            else ("Superseded approval", "superseded"))
        elif number == item.number:
            label, state = HEAD_LABELS[item.status], item.status
        else:
            label, state = "Superseded draft", "superseded"
        timeline.append({**row, "label": label, "state": state, "approved": number in approved})
    return timeline


def search(user, workspace, q="", family="", nominal_mm=""):
    role = role_for(user, workspace)
    items = Item.objects.filter(workspace_id=workspace)
    if family:
        _valid("family", family)
        items = items.filter(family=family)
    if q:
        items = items.filter(material_id=q)
    if public_view(role):
        released = eligible_revisions().filter(item_id=OuterRef("pk")).order_by("-number")
        items = items.annotate(
            visible_number=Subquery(released.values("number")[:1])
        ).filter(visible_number__isnull=False)
    else:
        items = items.annotate(visible_number=F("number"))
    if nominal_mm:
        _valid("nominal_mm", nominal_mm)
        if nominal_mm in EMPTY:
            raise ValidationError("Enter a known nominal dimension.")
        items = items.filter(
            revisions__number=F("visible_number"),
            revisions__nominal_mm=Decimal(nominal_mm),
        )
    return [
        dict(
            id=r.pk,
            material_id=r.material_id,
            family=r.family,
            number=r.visible_number,
            status="approved" if public_view(role) else r.status,
        )
        for r in items.order_by("material_id")[:100]
    ]


@transaction.atomic
def stage(user, workspace, data):
    _require(user, workspace, ("steward",), cap="import")
    try:
        rows = read_workbook(data)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    for index, row in enumerate(rows, 2):
        incompatible = FAMILY_FIELDS["gasket" if row["family"] == "rod" else "rod"]
        for field in incompatible:
            if row.get(field, "") not in ("", "N/A"):
                raise ValidationError(
                    f"Row {index}: clear {field} or choose the matching family before uploading."
                )
    digest = sha256(data).hexdigest()
    batch, _ = ImportBatch.objects.get_or_create(
        workspace_id=workspace,
        sha256=digest,
        profile_version=PROFILE,
        defaults=dict(original=data, rows=rows, actor=user, mapping=list(HEADERS)),
    )
    return batch


def preview(user, workspace, batch_id):
    _require(user, workspace, ("steward",), cap="import")
    batch = get_object_or_404(ImportBatch, pk=batch_id, workspace_id=workspace)
    diagnostics = []
    can_confirm = batch.status == "staged"
    if can_confirm:
        ids = [row["material_id"] for row in batch.rows]
        existing = set(
            Item.objects.filter(
                workspace_id=workspace, material_id__in=ids
            ).values_list("material_id", flat=True)
        )
        for number, row in enumerate(batch.rows, 2):
            if row["material_id"] in existing:
                diagnostics.append(
                    {
                        "row": number,
                        "severity": "blocking",
                        "message": "This exact material identifier already exists in this workspace.",
                    }
                )
                can_confirm = False
            for message in _issues(row["family"], row, True, workspace):
                diagnostics.append(
                    {"row": number, "severity": "warning", "message": message}
                )
    return dict(
        id=batch.pk,
        rows=batch.rows,
        sha256=batch.sha256,
        status=batch.status,
        headers=batch.mapping,
        diagnostics=diagnostics,
        can_confirm=can_confirm,
    )


@transaction.atomic
def confirm(user, workspace, batch_id):
    _require(user, workspace, ("steward",), cap="import")
    batch = get_object_or_404(
        ImportBatch.objects.select_for_update(), pk=batch_id, workspace_id=workspace
    )
    if batch.status == "confirmed":
        return batch
    if batch.profile_version != PROFILE or batch.mapping != list(HEADERS):
        raise ValidationError(
            "The workbook mapping has changed. Stage it again under the current profile."
        )
    # A stable lock order prevents interleaving partially overlapping multi-item imports.
    for idx, row in sorted(
        enumerate(batch.rows, 2), key=lambda pair: pair[1]["material_id"]
    ):
        item = _insert(
            workspace, row["material_id"], row["family"], status="historical"
        )
        facts = {k: row[k] for k in HEADERS if k not in ("material_id", "family")}
        evidence = {
            k: {"source": "workbook", "batch": str(batch.pk), "row": idx} for k in facts
        }
        _new_revision(user, item, facts, evidence, False)
        _event(user, item, "imported")
    batch.status = "confirmed"
    batch.save(update_fields=["status"])
    return batch


def _publishing_role(user, workspace, audience):
    if audience not in ("internal", "customer"):
        raise PermissionDenied()
    return _require(
        user,
        workspace,
        ("steward",) if audience == "internal" else ("publisher", "steward"),
        cap="export_internal" if audience == "internal" else "export",
    )


@transaction.atomic
def publish(user, workspace, item_id, expected, audience="customer", profile_id=None):
    _publishing_role(user, workspace, audience)
    item = _lock(workspace, item_id)
    from .lifecycle import ensure_active
    ensure_active(item, "a new export")   # Session 23: existing exports stay downloadable as history
    rev = _head(item, expected)
    if item.status != "approved" or rev.issues:
        raise ValidationError(
            "Only the current approved revision is eligible for export."
        )
    approval = Approval.objects.filter(
        revision=rev, schema_version=SCHEMA, profile_version=PROFILE
    ).first()
    if not approval:
        raise ValidationError(
            "This approval does not match the active schema and export profile."
        )
    if audience == "internal":
        for field in (HEADERS if item.family in FAMILIES else ()):
            if field in PUBLIC_FIELDS or rev.facts.get(field, "") in EMPTY:
                continue
            if not rev.evidence.get(field, {}).get("verified_by"):
                raise ValidationError(
                    f"Verify {field} as steward, then submit the new revision for review before internal export."
                )
    profile = None
    if profile_id:
        from . import profiles
        profile = profiles.for_export(workspace, profile_id, item.family, audience, approval.family_version)
    version_label = profile.label if profile else PROFILE
    existing = Export.objects.filter(
        approval=approval, audience=audience, profile_version=version_label
    ).first()
    if existing:
        if not _export_visibility(existing, item.family, approval.family_version):
            raise ValidationError("Field visibility changed. Submit and approve a new revision before exporting again.")
        return existing
    fields = tuple(PUBLIC_FIELDS) if audience == "customer" else tuple(HEADERS)
    if item.family not in FAMILIES:
        from . import families
        fields = ("material_id", "family") + families.export_keys(
            item.family, ("public",) if audience == "customer" else ("public", "internal"), approval.family_version)
    row = {k: rev.facts.get(k, "") for k in fields}
    row.update(material_id=item.material_id, family=item.family)
    desc = _description(item.family, row, internal=audience == "internal", workspace=workspace,
                        version=approval.knowledge_version, family_version=approval.family_version)
    fields += ("short_description", "customer_description")
    row.update(short_description=desc["short"], customer_description=desc["long"])
    if audience == "internal":
        fields += ("internal_description",)
        row["internal_description"] = desc["internal"]
    allowed = None
    if item.family not in FAMILIES:
        from . import families
        allowed = {"material_id", "family", "short_description", "customer_description"} | set(
            families.export_keys(item.family, ("public",) if audience == "customer" else ("public", "internal"),
                                 approval.family_version))
        if audience == "internal":
            allowed.add("internal_description")
    headings = None
    if profile is not None:
        # Session 23 (D-126): the profile selects and orders permitted fields; the projection above is the ceiling.
        chosen = tuple(c["field"] for c in profile.columns)
        if set(chosen) - set(fields):
            raise ValidationError("This export profile uses a field this record may not export.")
        fields, headings, allowed = chosen, [c["heading"] for c in profile.columns], set(chosen)
    data = write_workbook([row], fields, allowed=allowed, headings=headings)
    export = Export.objects.create(
        approval=approval,
        actor=user,
        audience=audience,
        profile_version=version_label,
        profile=profile,
        mapping=list(fields),
        sha256=sha256(data).hexdigest(),
        payload=data,
        knowledge_version=approval.knowledge_version,
    )
    _event(user, item, "exported")
    return export


def _export_visibility(export, family, family_version):
    if export.profile_id is not None:
        # Session 25 (D-142): an export made with a versioned profile is re-checked against that profile's ceiling for
        # this audience (the fields a profile may ever select), never against the default contract's header list.
        # The ceiling already names the identity and description columns the audience may receive (the internal
        # description only for internal exports), so nothing is exempt from the check (continuation review).
        from . import profiles
        return set(export.mapping) <= set(profiles.ceiling(family, export.audience, family_version))
    if family in FAMILIES:
        return True
    from . import families

    access = ("public",) if export.audience == "customer" else ("public", "internal")
    allowed = families.export_keys(family, access, family_version)
    derived = {"material_id", "family", "short_description", "customer_description", "internal_description"}
    return set(export.mapping) - derived <= set(allowed)


def _export(user, workspace, export_id, lock=False):
    _require(user, workspace, ("publisher", "steward"))
    query = eligible_exports(workspace)
    if lock:
        query = query.select_for_update(of=("self",))
    export = get_object_or_404(query.select_related("approval__revision__item", "profile"), pk=export_id)
    _publishing_role(user, workspace, export.audience)
    # Session 25 (D-142): exports made with a versioned export profile (Session 23, D-126) carry that profile's label
    # and could never be downloaded; they are accepted when the profile belongs to this workspace and is the one named.
    profiled = export.profile_id is not None and export.profile.workspace_id == workspace and \
        export.profile_version == export.profile.label
    if ((export.profile_version != PROFILE and not profiled) or not _export_visibility(
            export, export.approval.revision.item.family, export.approval.family_version)):
        raise PermissionDenied()
    return export


@transaction.atomic
def release_file(user, workspace, export_id):
    """Return (filename, bytes) for an authorized release and record who retrieved it."""
    export = _export(user, workspace, export_id)
    rev = Revision.objects.select_related("item").get(approval=export.approval_id)
    Audit.objects.create(item=rev.item, actor=user, number=rev.number, kind="downloaded")
    # The name identifies audience and revision without carrying the free-text identifier. The revision is the one
    # the product page shows (counted from the first submission, D-204).
    name = f"datadesk-{export.audience}-revision-{revision_no(rev.item_id, rev.number)}-{str(export.pk)[:8]}.xlsx"
    return name, bytes(export.payload)


def download(user, workspace, export_id):
    return release_file(user, workspace, export_id)[1]


@transaction.atomic
def reconcile(user, workspace, export_id):
    export = _export(user, workspace, export_id, lock=True)
    if not export.reconciled:
        export.reconciled = True
        export.reconciled_at = timezone.now()
        export.reconciled_by = user
        export.save(update_fields=["reconciled", "reconciled_at", "reconciled_by"])
        rev = export.approval.revision
        Audit.objects.create(
            item=rev.item, actor=user, number=rev.number, kind="reconciled"
        )
    return export
