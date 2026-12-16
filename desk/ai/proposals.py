"""Typed candidate changes and their employee-controlled lifecycle.

pending -> accepted | rejected      (employee decision)
pending -> stale                    (the draft moved to a newer revision first)
invalid                             (failed deterministic validation when proposed)

An accepted field proposal is applied with services.save() against the exact revision it was
proposed for and is saved *unverified*: the employee must still verify the facts before
submission. A create proposal goes through services.create() with the exact reference revision.
"""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .. import services
from ..contract import REUSE_FIELDS, validate_cell
from ..models import Conversation, Item, Proposal
from .evidence import revalidate
from .providers import ProviderUnavailable
from .tools import ToolContext


def check_update(ctx, family, item, update):
    """Deterministically validate one candidate. Returns {field, value, origin, ok, problem, source}."""
    field, value, origin = update["field"], update["value"], update["origin"]
    result = {"field": field, "value": value, "origin": origin, "ok": False, "problem": "", "source": {}}
    permitted = services._fields(ctx.role, family) if "edit" in services.caps_of(ctx.role) else ()
    if field not in permitted:
        result["problem"] = "This field cannot be proposed for your role or this product family."
        return result
    if family not in services.FAMILIES:
        return _check_configured(ctx, family, item, update, result)
    try:
        validate_cell(field, value)
    except ValueError as exc:
        result["problem"] = str(exc).split(": ", 1)[-1].capitalize()
        return result
    if origin == "imported" and field not in ("nominal_mm", "outer_mm", "width_mm", "pack", "supplier"):
        result["problem"] = "Only dimensions, pack quantity and supplier reference may come from a supplier document."
        return result
    if origin == "reused":
        if field not in REUSE_FIELDS:
            result["problem"] = "Only classification and material grade may be reused from a reference."
            return result
        source = _released_source(ctx.workspace, update.get("source_product_id", ""), family)
        if source is None or source.facts.get(field) != value:
            result["problem"] = "The value does not match an approved revision of the named reference."
            return result
        result["source"] = {"product_id": str(source.item_id), "material_id": source.item.material_id,
                            "revision": source.number}
    if item is not None:
        head = item.revisions.get(number=item.number)
        if head.facts.get(field, "") == value:
            result["problem"] = "The draft already holds this value."
            return result
    result["ok"] = True
    return result


def _check_configured(ctx, family, item, update, result):
    """Configured families: the family definition is the validator (type, unit, allowed values)."""
    from .. import families
    field, value, origin = update["field"], update["value"], update["origin"]
    problem = families.check(family, field, value)
    if problem:
        result["problem"] = problem
        return result
    if origin not in ("supplied", "reused", "imported"):
        result["problem"] = "Configured product families accept values from your messages, an approved reference or a supplier document."
        return result
    if origin == "imported" and field in families.field_keys(family, ("restricted",)):
        result["problem"] = "Restricted values are never taken from supplier documents."
        return result
    if origin == "reused":
        if field not in families.reuse_fields(family):
            result["problem"] = "This field is never copied from a reference."
            return result
        source = _released_source(ctx.workspace, update.get("source_product_id", ""), family)
        if source is None or source.facts.get(field) != value:
            result["problem"] = "The value does not match an approved revision of the named reference."
            return result
    if item is not None and item.revisions.get(number=item.number).facts.get(field, "") == value:
        result["problem"] = "The draft already holds this value."
        return result
    result["ok"] = True
    return result


def _released_source(workspace, product_id, family):
    try:
        item = Item.objects.get(pk=product_id, workspace_id=workspace, family=family)
    except (Item.DoesNotExist, ValueError, ValidationError):
        return None
    return services.latest_release(item)


def store(conversation, kind, **values):
    return Proposal.objects.create(conversation=conversation, kind=kind, **values)


@transaction.atomic
def refresh(conversation):
    """Mark pending field proposals stale once their draft has moved on. Returns current proposals."""
    conversation.item_id = Conversation.objects.select_for_update().values_list("item_id", flat=True).get(
        pk=conversation.pk
    )
    pending_fields = conversation.proposals.filter(kind="field", status="pending")
    item = conversation.item
    if item is not None:
        item.refresh_from_db(fields=["number"])
        pending_fields.exclude(base_number=item.number).update(status="stale")
    else:
        # Older pending fields have no trustworthy link to a specific create suggestion.
        pending_fields.filter(Q(draft_proposal__isnull=True) | ~Q(draft_proposal__status="pending")).update(
            status="stale"
        )
    return list(conversation.proposals.select_related("draft_proposal").order_by("pk"))


