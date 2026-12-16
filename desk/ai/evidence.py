"""Issue and verify exact claim references for the structured assistant."""
import re
from dataclasses import dataclass

from .. import services
from ..contract import REUSE_FIELDS, validate_cell
from ..models import Message
from .disclosure import (
    EVIDENCE, INVALID, MANUAL, PHYSICAL, approved_record, copied_values, permits, profile_for, require_current_scope,
    required_fields,
)
from .extract import LOCAL_FIELDS, extract, field_of
from .providers import ProviderUnavailable, _valid_text

CREATE = re.compile(r"Create a (manufactured rod seal|purchased gasket)(?: similar to ([^\s;]+))?\.?")
COMPARE = re.compile(r"Compare ([^\s;]+) and ([^\s;]+)")
REFERENCE_REQUEST = re.compile(r"(?:Find product|Reuse the classification and grade from) ([^\s;]+)")
FIELD_NAMES = {
    "identifier": "material_id", "nominal diameter": "nominal_mm", "outer diameter": "outer_mm",
    "width": "width_mm", "pack": "pack", "reference": "reference",
}
ENTRY = re.compile(r"(identifier|nominal diameter|outer diameter|width|pack|reference): (.+)")
FAMILY_NAMES = {"manufactured rod seal": "rod", "purchased gasket": "gasket"}


def employee_claims(text):
    """Recognize whole, explicit clauses rather than matching substrings or converting units."""
    reference = REFERENCE_REQUEST.fullmatch(text)
    if reference:
        try:
            validate_cell("material_id", reference[1])
        except ValueError:
            return {}
        return {"reference": {"id": "reference", "value": reference[1], "span": list(reference.span(1))}}
    comparison = COMPARE.fullmatch(text)
    if comparison:
        if comparison[1] == comparison[2]:
            return {}
        for value in comparison.groups():
            try:
                validate_cell("material_id", value)
            except ValueError:
                return {}
        return {f"compare_{i}": {"id": f"compare_{i}", "value": comparison[i], "span": list(comparison.span(i))}
                for i in (1, 2)}
    claims = {}
    offset = 0
    for raw in text.split(";"):
        part = raw.strip()
        start = offset + len(raw) - len(raw.lstrip())
        offset += len(raw) + 1
        create = CREATE.fullmatch(part)
        if create:
            if "family" in claims or (create[2] and "reference" in claims):
                return {}
            claims["family"] = {"id": "family", "value": FAMILY_NAMES[create[1]],
                                "span": [start + create.start(1), start + create.end(1)]}
            if create[2]:
                try:
                    validate_cell("material_id", create[2])
                except ValueError:
                    return {}
                claims["reference"] = {"id": "reference", "value": create[2],
                                       "span": [start + create.start(2), start + create.end(2)]}
            continue
        entry = ENTRY.fullmatch(part)
        if not entry:
            return {}
        field = FIELD_NAMES[entry[1]]
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?) mm", entry[2]) if field in PHYSICAL[:-1] else None
        value = match[1] if match else entry[2]
        if field in claims or (field in PHYSICAL[:-1] and not match) or value in services.EMPTY:
            return {}
        try:
            validate_cell("material_id" if field == "reference" else field, value)
        except ValueError:
            return {}
        value_start = start + entry.start(2)
        claims[field] = {"id": field, "value": value, "span": [value_start, value_start + len(value)]}
    return claims


@dataclass
class StructuredAnswer:
    target: str
    message: object
    issued: dict
    data: dict
    deadline: float
    history: list = None          # Extracted mode: earlier employee messages, most recent first.
    handles: dict = None          # Extracted mode: wire claim handle -> (message, claim key).


def claims_for(profile, text):
    return extract(text)["claims"] if profile.extracted else employee_claims(text)


