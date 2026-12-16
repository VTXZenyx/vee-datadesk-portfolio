"""Runs one assistant turn: authorize, call the provider, execute tools, validate and store proposals.

Lifecycle: employee request -> provider plans tool calls -> authorized tools retrieve data ->
provider returns a structured result -> proposals are re-validated deterministically and stored
as pending -> the employee accepts or rejects them (proposals.decide) -> domain services save.
"""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F

from .. import services
from ..contract import validate_cell
from ..models import Conversation, Item, Message
from . import accounting, evidence, proposals
from .providers import AIConfig, ProviderUnavailable, State, _valid_text, checked_step, get_provider
from .structured import StructuredProvider
from .tools import ToolContext, call, describe

MAX_MESSAGES = 60


def start(user, workspace, item_id=None, *, submission=None):
    role = services._require(user, workspace, services.EDITORS)
    item = None
    if item_id:
        services.detail(user, workspace, item_id)  # authorizes and 404s outside the workspace
        item = Item.objects.get(pk=item_id, workspace_id=workspace)
    defaults = {"workspace_id": workspace, "user": user, "item": item, "provider": _provider_name()}
    if submission is None:
        return Conversation.objects.create(**defaults), role
    conversation, _ = Conversation.objects.get_or_create(pk=submission, defaults=defaults)
    if conversation.user_id != user.pk or conversation.workspace_id != workspace or conversation.item_id != item_id:
        raise PermissionDenied()
    return conversation, role


CARRIED_MESSAGES = 30


def full(conversation):
    return conversation.messages.count() >= MAX_MESSAGES


@transaction.atomic
def continue_from(user, workspace, old, submission=None):
    """Session 19 (Failure 9): a full conversation continues in a new one without losing work. The new conversation
    carries the draft link, the current results and search criteria, and the product plan with its reference; the
    employee's own messages since the plan started are copied verbatim (they are the evidence the plan's values
    bind to). Pending suggestions are not copied: they are prepared again from the carried evidence."""
    from .engine import _brief, _plan_messages, _search_is_newer, load_state
    role = services._require(user, workspace, services.EDITORS)
    old = Conversation.objects.select_for_update().get(pk=old.pk)
    if old.user_id != user.pk or old.workspace_id != workspace:
        raise PermissionDenied()
    state = load_state(old)
    new = Conversation.objects.create(workspace_id=workspace, user=user, item=old.item, provider=_provider_name())
    planned = dict(state.planned) if state.planned else None
    if state.pending_create and not planned:
        create = state.pending_create
        planned = {"family": create.family, "material_id": create.value, "start": None,
                   "reference": ({"id": str(create.reference.item_id), "material_id": create.reference.item.material_id,
                                  "number": create.reference.number, "family": create.reference.item.family}
                                 if create.reference_id else None)}
    if planned:
        last = old.messages.order_by("-pk").first()
        start = planned.get("start")
        if not start and state.pending_create:
            source = state.pending_create.source
            start = source.get("plan_start") or source.get("boundary", {}).get("identity", {}).get("message")
        copied = None
        evidence = _plan_messages(old, last, start)
        for message in evidence[-CARRIED_MESSAGES:]:
            made = Message.objects.create(conversation=new, author="employee", text=message.text,
                                          # Session 26 (S26-07): a value or code placed by a validated interpretation (the model's or
                                          # "make that 48") is part of the evidence; it is regrounded against the same text.
                                          data={"carried_plan_evidence": True, **({"interpreted": message.data["interpreted"]}
                                                if (message.data or {}).get("interpreted") else {})})
            copied = copied or made.pk
        planned["start"] = copied
    parts = ["This continues your previous conversation, which reached its length limit."]
    if state.draft:
        parts.append(f"We're still working on the draft {state.draft['material_id']}.")
    elif planned:
        reference = (planned.get("reference") or {}).get("material_id")
        parts.append("The new product plan is carried over" + (f" (reference {reference})" if reference else "")
                     + "; your messages about it are copied above so its values keep their evidence.")
        if state.pending_create:
            parts.append("Suggestions you hadn't applied are prepared again when you carry on.")
    if state.results:
        parts.append("The latest results are still here: " + ", ".join(
            _brief(r) if r.get("dimensions") else r["material_id"] for r in state.results[:3]) + ".")
    Message.objects.create(conversation=new, author="assistant", text=" ".join(parts), data={
        "intent": "resume", "continued_from": str(old.pk), "planned": planned, "results": state.results,
        "continuation_submission": str(submission) if submission else None, "search_criteria": state.criteria,
        "configured_search": state.configured_search, "restored_search": state.active_search,
        "continued_searches": state.searches[:8], "active_task": "search" if _search_is_newer(old) else "product",
        "suggestions": ["What's still missing?", "Carry on"]})
    return new, role