@transaction.atomic
def decide(user, workspace, conversation, accepted_ids):
    """Accept the selected pending proposals and reject the rest, applying accepted ones via services."""
    role = services._require(user, workspace, services.EDITORS)
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    if conversation.user_id != user.pk or conversation.workspace_id != workspace:
        raise PermissionDenied()
    pending = list(conversation.proposals.select_for_update().filter(status="pending").order_by("pk"))
    accepted_ids = set(accepted_ids)
    chosen = [p for p in pending if p.pk in accepted_ids]
    if len(chosen) != len(accepted_ids):
        raise ValidationError("Some suggestions are no longer pending. Reload the conversation and choose again.")
    now = timezone.now()
    creates = [p for p in chosen if p.kind == "create"]
    fields = [p for p in chosen if p.kind == "field"]
    if len(creates) > 1:
        raise ValidationError("Select only one new draft.")
    if len({p.field for p in fields}) != len(fields):
        raise ValidationError("Select only one suggestion per field.")
    ctx = ToolContext(user, workspace, role)
    item = None
    if creates:
        if conversation.item_id:
            raise ValidationError("This conversation already has a draft.")
        proposal = creates[0]
        if any(p.draft_proposal_id != proposal.pk or p.base_number is not None for p in fields):
            raise ValidationError("Select field suggestions that belong to the selected draft.")
        binding = _check_binding(ctx, proposal, proposal.family)
        reference = proposal.reference
        item = services.create(
            user, workspace, proposal.value, proposal.family,
            reference_id=reference.item_id if reference else None,
            reference_number=reference.number if reference else None,
            _assistant_reference={"proposal": proposal.pk, "result": binding["reference"]["result"]}
            if binding and reference else None,
            # Values the employee is changing in this same step: dependent values are not copied (D-75).
            changing=[p.field for p in fields if p.origin != "reused"],
        )
        conversation.item = item
        conversation.save(update_fields=["item", "updated"])
        Proposal.objects.filter(pk__in=[p.pk for p in fields]).update(base_number=item.number)
    elif fields:
        if conversation.item_id is None:
            raise ValidationError("Select the new draft together with its field suggestions.")
        item = services._lock(workspace, conversation.item_id)
        if any(p.base_number != item.number or p.draft_proposal_id for p in fields):
            raise ValidationError("The draft changed after these suggestions were made. Ask again for fresh suggestions.")
    if fields:
        values = {p.field: p.value for p in fields}
        evidence = {}
        for p in fields:
            entry = {"source": "employee", "actor": user.pk, "revision": item.number + 1,
                     "assistant_proposal": p.pk}
            binding = _check_binding(ctx, p, item.family)
            if binding is not None:
                entry["assistant_evidence"] = binding
            if (p.source or {}).get("interpreted"):
                entry["assistant_interpreted"] = True      # Session 31 (D-197): the saved source says the AI read it
            if p.origin == "imported":
                bound = p.source.get("boundary", {})
                entry.update(source="supplier document", document=bound.get("document"), row=bound.get("row"),
                             name=p.source.get("document", ""))
            if p.origin == "reused":
                source = _released_source(workspace, p.source.get("product_id"), item.family)
                if source is None or source.number != p.source.get("revision") or source.facts.get(p.field) != p.value:
                    raise ValidationError("An approved reference changed. Ask again for fresh suggestions.")
                entry.update(source="approved reference", item=str(source.item_id), revision=source.number)
            evidence[p.field] = entry
        _check_supplier_context(workspace, item, values, evidence)
        # Session 31 (D-200): verification is per value. Applying suggestions leaves values it does not change as verified
        # as they were; every value it sets or changes is saved unverified.
        head = item.revisions.get(number=item.number)
        keep = [k for k, v in head.evidence.items() if isinstance(v, dict) and v.get("verified_by")
                and k in services._fields(role, item.family) and k not in values]
        services.save(user, workspace, item.pk, item.number, values, False, _evidence=evidence, verified_fields=keep)
    Proposal.objects.filter(pk__in=[p.pk for p in chosen]).update(status="accepted", decided_by=user, decided_at=now)
    Proposal.objects.filter(pk__in=[p.pk for p in pending if p not in chosen]).update(
        status="rejected", decided_by=user, decided_at=now)
    return role