def _find(profile, claims, field, value, text=""):
    if not profile.extracted:
        claim = claims.get(field)
        return claim if claim and claim["value"] == value else None
    roles = ("reference", "mention", "compare") if field == "reference" else (field,)
    found = next((c for key, c in claims.items() if field_of(key) in roles and c["value"] == value), None)
    if found is None and field == "material_id" and text.strip() == value:
        # A reply that is only the code, given when the assistant asked for the product code.
        found = next((c for key, c in claims.items() if field_of(key) == "mention" and c["value"] == value), None)
    return found


def _employee(message, profile, field, value):
    claims = claims_for(profile, message.text)
    if profile.extracted and (getattr(message, "data", None) or {}).get("interpreted"):
        # Session 22: the message's validated model interpretation, regrounded against its stored text.
        from .interpretation import claims_of
        claims = claims_of(message, message.conversation.workspace_id)
    claim = _find(profile, claims, field, value, message.text) if permits(profile, message.text) else None
    if not claim:
        raise ProviderUnavailable(EVIDENCE)
    return {"kind": "employee", "message": message.pk, "field": field,
            "span": claim["span"], "value": value}


def _approved(ctx, profile, family, issued, result_id):
    evidence = issued.get(result_id, {}) if isinstance(result_id, str) else {}
    if evidence.get("kind") != "approved" or evidence.get("family") != family:
        raise ProviderUnavailable(EVIDENCE)
    source = approved_record(ctx, profile, evidence["product"], evidence["revision"])
    if source is None or copied_values(ctx, source) != evidence["facts"]:
        raise ProviderUnavailable(EVIDENCE)
    return source, {**evidence, "result": result_id}


def prepare(ctx, conversation, item, answer):
    """Build only evidence-backed candidates for the already locked conversation and draft."""
    profile = profile_for(ctx.workspace)
    if profile.extracted:
        return prepare_extracted(ctx, conversation, item, answer, profile)
    message, data = answer.message, answer.data
    require_current_scope(ctx)
    if (message.conversation_id != conversation.pk or message.author != "employee"
            or message.text not in profile.messages):
        raise ProviderUnavailable(EVIDENCE)
    if data["target"] != answer.target:
        raise ProviderUnavailable(EVIDENCE)
    create = data["create"]
    claims = employee_claims(message.text)
    if item is not None and (create is not None or (data["fields"] and {"family", "material_id"} & claims.keys())):
        raise ProviderUnavailable(EVIDENCE)
    family = item.family if item else None
    new = None
    if create is not None:
        if not isinstance(create, dict) or set(create) != {"material_id", "family", "reference"}:
            raise ProviderUnavailable(INVALID)
        family = create["family"]
        material_id = create["material_id"]
        identity = _employee(message, profile, "material_id", material_id)
        route = _employee(message, profile, "family", family)
        reference = create["reference"]
        requested = claims.get("reference")
        evidence = {"identity": identity, "route": route}
        source = None
        if reference is not None:
            source, reference_evidence = _approved(ctx, profile, family, answer.issued, reference)
            evidence["reference"] = reference_evidence
            evidence["reference_claim"] = _employee(message, profile, "reference", source.item.material_id)
        elif requested:
            raise ProviderUnavailable(EVIDENCE)
        new = {"family": family, "value": material_id, "reference": source,
               "origin": "reused" if source else "supplied",
               "source": {"boundary": evidence, **(
                   {"material_id": source.item.material_id, "revision": source.number} if source else {}
               )}}
    if data["fields"] and not (item or new):
        raise ProviderUnavailable(EVIDENCE)
    question_family = family or claims.get("family", {}).get("value")
    questions = data["questions"]
    if (any(not isinstance(q, str) for q in questions) or len(set(questions)) != len(questions)
            or any(q not in required_fields(question_family) for q in questions if question_family)
            or (questions and not question_family)):
        raise ProviderUnavailable(INVALID)

    from .proposals import check_update
    fields = {}
    for candidate in data["fields"]:
        if not isinstance(candidate, dict) or set(candidate) != {"field", "value", "evidence"}:
            raise ProviderUnavailable(INVALID)
        field, value, evidence = candidate["field"], candidate["value"], candidate["evidence"]
        if (not _valid_text(field) or not _valid_text(value) or field in fields
                or field in questions or not isinstance(evidence, dict)):
            raise ProviderUnavailable(INVALID)
        if set(evidence) == {"claim"} and field in PHYSICAL and evidence["claim"] == field:
            binding = _employee(message, profile, field, value)
            update = {"field": field, "value": value, "origin": "supplied"}
        elif set(evidence) == {"result"} and field in REUSE_FIELDS and item:
            source, binding = _approved(ctx, profile, family, answer.issued, evidence["result"])
            if binding["facts"].get(field) != value or claims.get("reference", {}).get("value") != source.item.material_id:
                raise ProviderUnavailable(EVIDENCE)
            binding = {k: v for k, v in binding.items() if k != "facts"}
            binding.update(field=field, value=value)
            update = {"field": field, "value": value, "origin": "reused", "source_product_id": str(source.item_id)}
        else:
            raise ProviderUnavailable(EVIDENCE)
        checked = check_update(ctx, family, item, update)
        if not checked["ok"] or (checked["origin"] == "reused" and checked["source"]["revision"] != binding["revision"]):
            raise ProviderUnavailable(EVIDENCE)
        fields[field] = {"field": field, "value": value, "origin": checked["origin"],
                         "source": {**checked["source"], "boundary": binding}, "family": family}
    reply = "\n".join([data["reply"], *(f"Can you confirm the {services.TERMS[q]}?" for q in questions)])
    return new, list(fields.values()), reply


