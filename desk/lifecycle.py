"""Session 23: governed product lifecycle and data-governance services (D-122 to D-125).

All four follow the same rules as the rest of DataDesk: services decide, the database guards, nothing is
deleted, every consequential decision is made by a person with the right capability, and a decision that
withdraws or vouches for something is made by someone other than the person who asked for it.

- Retirement (DD10/BR16): request -> independent approval -> retired; reinstatement the same way.
- Historical issues (DD22/BR19): recorded, assigned, resolved, accepted as an exception or closed; reopened.
- Duplicate decisions (BR04): a recorded disposition bound to the compared revisions and values.
- Product relationships (BR03): proposed -> independently confirmed -> ended.

The policy here is a conservative fictional-data default, provisional until a business confirms its own.
"""
import hashlib
import json
from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import services
from .models import (Audit, DuplicateDecision, IssueEvent, Item, ProductIssue, ProductRelation, Retirement,
                     Revision)

EDIT, APPROVE = "edit", "approve"


def _can(user, workspace, capability):
    role = services.role_for(user, workspace)
    return capability in services.caps_of(role) or (capability == EDIT and role in services.EDITORS) or (
        capability == APPROVE and role == "reviewer")


def _require(user, workspace, capability):
    if not _can(user, workspace, capability):
        raise PermissionDenied()


def _item(workspace, item_id, lock=False):
    query = Item.objects.select_for_update() if lock else Item.objects
    item = query.filter(pk=item_id, workspace_id=workspace).first()
    if item is None:
        raise PermissionDenied()      # never confirm that another business's product exists
    return item


def _audit(user, item, kind):
    Audit.objects.create(actor=user, item=item, number=item.number, kind=kind)


def _text(value, label, limit=300, required=False):
    value = (value or "").strip() if isinstance(value, str) else ""
    if required and not value:
        raise ValidationError(f"Enter {label}.")
    if len(value) > limit:
        raise ValidationError(f"Use at most {limit} characters for {label}.")
    return value


# ------------------------------------------------------------------------------------------------ retirement
def is_retired(item):
    return item.lifecycle == "retired"


def retired_notice(item):
    """Plain words for a withdrawn product, with its replacement when one was recorded."""
    if not is_retired(item):
        return ""
    decision = item.retirements.filter(status="approved", action="retire").order_by("-decided_at").first()
    if decision is None:
        return f"{item.material_id} has been withdrawn."
    text = (f"{item.material_id} was withdrawn from {decision.effective:%d %b %Y} "
            f"({Retirement.REASONS.get(decision.reason, decision.reason).lower()})")
    if decision.replacement_id:
        text += f"; its recorded replacement is {decision.replacement.material_id}"
    return text + "."


@transaction.atomic
def request_retirement(user, workspace, item_id, action, reason, note="", replacement="", effective=None):
    _require(user, workspace, EDIT)
    item = _item(workspace, item_id, lock=True)
    if action not in Retirement.ACTIONS:
        raise ValidationError("Choose withdraw or reinstate.")
    if reason not in Retirement.REASONS:
        raise ValidationError("Choose a reason from the list.")
    note = _text(note, "the note")
    if reason == "other" and not note:
        raise ValidationError("Explain the reason in the note.")
    release = services.latest_release(item)
    if action == "retire":
        if is_retired(item):
            raise ValidationError("This product is already withdrawn.")
        if release is None:
            raise ValidationError("Only an approved product can be withdrawn. A draft that was never approved can "
                                  "simply be left unsubmitted.")
        if item.status in ("draft", "review", "returned"):
            raise ValidationError("This product has an open revision. Finish or abandon that revision before "
                                  "withdrawing the product.")
    elif not is_retired(item):
        raise ValidationError("Only a withdrawn product can be reinstated.")
    other = None
    if replacement:
        if action != "retire":
            raise ValidationError("A replacement is recorded only when withdrawing a product.")
        other = Item.objects.filter(workspace_id=workspace, material_id=_text(replacement, "the replacement", 96)).first()
        if other is None or other.pk == item.pk:
            raise ValidationError("The replacement must be another product code in this business.")
        if is_retired(other) or services.latest_release(other) is None:
            raise ValidationError("The replacement must be an approved, active product.")
    if effective is None or effective == "":
        effective = timezone.localdate()
    elif isinstance(effective, str):
        try:
            effective = date.fromisoformat(effective)
        except ValueError:
            raise ValidationError("Enter the effective date as YYYY-MM-DD.") from None
    if item.retirements.filter(status="requested").exists():
        raise ValidationError("There is already an open request for this product.")
    request = Retirement.objects.create(
        workspace_id=workspace, item=item, action=action, reason=reason, note=note, replacement=other,
        effective=effective, revision=release, requested_by=user)
    _audit(user, item, "retirement_requested")
    return request