def _provider_name():
    try:
        return get_provider().name
    except ProviderUnavailable:
        return "unavailable"


def owned(user, workspace, conversation_id):
    services._require(user, workspace, services.EDITORS)
    try:
        return Conversation.objects.select_related("item").get(pk=conversation_id, workspace_id=workspace, user=user)
    except (Conversation.DoesNotExist, ValidationError, ValueError):
        raise PermissionDenied() from None


def draft_summary(user, workspace, conversation):
    if conversation.item_id is None:
        return None
    view = services.detail(user, workspace, conversation.item_id)
    return {"id": str(view["id"]), "material_id": view["material_id"], "family": view["family"],
            "number": view["number"], "status": view["status"]}


class TurnInProgress(Exception):
    """A concurrent turn already controls this conversation."""


def respond(user, workspace, conversation, text, *, submission=None, allow_continuation=False):
    """Handle one employee message. Replayed browser submissions can never run twice."""
    role = services._require(user, workspace, services.EDITORS)
    if conversation.user_id != user.pk or conversation.workspace_id != workspace:
        raise PermissionDenied()
    if submission is None:
        if allow_continuation and full(conversation):
            conversation, _ = continue_from(user, workspace, conversation)
        return _respond(user, workspace, conversation, text, role, None)

    # A browser turn can span transactions and an HTTPS request. Keep admission across commits,
    # without holding a transaction open during provider accounting.
    key = int.from_bytes(conversation.pk.bytes[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        if not cursor.fetchone()[0]:
            raise TurnInProgress()
    try:
        existing = list(conversation.messages.filter(submission=submission))
        if existing:
            if not any(m.author == "employee" and m.text == text.strip() for m in existing):
                raise ValidationError("This submission has already been used. Reload the conversation.")
            answer = next((m for m in existing if m.author == "assistant"), None)
            if answer is None:
                raise ValidationError("That request was interrupted. It was not sent again. Check your suggestions.")
            return answer
        conversation.refresh_from_db()
        if allow_continuation and full(conversation):
            continuation = Conversation.objects.filter(
                user=user, workspace_id=workspace, messages__data__continued_from=str(conversation.pk),
                messages__data__continuation_submission=str(submission),
            ).first()
            if continuation is None:
                continuation, _ = continue_from(user, workspace, conversation, submission)
            return respond(user, workspace, continuation, text, submission=submission)
        return _respond(user, workspace, conversation, text, role, submission)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def _respond(user, workspace, conversation, text, role, submission):
    from .query import turn_memo
    with turn_memo():
        return _respond_turn(user, workspace, conversation, text, role, submission)


def _respond_turn(user, workspace, conversation, text, role, submission):
    config = AIConfig.load()
    text = text.strip()
    if not _valid_text(text) or not text:
        raise ValidationError("Type a request for the assistant.")
    request_limit = config.max_request_chars
    if type(request_limit) is not int or not 1 <= request_limit <= 1000:
        request_limit = 1000
    if len(text) > request_limit:
        raise ValidationError(f"Keep requests under {request_limit} characters.")
    if conversation.messages.count() >= MAX_MESSAGES:
        raise ValidationError("This conversation is full. Start a new one from the product.")
    history_limit = config.max_history_messages
    if type(history_limit) is not int or not 0 <= history_limit <= 10:
        history_limit = 0
    history = list(conversation.messages.order_by("-pk").values("author", "text")[:history_limit])[::-1]
    employee = Message.objects.create(conversation=conversation, author="employee", text=text, submission=submission)
    ctx = ToolContext(user=user, workspace=workspace, role=role)
    if engine_enabled(workspace):
        return _respond_engine(ctx, conversation, employee, config)
    state = State(request=text, history=history, draft=draft_summary(user, workspace, conversation),
                  tools=describe(role))
    try:
        provider = get_provider(config)
        if isinstance(provider, StructuredProvider):
            step, calls = provider.run(ctx, employee, state)
        else:
            step, calls = _run_local(provider, ctx, state, config)
        reply = _store(ctx, conversation, state, step)[: min(2000, config.max_reply_chars)]
        conversation.tool_calls = F("tool_calls") + calls
        conversation.save(update_fields=["tool_calls", "updated"])
    except ProviderUnavailable as exc:
        reply = f"{exc} Your request was kept; the product form works as normal."
    return Message.objects.create(conversation=conversation, author="assistant", text=reply, submission=submission)


def engine_enabled(workspace):
    """The intent engine serves the synthetic pilot (extracted disclosure). The strict allowlist
    evaluation path and the demonstration keep their original behaviour."""
    from .disclosure import profile_for
    try:
        return profile_for(workspace).extracted
    except ProviderUnavailable:
        return False


def _respond_engine(ctx, conversation, employee, config):
    from . import engine
    from .structured import failure_code
    unavailable = None
    try:
        provider = get_provider(config)
    except ProviderUnavailable as exc:
        unavailable = failure_code(exc)
        provider = None
    if (provider is None and config.provider != "openai") or (provider and provider.name in ("disabled", "live")):
        text = ("The assistant is switched off. Use Create product and the catalogue; everything else works as "
                "normal.")
        return Message.objects.create(conversation=conversation, author="assistant", text=text,
                                      data={"intent": "off", "worded_by": "local"}, submission=employee.submission)
    wording = provider if isinstance(provider, StructuredProvider) else None
    try:
        text, data = engine.respond(ctx, conversation, employee, wording)
    except (ValidationError, PermissionDenied):
        raise
    except ProviderUnavailable as exc:
        text, data = ("I couldn't complete that request. Your product information is unchanged. You can try "
                      "again or continue manually."), {"intent": "error", "failure": failure_code(exc)}
    if unavailable:
        data.update(failure=unavailable, notice="AI isn't available right now. This answer comes from DataDesk.")
    conversation.save(update_fields=["updated"])
    return Message.objects.create(conversation=conversation, author="assistant", text=text, data=data,
                                  submission=employee.submission)


def _run_local(provider, ctx, state, config):
    step = checked_step(provider.next_step(state), config)
    while step.tool_calls:
        state.round += 1
        if state.round > config.max_tool_rounds:
            raise ProviderUnavailable("The assistant needed too many steps. Try a simpler request.")
        for tool_call in step.tool_calls:
            if len(state.results) >= config.max_tool_calls:
                raise ProviderUnavailable("The assistant requested too many lookups. Try a simpler request.")
            state.results.append((tool_call, call(ctx, tool_call.name, tool_call.arguments)))
        step = checked_step(provider.next_step(state), config)
    return step, len(state.results)


def _store(ctx, conversation, state, step):
    """Re-validate every candidate before storing it. Provider output is never trusted directly."""
    atomic = accounting.database_window(step.deadline) if isinstance(step, evidence.StructuredAnswer) else transaction.atomic()
    with atomic:
        return _store_locked(ctx, conversation, state, step)


def _store_locked(ctx, conversation, state, step):
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    expected_id = state.draft["id"] if state.draft else None
    current_id = str(conversation.item_id) if conversation.item_id else None
    if current_id != expected_id:
        raise ProviderUnavailable("The draft changed while the assistant was working. Ask again for fresh suggestions.")
    item = services._lock(ctx.workspace, conversation.item_id) if conversation.item_id else None
    if item and (item.number != state.draft["number"] or item.status != state.draft["status"]):
        raise ProviderUnavailable("The draft changed while the assistant was working. Ask again for fresh suggestions.")

    if isinstance(step, evidence.StructuredAnswer):
        accounting.remaining(step.deadline)
        create, fields, reply = evidence.prepare(ctx, conversation, item, step)
        if create and Item.objects.filter(workspace_id=ctx.workspace, material_id=create["value"]).exists():
            raise ProviderUnavailable("This material identifier already exists in this workspace.")
        extracted = step.handles is not None
        if create and extracted:
            # A different new-draft suggestion replaces the earlier pending one and its fields.
            older = conversation.proposals.filter(kind="create", status="pending")
            conversation.proposals.filter(kind="field", status="pending", draft_proposal__in=older).update(status="stale")
            older.update(status="stale")
        parent = proposals.store(conversation, "create", **create) if create else None
        for candidate in fields:
            attach = candidate.pop("draft_proposal", None) or parent
            base = item.number if item else None
            # The employee's latest value for a field replaces an earlier pending suggestion.
            if extracted:
                conversation.proposals.filter(kind="field", status="pending", field=candidate["field"],
                                              draft_proposal=attach, base_number=base).update(status="stale")
            proposals.store(conversation, "field", draft_proposal=attach, base_number=base, **candidate)
        accounting.remaining(step.deadline)
        return reply

    reply = step.reply
    draft_proposal = None
    if step.create is not None:
        if item:
            raise ProviderUnavailable("This conversation already has a draft.")
        draft_proposal = _store_create(ctx, conversation, step.create)
        if draft_proposal.status == "invalid":
            return f"{reply}\nThe new draft cannot be proposed: {draft_proposal.problem}"
    if not step.updates_from or not (item or draft_proposal):
        return reply

    family = item.family if item else draft_proposal.family
    base_number = item.number if item else None
    result = next((r for c, r in reversed(state.results) if c.name == step.updates_from), {})
    if (result.get("product_id"), result.get("revision"), result.get("family")) != (
        current_id, base_number, family
    ):
        raise ProviderUnavailable("The suggestions did not match the draft. Ask again for fresh suggestions.")
    for candidate in result["candidates"]:
        if not candidate["ok"]:
            continue
        checked = proposals.check_update(ctx, family, item, {
            "field": candidate["field"], "value": candidate["value"], "origin": candidate["origin"],
            "source_product_id": candidate.get("source", {}).get("product_id", "")})
        if checked["ok"] and checked["source"] == candidate["source"]:
            proposals.store(conversation, "field", field=checked["field"], value=checked["value"],
                            origin=checked["origin"], source=checked["source"],
                            base_number=base_number, draft_proposal=draft_proposal)
    return reply


def _store_create(ctx, conversation, create):
    material_id, family = create.get("material_id", ""), create.get("family", "")
    reference = None
    problem = ""
    try:
        validate_cell("material_id", material_id)
        validate_cell("family", family)
    except ValueError as exc:
        problem = str(exc)
    if not problem and Item.objects.filter(workspace_id=ctx.workspace, material_id=material_id).exists():
        problem = "This material identifier already exists in this workspace."
    if not problem and create.get("reference_product_id"):
        source = proposals._released_source(ctx.workspace, create["reference_product_id"], family)
        if source is None:
            problem = "The named reference has no approved revision in this family."
        else:
            reference = source
    return proposals.store(
        conversation, "create", value=material_id, family=family, reference=reference,
        origin="reused" if reference else "supplied",
        source={"material_id": reference.item.material_id, "revision": reference.number} if reference else {},
        status="invalid" if problem else "pending", problem=problem[:200],
    )