def _check_accepted_suggestion(proposal, identity):
    """Continuation: a code the employee accepted from DataDesk's own next-free-code suggestion. Both stored messages are
    re-read: DataDesk's message in this conversation suggested exactly this code, and the employee's next message
    accepted it. Nothing provider-supplied is trusted."""
    from .intent import USE_SUGGESTED_CODE
    suggested = Message.objects.filter(pk=identity.get("suggested_in"), conversation=proposal.conversation,
                                       author="assistant").first()
    accepted = Message.objects.filter(pk=identity.get("message"), conversation=proposal.conversation,
                                      author="employee").first()
    code = ((suggested.data or {}).get("suggested_code") or {}).get("code") if suggested else None
    between = suggested and accepted and proposal.conversation.messages.filter(
        author="assistant", pk__gt=suggested.pk, pk__lt=accepted.pk).exists()
    if (not suggested or not accepted or suggested.pk >= accepted.pk or between or code != proposal.value
            or identity.get("value") != proposal.value or not USE_SUGGESTED_CODE.search(accepted.text)):
        raise ProviderUnavailable(EVIDENCE)


def revalidate(ctx, proposal, family):
    """Recheck a persisted binding without trusting provider-supplied identifiers."""
    binding = proposal.source.get("boundary")
    if binding is None:
        return None
    profile = profile_for(ctx.workspace)

    def check_message(evidence, field, value):
        message = Message.objects.filter(pk=evidence["message"], conversation=proposal.conversation,
                                         author="employee").first()
        if message is None or _employee(message, profile, field, value) != evidence:
            raise ProviderUnavailable(EVIDENCE)

    if proposal.kind == "create":
        if binding["identity"].get("kind") == "accepted_suggestion":
            _check_accepted_suggestion(proposal, binding["identity"])
        else:
            check_message(binding["identity"], "material_id", proposal.value)
        route = binding["route"]
        if route.get("kind") == "reference" and profile.extracted:
            # The family was not typed: it is the family of the approved reference the employee chose.
            if (not proposal.reference_id or route.get("family") != family
                    or route.get("product") != str(proposal.reference.item_id)):
                raise ProviderUnavailable(EVIDENCE)
        elif route.get("kind") == "schema-family":
            _check_schema_family(proposal, route, family)
        elif route.get("kind") == "source-family":
            _check_source_family(ctx, route, family)
        elif route.get("kind") == "shown-family":
            _check_shown_family(proposal, route, family)
        else:
            check_message(route, "family", family)
        if proposal.reference_id:
            reference = binding["reference"]
            source = approved_record(ctx, profile, reference["product"], reference["revision"])
            if source is None or source.pk != proposal.reference_id or copied_values(ctx, source) != reference["facts"]:
                raise ProviderUnavailable(EVIDENCE)
            if "reference_claim" in binding or not profile.extracted:
                check_message(binding["reference_claim"], "reference", source.item.material_id)
            elif binding.get("reference_basis") == "selected by employee":
                # Chosen in this conversation from products DataDesk showed (e.g. "use the second one").
                if not Message.objects.filter(pk=binding.get("reference_choice"), conversation=proposal.conversation,
                                              author="employee").exists():
                    raise ProviderUnavailable(EVIDENCE)
            elif binding.get("reference_basis") != "local retrieval":
                raise ProviderUnavailable(EVIDENCE)
        return binding

    if proposal.family != family:
        raise ProviderUnavailable(EVIDENCE)
    if family not in MANUAL or binding.get("kind") == "relative":
        return _revalidate_configured(ctx, proposal, family, binding)
    local = profile.extracted and proposal.field in LOCAL_FIELDS
    if binding["kind"] == "interpreted" and proposal.origin == "supplied" and profile.extracted:
        # The model chose the field; the value must be exactly what the employee typed at that position.
        message = Message.objects.filter(pk=binding.get("message"), conversation=proposal.conversation,
                                         author="employee").first()
        start, end = (binding.get("span") or [0, 0])[:2]
        from .engine import _plain_millimetres
        if (message is None or proposal.field not in PHYSICAL or binding.get("value") != proposal.value
                or message.text[start:end] != proposal.value or not _plain_millimetres(message.text, proposal.value)):
            raise ProviderUnavailable(EVIDENCE)
        return binding
    if binding["kind"] == "source" and proposal.origin == "imported" and profile.extracted:
        from ..sources import row_value
        if (binding.get("field") != proposal.field or binding.get("value") != proposal.value
                or row_value(ctx.workspace, binding.get("document"), binding.get("row"), proposal.field) != proposal.value):
            raise ProviderUnavailable(EVIDENCE)
        return binding
    if binding["kind"] == "employee" and proposal.origin == "supplied" and (
            proposal.field in PHYSICAL or local or (profile.extracted and proposal.field in REUSE_FIELDS)):
        check_message(binding, proposal.field, proposal.value)
    elif binding["kind"] == "approved" and proposal.origin == "reused" and proposal.field in REUSE_FIELDS:
        source = approved_record(ctx, profile, binding["product"], binding["revision"])
        if (source is None or source.item.family != family or binding["field"] != proposal.field
                or binding["value"] != proposal.value or copied_values(ctx, source).get(proposal.field) != proposal.value):
            raise ProviderUnavailable(EVIDENCE)
    else:
        raise ProviderUnavailable(EVIDENCE)
    return binding