@transaction.atomic
def decide_retirement(user, workspace, request_id, approve, note=""):
    _require(user, workspace, APPROVE)
    request = Retirement.objects.select_for_update().filter(pk=request_id, workspace_id=workspace).first()
    if request is None:
        raise PermissionDenied()
    item = _item(workspace, request.item_id, lock=True)
    if request.status != "requested":
        raise ValidationError("This request has already been decided.")
    if request.requested_by_id == user.pk:
        raise PermissionDenied()      # independent decision, also enforced by a database constraint
    if type(approve) is not bool:
        raise ValidationError("Choose approve or decline.")
    note = _text(note, "the decision note")
    if not approve and not note:
        raise ValidationError("Give a reason for declining.")
    if approve and request.action == "retire" and item.status in ("draft", "review", "returned"):
        raise ValidationError("This product now has an open revision. Decline this request, or wait until the "
                              "revision is finished.")
    request.status = "approved" if approve else "declined"
    request.decided_by, request.decided_at, request.decision_note = user, timezone.now(), note
    request.save(update_fields=["status", "decided_by", "decided_at", "decision_note"])
    if approve:
        item.lifecycle = "retired" if request.action == "retire" else "active"
        item.save(update_fields=["lifecycle"])
        _audit(user, item, "retired" if request.action == "retire" else "reinstated")
    else:
        _audit(user, item, "retirement_declined")
    return request


@transaction.atomic
def cancel_retirement(user, workspace, request_id):
    request = Retirement.objects.select_for_update().filter(pk=request_id, workspace_id=workspace).first()
    if request is None or request.requested_by_id != user.pk:
        raise PermissionDenied()
    if request.status != "requested":
        raise ValidationError("This request has already been decided.")
    request.status, request.decided_at = "cancelled", timezone.now()
    request.save(update_fields=["status", "decided_at"])
    _audit(user, request.item, "retirement_cancelled")
    return request


def ensure_active(item, purpose):
    """Server-side refusal for work on a withdrawn product (new revisions, approval, new exports, reuse)."""
    if is_retired(item):
        raise ValidationError(f"{item.material_id} has been withdrawn, so it cannot be used for {purpose}. "
                              "An approver can reinstate it if that was a mistake.")


# ------------------------------------------------------------------------------------------------ issues
def _fingerprint(category, field, detail):
    return hashlib.sha256(json.dumps([category, field, detail], sort_keys=True).encode()).hexdigest()


@transaction.atomic
def record_issue(user, workspace, item_id, category, severity, description, *, field="", source="employee",
                 evidence=None, detail=None, revision_number=None):
    """Record one issue. The same finding (category, field, detail) never has two open copies: the existing open
    issue is returned instead."""
    if not (_can(user, workspace, EDIT) or _can(user, workspace, APPROVE)):
        raise PermissionDenied()
    item = _item(workspace, item_id, lock=True)
    if category not in ProductIssue.CATEGORIES or severity not in ProductIssue.SEVERITIES or \
            source not in ProductIssue.SOURCES:
        raise ValidationError("Choose a category, severity and source from the lists.")
    description = _text(description, "a description", required=True)
    field = _text(field, "the field", 24)
    revision = item.revisions.filter(number=revision_number or item.number).first()
    fingerprint = _fingerprint(category, field, detail if detail is not None else description.casefold())
    existing = item.data_issues.filter(fingerprint=fingerprint, status__in=ProductIssue.OPEN_STATES).first()
    if existing:
        return existing, False
    try:
        with transaction.atomic():
            issue = ProductIssue.objects.create(
                workspace_id=workspace, item=item, revision=revision, category=category, severity=severity,
                source=source, field=field, description=description, evidence=evidence or {},
                fingerprint=fingerprint, created_by=user)
    except IntegrityError:
        return item.data_issues.get(fingerprint=fingerprint, status__in=ProductIssue.OPEN_STATES), False
    IssueEvent.objects.create(issue=issue, actor=user, to_status="open", note="recorded")
    _audit(user, item, "issue_recorded")
    return issue, True