def _check_supplier_context(workspace, item, selected, evidence):
    """A still-confirmed row must agree with the draft that would result from this selection."""
    references = {(entry["document"], entry["row"]) for entry in evidence.values()
                  if entry.get("source") == "supplier document"}
    if not references:
        return
    from .. import sources

    facts = {**item.revisions.get(number=item.number).facts, **selected}
    if item.family in services.FAMILIES:
        # Only fields this family has: a rod seal row's pack quantity is not a rod seal fact (Session 17).
        applicable = set(sources.USABLE) & {*services.COMMON, *services.FAMILY_FIELDS[item.family]}
    else:
        applicable = set(facts)
    for document, row_number in references:
        row = sources.confirmed_row(workspace, document, row_number)
        if row is None and sources.superseded_note(workspace, document):
            raise ValidationError(sources.superseded_note(workspace, document) + " Ask again for suggestions "
                                  "from the current document.")
        from ..models import SourceDocument
        name = SourceDocument.objects.filter(pk=document).values_list("name", flat=True).first() or ""
        if row is None or sources.builtin_family(row, name) not in ("", item.family):
            raise ValidationError("The supplier row no longer applies to this product.")
        # S18-F22: a value the employee deliberately changed relative to the row ("1 mm narrower than the supplier
        # says") resolves the difference explicitly; any other disagreement still blocks (BR08).
        resolved = {f for f, e in evidence.items() if (e.get("assistant_evidence") or {}).get("kind") == "relative"}
        # Session 20 (D-96): DataDesk showed this row's value for the field as a suggestion and the employee replaced
        # it with their own value in a later message. That is an explicit resolution too.
        resolved |= _replaced_supplier_values(evidence, document, row_number, row["values"])
        if any(field in applicable and field not in resolved and facts.get(field, "") not in services.EMPTY
               and value not in services.EMPTY
               and not sources.same_value(field, facts[field], value) for field, value in row["values"].items()):
            raise ValidationError("A supplier row disagrees with the current draft. Deselect its suggestions "
                                  "and check the supplier documents again.")


def _replaced_supplier_values(evidence, document, row_number, row_values=None):
    """Fields whose shown supplier value the employee deliberately replaced (D-96, strengthened in Session 21).

    Counts only when the chosen value is the employee's own statement: a value located in their message text
    (never a model interpretation), in a message that is not a question, made after DataDesk suggested this
    row's value for the same field. The override is recorded in the saved evidence so review and audit see it.
    Verification and independent approval are unchanged."""
    import re
    from ..models import Message, Proposal
    replaced = set()
    for field, entry in evidence.items():
        chosen_pk = entry.get("assistant_proposal")
        if entry.get("source") == "supplier document" or not chosen_pk:
            continue
        chosen = Proposal.objects.filter(pk=chosen_pk).first()
        boundary = (chosen.source or {}).get("boundary", {}) if chosen else {}
        # Session 29 (D-192): owner-configured families record the employee's value as an exact span of their message too ("schema").
        if not chosen or chosen.origin != "supplied" or boundary.get("kind") not in ("employee", "schema") or not boundary.get("span"):
            continue
        message = Message.objects.filter(pk=boundary.get("message"), author="employee").first()
        if message is None or re.search(r"\?\s*$", message.text) or re.match(
                r"\s*(?:is|isn't|does|doesn't|did|what|which|why|should|could|can)\b", message.text, re.I):
            continue
        supplier = Proposal.objects.filter(
            conversation_id=chosen.conversation_id, kind="field", field=field, origin="imported", status="stale",
            pk__lt=chosen.pk, source__boundary__document=str(document), source__boundary__row=row_number).first()
        if supplier is not None:
            supplier_value, basis = supplier.value, "employee replaced the shown supplier value"
        else:
            # Session 28: "use the 20 one but a pack of 25, not their 50", "5.5 wide whatever the sheet says": the same message rejects
            # the row's own value for this field. Still only the employee's own words; the supplier value is kept in the evidence.
            row_value = str((row_values or {}).get(field, "")).strip()
            explicit = row_value and re.search(
                rf"\b(?:not|instead\s+of|rather\s+than)\s+(?:the\s+|their\s+|the\s+supplier'?s\s+|the\s+sheet'?s\s+)?{re.escape(row_value)}(?![\d.])",
                message.text, re.I)
            if not explicit and not re.search(r"\b(?:whatever|not\s+what|regardless\s+of\s+what)\s+(?:the\s+)?(?:sheet|supplier|list|document|row)\s+says\b",
                                              message.text, re.I):
                continue
            supplier_value, basis = row_value, "employee rejected the supplier value in the same message"
        replaced.add(field)
        entry["resolved_supplier_difference"] = {
            "document": str(document), "row": row_number, "supplier_value": supplier_value,
            "employee_value": chosen.value, "message": message.pk, "basis": basis}
    return replaced


def _check_binding(ctx, proposal, family):
    try:
        return revalidate(ctx, proposal, family)
    except ProviderUnavailable:
        if proposal.origin == "imported":
            from .. import sources
            note = sources.superseded_note(ctx.workspace, proposal.source.get("boundary", {}).get("document"))
            if note:
                raise ValidationError(note + " Ask again for suggestions from the current document.") from None
        raise ValidationError("The evidence is no longer available for this suggestion. Ask again for fresh suggestions.") from None