def _employee_message(proposal, pk):
    message = Message.objects.filter(pk=pk, conversation=proposal.conversation, author="employee").first()
    if message is None:
        raise ProviderUnavailable(EVIDENCE)
    return message


def _check_schema_family(proposal, route, family):
    """A configured family named by the employee: re-detect it at the recorded span."""
    from . import schema
    message = _employee_message(proposal, route.get("message"))
    found, span = schema.detect_family(message.text, schema.configured(proposal.conversation.workspace_id))
    if found != family or route.get("family") != family or span != route.get("span"):
        raise ProviderUnavailable(EVIDENCE)


def _check_shown_family(proposal, route, family):
    """Session 26: "a new one" said under a list. The list DataDesk showed last before that message must still hold only this
    family, and the employee's message must belong to this conversation."""
    from .configured import shown_family
    _employee_message(proposal, route.get("choice"))
    if route.get("family") != family or shown_family(proposal.conversation, route.get("choice"), family) != route:
        raise ProviderUnavailable(EVIDENCE)


def _check_source_family(ctx, route, family):
    """Session 25 (D-140): the family came from a confirmed supplier row. Re-read the row (current documents only)
    and re-derive its family with the same evidence rule."""
    from .. import sources
    from ..models import SourceDocument
    row = sources.confirmed_row(ctx.workspace, route.get("document"), route.get("row"))
    name = SourceDocument.objects.filter(pk=route.get("document"), workspace_id=ctx.workspace).values_list(
        "name", flat=True).first() if row is not None else None
    if row is None or route.get("family") != family or sources.builtin_family(row, name or "") != family:
        raise ProviderUnavailable(EVIDENCE)