TRANSITIONS = {
    "open": {"under_review", "resolution_proposed", "resolved", "accepted", "closed"},
    "under_review": {"resolution_proposed", "resolved", "accepted", "closed", "open"},
    "resolution_proposed": {"resolved", "accepted", "closed", "under_review"},
    "resolved": {"open"}, "accepted": {"open"}, "closed": {"open"},
}
FINAL = {"resolved", "accepted", "closed"}


@transaction.atomic
def move_issue(user, workspace, issue_id, to_status, note="", assignee=None):
    """Move an issue through its lifecycle. Editors work on issues and propose resolutions; resolving, accepting or
    closing a BLOCKING issue needs approval permission and someone other than the person who proposed the
    resolution. Reopening needs a reason. Closing an issue never changes the record or its validation."""
    issue = ProductIssue.objects.select_for_update().filter(pk=issue_id, workspace_id=workspace).first()
    if issue is None:
        raise PermissionDenied()
    if to_status not in TRANSITIONS.get(issue.status, set()):
        raise ValidationError("That step isn't available for this issue now.")
    note = _text(note, "the note")
    editor, approver = _can(user, workspace, EDIT), _can(user, workspace, APPROVE)
    if not (editor or approver):
        raise PermissionDenied()
    if to_status in FINAL:
        if not note:
            raise ValidationError("Explain the resolution in the note.")
        if issue.severity == "blocking":
            if not approver:
                raise PermissionDenied()
            proposer = issue.events.filter(to_status="resolution_proposed").order_by("-pk").first()
            if proposer and proposer.actor_id == user.pk:
                raise PermissionDenied()
        issue.resolution = note
    if to_status == "open" and issue.status in FINAL and not note:
        raise ValidationError("Give a reason for reopening.")
    if to_status == "resolution_proposed" and not note:
        raise ValidationError("Describe the proposed resolution.")
    if assignee is not None:
        issue.assignee = assignee
    previous = issue.status
    issue.status = to_status
    try:
        with transaction.atomic():
            issue.save(update_fields=["status", "resolution", "assignee", "updated"])
    except IntegrityError:
        raise ValidationError("The same issue is already open for this product.") from None
    IssueEvent.objects.create(issue=issue, actor=user, from_status=previous, to_status=to_status, note=note)
    _audit(user, issue.item, "issue_updated")
    return issue


def open_issues(item):
    return list(item.data_issues.filter(status__in=ProductIssue.OPEN_STATES).order_by("severity", "created"))


def scan_item(user, workspace, item):
    """Record the current revision's validation findings and data-quality observations as issues (imported and
    historical records). Validation stays authoritative; this only gives each finding an owner and a history."""
    from .history_issues import findings
    created = 0
    revision = item.revisions.get(number=item.number)
    for finding in findings(item, revision):
        _issue, new = record_issue(user, workspace, item.pk, finding["category"], finding["severity"],
                                   finding["description"], field=finding.get("field", ""), source="scan",
                                   evidence=finding.get("evidence"), detail=finding.get("detail"))
        created += int(new)
    return created


# ------------------------------------------------------------------------------------------------ duplicates
COMPARED = ("classification", "grade", "nominal_mm", "outer_mm", "width_mm", "pack", "bore_mm", "thread",
            "length_mm", "material", "finish", "strength", "seal_type", "clearance", "seat_mm", "teeth")


def _comparison(a, b):
    keys = sorted((set(a) | set(b)) & set(COMPARED)) or sorted((set(a) | set(b)) - {"cost", "notes", "drawing",
                                                                                   "drawing_rev", "supplier",
                                                                                   "supplier_code"})
    matched = [k for k in keys if str(a.get(k, "")) == str(b.get(k, "")) and a.get(k) not in (None, "")]
    differing = [k for k in keys if str(a.get(k, "")) != str(b.get(k, ""))]
    fingerprint = hashlib.sha256(json.dumps([[k, a.get(k), b.get(k)] for k in keys], default=str).encode()).hexdigest()
    return matched, differing, fingerprint