def _revalidate_configured(ctx, proposal, family, binding):
    """Configured-family field proposals: re-run the deterministic schema reading of the stored
    employee message, or re-read the approved reference, or recompute a relative change."""
    from . import schema
    kind = binding.get("kind")
    current = schema.for_family(family)
    if binding.get("field") != proposal.field or binding.get("value") != proposal.value or current is None:
        raise ProviderUnavailable(EVIDENCE)
    if kind == "schema" and proposal.origin == "supplied":
        message = _employee_message(proposal, binding.get("message"))
        from .interpretation import ops_for
        ops = ops_for(message, current, ctx.workspace)
        chosen = binding.get("reference_choice")
        if chosen is not None:
            # Session 25 (D-137): the value was read as the change from the chosen reference's own value. Re-read that
            # exact approved revision (never the stored facts), require it to be the plan's reference, and repeat the
            # same deterministic reading.
            from .configured import resolve_reference_choice
            parent = proposal.draft_proposal
            source = approved_record(ctx, profile_for(ctx.workspace), chosen.get("product"), chosen.get("revision"))
            if (source is None or parent is None or source.pk != parent.reference_id
                    or source.item.family != family):
                raise ProviderUnavailable(EVIDENCE)
            understood = resolve_reference_choice(schema.understand(message.text, current, ops), message.text,
                                                  source.facts)
            claim = understood.claims.get(proposal.field)
            if not claim or claim.get("conflict") or claim["value"] != proposal.value or \
                    claim["span"] != list(binding.get("span", [])):
                raise ProviderUnavailable(EVIDENCE)
            return binding
        if not schema.claim_matches(message.text, current, proposal.field, proposal.value, binding.get("span", []),
                                    ops):
            raise ProviderUnavailable(EVIDENCE)
        return binding
    if kind == "relative" and proposal.origin == "supplied":
        message = _employee_message(proposal, binding.get("message"))
        base = binding.get("base", {})
        from .interpretation import ops_for
        if (not schema.relative_matches(message.text, current, proposal.field, binding.get("delta"), binding.get("span", []),
                                        ops_for(message, current, ctx.workspace))
                or schema.apply_delta(base.get("value"), binding.get("delta")) != proposal.value
                or not _base_holds(ctx, proposal, base)):
            raise ProviderUnavailable(EVIDENCE)
        return binding
    if kind == "source" and proposal.origin == "imported":
        from ..sources import row_value
        if row_value(ctx.workspace, binding.get("document"), binding.get("row"), proposal.field) != proposal.value:
            raise ProviderUnavailable(EVIDENCE)
        return binding
    if kind == "approved" and proposal.origin == "reused":
        from .. import families
        source = approved_record(ctx, profile_for(ctx.workspace), binding.get("product"), binding.get("revision"))
        if (source is None or source.item.family != family or proposal.field not in families.reuse_fields(family)
                or source.facts.get(proposal.field) != proposal.value):
            raise ProviderUnavailable(EVIDENCE)
        return binding
    raise ProviderUnavailable(EVIDENCE)