@transaction.atomic
def decide_duplicate(user, workspace, item_id, other_code, decision, justification):
    if not (_can(user, workspace, EDIT) or _can(user, workspace, APPROVE)):
        raise PermissionDenied()
    item = _item(workspace, item_id, lock=True)
    other = Item.objects.filter(workspace_id=workspace, material_id=_text(other_code, "the other code", 96)).first()
    if other is None or other.pk == item.pk:
        raise ValidationError("Name another product code in this business.")
    if decision not in DuplicateDecision.DECISIONS:
        raise ValidationError("Choose a decision from the list.")
    justification = _text(justification, "a justification", required=True)
    mine = item.revisions.get(number=item.number)
    theirs = services.latest_release(other) or other.revisions.get(number=other.number)
    matched, differing, fingerprint = _comparison(mine.facts, theirs.facts)
    record = DuplicateDecision.objects.create(
        workspace_id=workspace, item=item, other=other, item_revision=mine.number, other_revision=theirs.number,
        matched=matched, differing=differing, fingerprint=fingerprint, decision=decision,
        justification=justification, actor=user)
    _audit(user, item, "duplicate_decided")
    return record


def standing_decision(item, other, item_facts, other_facts):
    """The latest decision for this pair that still applies: same compared values (fingerprint). A changed value
    makes the old decision stale, so the warning shows again."""
    _m, _d, fingerprint = _comparison(item_facts, other_facts)
    decision = DuplicateDecision.objects.filter(item=item, other=other).order_by("-created").first() or \
        DuplicateDecision.objects.filter(item=other, other=item).order_by("-created").first()
    if decision is None:
        return None, False
    if decision.item_id != item.pk:
        _m, _d, fingerprint = _comparison(other_facts, item_facts)
    return decision, decision.fingerprint == fingerprint


# ------------------------------------------------------------------------------------------------ relations
@transaction.atomic
def propose_relation(user, workspace, item_id, other_code, kind, note=""):
    _require(user, workspace, EDIT)
    item = _item(workspace, item_id, lock=True)
    other = Item.objects.filter(workspace_id=workspace, material_id=_text(other_code, "the other code", 96)).first()
    if other is None or other.pk == item.pk:
        raise ValidationError("Name another product code in this business.")
    if kind not in ProductRelation.KINDS:
        raise ValidationError("Choose a relationship from the list.")
    if ProductRelation.objects.filter(item=item, other=other, kind=kind, status__in=("proposed", "active")).exists():
        raise ValidationError("That relationship is already proposed or active.")
    relation = ProductRelation.objects.create(workspace_id=workspace, item=item, other=other, kind=kind,
                                              note=_text(note, "the note"), proposed_by=user)
    _audit(user, item, "relation_proposed")
    return relation


@transaction.atomic
def decide_relation(user, workspace, relation_id, action):
    _require(user, workspace, APPROVE)
    relation = ProductRelation.objects.select_for_update().filter(pk=relation_id, workspace_id=workspace).first()
    if relation is None:
        raise PermissionDenied()
    if action in ("confirm", "decline"):
        if relation.status != "proposed":
            raise ValidationError("This relationship has already been decided.")
        if relation.proposed_by_id == user.pk:
            raise PermissionDenied()
        relation.status = "active" if action == "confirm" else "declined"
        relation.decided_by, relation.decided_at = user, timezone.now()
        relation.save(update_fields=["status", "decided_by", "decided_at"])
        _audit(user, relation.item, "relation_confirmed" if action == "confirm" else "relation_ended")
    elif action == "end":
        if relation.status != "active":
            raise ValidationError("Only an active relationship can be ended.")
        relation.status, relation.ended_by, relation.ended_at = "ended", user, timezone.now()
        relation.save(update_fields=["status", "ended_by", "ended_at"])
        _audit(user, relation.item, "relation_ended")
    else:
        raise ValidationError("Choose confirm, decline or end.")
    return relation


def relations_of(item):
    """Active and proposed relationships in both directions, in plain words."""
    rows = []
    for r in ProductRelation.objects.filter(item=item, status__in=("proposed", "active")).select_related("other"):
        rows.append({"id": r.pk, "kind": ProductRelation.KINDS[r.kind], "code": r.other.material_id,
                     "other_id": r.other_id, "status": r.status, "note": r.note, "proposed_by": r.proposed_by_id})
    inverse = {"variant_of": "Has variant", "replaces": "Replaced by", "related": "Related product"}
    for r in ProductRelation.objects.filter(other=item, status__in=("proposed", "active")).select_related("item"):
        rows.append({"id": r.pk, "kind": inverse[r.kind], "code": r.item.material_id, "other_id": r.item_id,
                     "status": r.status, "note": r.note, "proposed_by": r.proposed_by_id})
    return rows