def _base_holds(ctx, proposal, base):
    """The value a relative change started from is still what it was."""
    from ..models import Item, Proposal
    kind = base.get("kind")
    if kind == "draft":
        item = Item.objects.filter(pk=base.get("item"), workspace_id=ctx.workspace).first()
        rev = item.revisions.filter(number=base.get("revision")).first() if item else None
        return rev is not None and rev.facts.get(proposal.field) == base.get("value")
    if kind == "reference":
        source = approved_record(ctx, profile_for(ctx.workspace), base.get("product"), base.get("revision"))
        return source is not None and source.facts.get(proposal.field) == base.get("value")
    if kind == "proposal":
        earlier = Proposal.objects.filter(pk=base.get("proposal"), conversation=proposal.conversation,
                                          field=proposal.field, value=base.get("value")).first()
        return earlier is not None
    return False


QUESTION_TERMS = {**services.TERMS, "material_id": "new material identifier",
                  "family": "product family (manufactured rod seal or purchased gasket)",
                  "reference": "approved reference product"}


def prepare_extracted(ctx, conversation, item, answer, profile):
    """Synthetic pilot: bind each candidate to an exact employee claim or an approved result.

    Claims may come from the current message or an earlier employee message in this conversation.
    A candidate that cannot be traced is dropped and the employee is told, rather than failing
    the whole turn. Nothing untraceable is ever stored.
    """
    from .proposals import check_update
    message, data = answer.message, answer.data
    require_current_scope(ctx)
    if message.conversation_id != conversation.pk or message.author != "employee" or data["target"] != answer.target:
        raise ProviderUnavailable(EVIDENCE)
    messages = [message, *(answer.history or [])]
    handles = answer.handles or {}
    notes = []

    def bind(field, value):
        for candidate in messages:
            claim = _find(profile, claims_for(profile, candidate.text), field, value)
            if claim:
                return {"kind": "employee", "message": candidate.pk, "field": field, "span": claim["span"],
                        "value": value}
        raise ProviderUnavailable(EVIDENCE)

    pending = conversation.proposals.filter(kind="create", status="pending").order_by("-pk").first()
    family = item.family if item else None
    new = attach = None
    create = data["create"]
    if create is not None:
        if not isinstance(create, dict) or set(create) != {"material_id", "family", "reference"}:
            raise ProviderUnavailable(INVALID)
        if item is not None:
            notes.append("This conversation already has a draft, so no second draft was proposed.")
        else:
            source = reference_evidence = None
            if create["reference"] is not None:
                try:
                    source, reference_evidence = _approved(ctx, profile, create["family"], answer.issued,
                                                           create["reference"])
                except ProviderUnavailable:
                    notes.append("The suggested reference could not be traced to an approved record, so no draft "
                                 "was proposed. Name the reference you want to use.")
                    create = None
            if create is not None and pending and pending.value == create["material_id"] \
                    and pending.family == create["family"] and (source is None or source.pk == pending.reference_id):
                attach, family = pending, pending.family
            elif create is not None:
                try:
                    evidence = {"identity": bind("material_id", create["material_id"]),
                                "route": bind("family", create["family"])}
                except ProviderUnavailable:
                    notes.append("A new draft needs the product family and new identifier stated by you, so none "
                                 "was proposed yet.")
                else:
                    family = create["family"]
                    if source is not None:
                        evidence["reference"] = reference_evidence
                        try:
                            evidence["reference_claim"] = bind("reference", source.item.material_id)
                        except ProviderUnavailable:
                            evidence["reference_basis"] = "local retrieval"
                    new = {"family": family, "value": create["material_id"], "reference": source,
                           "origin": "reused" if source else "supplied",
                           "source": {"boundary": evidence, **(
                               {"material_id": source.item.material_id, "revision": source.number} if source else {})}}
    elif pending and item is None:
        attach, family = pending, pending.family

    target = item is not None or new is not None or attach is not None
    fields = {}
    for candidate in data["fields"] if isinstance(data["fields"], list) else ():
        if not isinstance(candidate, dict) or set(candidate) != {"field", "value", "evidence"}:
            raise ProviderUnavailable(INVALID)
        field, value, evidence = candidate["field"], candidate["value"], candidate["evidence"]
        if not _valid_text(field) or not _valid_text(value) or not isinstance(evidence, dict) or field in fields:
            raise ProviderUnavailable(INVALID)
        term = QUESTION_TERMS.get(field, "a field")
        if not target:
            notes.append("Field suggestions wait until a new draft is proposed or open.")
            break
        try:
            if set(evidence) == {"claim"} and field in PHYSICAL:
                key_message = handles.get(evidence["claim"])
                if key_message is None or field_of(key_message[1]) != field:
                    raise ProviderUnavailable(EVIDENCE)
                source_message, key = key_message
                claim = claims_for(profile, source_message.text).get(key)
                if not claim or claim["value"] != value:
                    raise ProviderUnavailable(EVIDENCE)
                binding = {"kind": "employee", "message": source_message.pk, "field": field,
                           "span": claim["span"], "value": value}
                update = {"field": field, "value": value, "origin": "supplied"}
            elif set(evidence) == {"result"} and field in REUSE_FIELDS:
                source, binding = _approved(ctx, profile, family, answer.issued, evidence["result"])
                if binding["facts"].get(field) != value:
                    raise ProviderUnavailable(EVIDENCE)
                binding = {k: v for k, v in binding.items() if k != "facts"}
                binding.update(field=field, value=value)
                update = {"field": field, "value": value, "origin": "reused", "source_product_id": str(source.item_id)}
            else:
                raise ProviderUnavailable(EVIDENCE)
        except ProviderUnavailable:
            notes.append(f"The AI suggested a {term} that DataDesk could not trace to your words or an approved "
                         "record, so it was not proposed.")
            continue
        checked = check_update(ctx, family, item, update)
        if not checked["ok"]:
            notes.append(f"Not proposed: {term}: {checked['problem']}")
            continue
        fields[field] = {"field": field, "value": value, "origin": checked["origin"],
                         "source": {**checked["source"], "boundary": binding}, "family": family}

    # Drawing and supplier values never leave DataDesk; propose them locally from the current message.
    local = {k: c for k, c in extract(message.text)["claims"].items() if k in LOCAL_FIELDS}
    if local and not (target and family):
        notes.append("Your drawing or supplier details were kept locally. Repeat them once a draft is proposed.")
    for key, claim in local.items() if target and family else ():
        if key not in MANUAL[family]:
            notes.append(f"A {services.TERMS[key]} does not apply to this product family, so it was not proposed.")
            continue
        checked = check_update(ctx, family, item, {"field": key, "value": claim["value"], "origin": "supplied"})
        if checked["ok"]:
            fields[key] = {"field": key, "value": claim["value"], "origin": "supplied", "family": family, "source": {
                "boundary": {"kind": "employee", "message": message.pk, "field": key, "span": claim["span"],
                             "value": claim["value"]}, "local": True}}
        elif "already holds" not in checked["problem"]:
            notes.append(f"Not proposed: {services.TERMS[key]}: {checked['problem']}")

    questions = data["questions"] if isinstance(data["questions"], list) else []
    allowed = set(required_fields(family) if family else (*required_fields("rod"), *required_fields("gasket")))
    allowed |= {"material_id", "family", "reference"}
    asked = [q for q in dict.fromkeys(questions) if isinstance(q, str) and q in allowed and q not in fields]
    if attach is not None:
        for candidate in fields.values():
            candidate["draft_proposal"] = attach
    reply = "\n".join([data["reply"], *notes, *(f"What is the {QUESTION_TERMS[q]}?" for q in asked)])
    return new, list(fields.values()), reply
