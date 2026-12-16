"""The DataDesk assistant turn: understand the task, act locally, then (optionally) let AI word it.

    employee message
      -> intent.understand()            local: task, claims, products referred to
      -> action (search/compare/...)    local: authorized catalogue reads, deterministic rules
      -> proposals (create/update)      local: typed candidates bound to exact evidence
      -> reply                          local summary, or AI wording of that summary (live mode)

Separation of responsibilities:

- Local processing: claim extraction, intent, reference resolution, search, ranking, comparison,
  missing-information analysis and description previews (`intent.py`, `finder.py`, services).
- Deterministic business rules: validation, required fields, reuse limits (services, proposals).
- Authorization: every read goes through the role-scoped catalogue and services functions.
- Application actions: only proposals are stored here. Nothing is applied, verified, approved or
  exported by the assistant; employees do that through the ordinary services.
- Model-assisted wording (live mode only): the model receives the canonical restatement and a
  minimal projection of the local result, and writes a short reply. A reply that mentions a
  number or identifier that is not in the projection is discarded for the local reply. The model
  cannot create proposals, so a model failure can never change product information.

Conversation state is rebuilt from structured data saved on each assistant message, so search
results, comparisons, the chosen reference and a planned new product survive across turns and
restarts, and a restart cleanly forgets them.
"""
import json
from decimal import Decimal, InvalidOperation
import re
from dataclasses import dataclass, field, replace
from time import monotonic
from uuid import UUID, uuid4

from django.db import transaction

from .. import families, finder, services
from ..catalogue import compare as catalogue_compare
from ..contract import validate_cell
from ..models import Conversation, Item, Message
from . import accounting, proposals
from .disclosure import EXTERNAL_FIELDS, MANUAL, copied_values, profile_for, required_fields
from .extract import DIMENSIONS, LOCAL_FIELDS, REFERENCE_DESCRIPTION, canonical, extract, field_of
from .intents import CONFIGURED_INTENTS, CONVERSATIONAL, INTERPRET_FIELDS, INTERPRET_INTENTS
from .intent import SEARCH_VERB, understand
from .providers import ProviderUnavailable, _valid_text

FIELD_KEYS = (*DIMENSIONS, "pack", "grade", "classification", "drawing", "drawing_rev", "supplier")
LABELS = {"nominal_mm": "nominal diameter", "outer_mm": "outer diameter", "width_mm": "width", "pack": "pack quantity",
          "grade": "material grade", "classification": "classification", "drawing": "drawing reference",
          "drawing_rev": "drawing revision", "supplier": "supplier reference", "material_id": "product code",
          "notes": "internal notes", "cost": "internal cost"}
FAMILY_NAMES = {"rod": "manufactured rod seal", "gasket": "purchased gasket"}
FAMILY_PLURAL = {"rod": "rod seals", "gasket": "gaskets", "": "products"}
AI_WORDED = {"search", "closest", "compare", "lookup", "create", "update", "missing", "describe", "status",
             "duplicates"}
SOURCE_FIELDS = ("nominal_mm", "outer_mm", "width_mm", "pack", "supplier")
COST_WORDS = {"cheapest", "cheap", "cheaper", "price", "prices", "cost", "costs", "costly", "expensive", "margin"}
SUITABILITY_WORDS = {"best", "suitable", "suit", "suits", "application", "hydraulic", "pneumatic", "cylinder",
                     "cylinders", "pump", "pumps", "compatible", "pressure", "temperature", "oil", "water"}
FILLER_WORDS = {"i've", "that's", "before", "roughly", "made", "like", "pls", "please", "check", "can", "u", "thanks", "mate", "everything", "stuff", "things", "got",
                "anything", "something", "seals", "mil", "twenty"}
COMMON_WORDS = {"chuck", "details", "detail", "sorry", "meant", "whats", "go", "reckon", "hmm", "give", "info",
                "cheers", "gday", "mate", "pls", "stuff", "thing", "things", "something", "bit", "lot", "lots",
                "look", "looks", "looking", "sort", "kind", "type", "normally", "usually", "ones", "one"}
# Common trade names and the grade codes they usually correspond to. Used only to *suggest* related
# grades that exist in the catalogue; nothing is filtered or treated as equivalent until a steward
# approves a search term on the Business knowledge page (Session 12).
TERMINOLOGY = {"nitrile": ("NBR", "N"), "buna": ("NBR", "N"), "viton": ("FKM", "V", "FPM"), "fluoroelastomer": ("FKM", "V"),
               "fkm": ("FKM", "V"), "teflon": ("PTFE",), "ptfe": ("PTFE",), "polyurethane": ("PU", "AU", "EU"),
               "urethane": ("PU", "AU"), "epdm": ("EPDM",), "silicone": ("VMQ", "SI"), "graphite": ("GR",),
               "fibre": ("CNAF", "AF"), "fiber": ("CNAF", "AF")}
RELATIVE = re.compile(r"\b(?:\d+(?:\.\d+)?\s*(?:mm)?\s*)?(?:wider|narrower|bigger|smaller|larger|thicker|thinner|"
                      r"longer|shorter)\b", re.I)
HELP_TEXT = ("I can help you find existing products, compare specifications, create new product records from an "
             "approved reference and check what information is still missing. What would you like to do?")
HELP_SUGGESTIONS = ["Do we have any rod seals around 20 mm?", "Find gaskets between 15 and 25 mm",
                    "Create a new rod seal", "What can I ask?"]


@dataclass
class State:
    results: list = field(default_factory=list)
    searches: list = field(default_factory=list)
    active_search: int = None
    configured_search: dict = None
    sources: list = field(default_factory=list)
    compared: list = field(default_factory=list)
    focus: dict = None
    planned: dict = None
    reference: dict = None
    pending_create: object = None
    draft: dict = None
    last: dict = field(default_factory=dict)
    criteria: dict = None        # Session 16: the active structured search criteria, kept across refinements
    comparison: dict = None      # Session 16: the last comparison table, so follow-ups can explain it


@dataclass
class Result:
    intent: str
    text: str
    data: dict = field(default_factory=dict)


def load_state(conversation):
    state = State()
    # Session 19 (R3): a new search starts a new result context. A product looked at, compared or explained before
    # the newest search is not "the one we're talking about" any more, so it never becomes a silent reference.
    newer_than_search = True
    results_loaded = False
    for message in conversation.messages.filter(author="assistant").order_by("-pk"):
        data = message.data or {}
        if not state.last and not data.get("aside"):
            state.last = data
        if data.get("restart"):
            break
        search = "search_criteria" in data or "configured_search" in data
        restored = data.get("restored_search")
        source = restored or (message.pk if search and data.get("intent") != "resume" else None)
        if not results_loaded and (data.get("results") or (search and "results" in data)):
            state.results = data["results"]
            results_loaded = True
        if newer_than_search and search:
            state.criteria = data.get("search_criteria")
            state.configured_search = data.get("configured_search")
            state.active_search = source
        if state.comparison is None and data.get("comparison") and newer_than_search:
            state.comparison = data["comparison"]
        if source == message.pk and "results" in data:
            state.searches.append((source, data["results"], data.get("search_criteria"), data.get("configured_search")))
        if data.get("continued_searches"):
            state.searches.extend(data["continued_searches"])
        if not state.sources and data.get("sources") and newer_than_search:
            state.sources = data["sources"]
        if not state.compared and data.get("compared") and newer_than_search:
            state.compared = data["compared"]
        if state.focus is None and data.get("focus") and newer_than_search:
            state.focus = data["focus"]
        if search and "results" in data:
            newer_than_search = False
        if state.planned is None and "planned" in data:
            state.planned = data["planned"] or None
            if state.planned is None:
                state.planned = {}
    if state.planned == {}:
        state.planned = None
    state.pending_create = conversation.proposals.filter(kind="create", status="pending").select_related(
        "reference__item").order_by("-pk").first()
    if conversation.item_id:
        item = conversation.item
        state.draft = {"id": str(item.pk), "material_id": item.material_id, "family": item.family,
                       "number": item.number, "status": item.status}
        state.planned = None
    if state.pending_create and state.pending_create.reference_id:
        ref = state.pending_create.reference
        state.reference = {"id": str(ref.item_id), "material_id": ref.item.material_id, "number": ref.number,
                           "family": ref.item.family}
    elif state.planned and state.planned.get("reference"):
        state.reference = state.planned["reference"]
    return state


# --------------------------------------------------------------------------------------------
# Entry point


def respond(ctx, conversation, employee, provider):
    """Run one turn and complete its secondary question (Session 26). See `_respond`."""
    from . import answers
    before = load_state(conversation)
    text, data = _respond(ctx, conversation, employee, provider)
    if data.get("worded_by") != "ai":
        from . import telling
        text, data = telling.plan_change(ctx, conversation, employee, before, text, data)
        data = telling.plan_start(ctx, data)
        text, data = telling.far_from_reference(ctx, employee, _after(conversation, data), text, data)
        text, data = answers.answer_needs(ctx, conversation, employee, load_state(conversation), text, data)
        text, data = answers.answer_description(ctx, conversation, employee, _after(conversation, data), text, data)
    text = _once(text)
    text, data = answers.guard_exclusions(ctx, employee, text, data)
    text, data = answers.guard_refinement(ctx, employee, before, text, data)
    text, data = answers.disclose_unused(ctx, employee, text, data)
    text, data = answers.disclose_change(employee, text, data)
    return text[:2000], data


def _once(text):
    """Session 28: a sentence said twice in one reply (two readers noting the same interpretation) is said once."""
    seen, out = set(), []
    for part in re.split(r"(?<=[.!?])(\s+)", text):
        key = part.strip()
        if key and key in seen and len(key) > 12:
            continue
        seen.add(key)
        out.append(part)
    return re.sub(r"[ \t]{2,}", " ", "".join(out)).strip()


def _after(conversation, data):
    """The state this turn leaves behind, before its reply is stored."""
    return replace(load_state(conversation), planned=data.get("planned")) if "planned" in data else load_state(conversation)


# "what's the RS bit at the front of our codes?" is about this company's codes, not the trade term RS.
OWN_CODES = re.compile(r"\b(?:our|the|your|product|item|part)\s+(?:own\s+)?(?:codes?|numbers?|prefix\w*)\b|\b(?:prefix|front\s+of)\b", re.I)
from .extract import SUPPLIER_LAST  # noqa: E402
SUPPLIER_CODE_GIVEN = re.compile(r"\bsupplier(?:'s)?\s+(?:product\s+)?(?:code|ref(?:erence)?|part|number)(?:'s|’s)?\s*(?:is|=|:)?\s*(?=[\w./-]*\d)[A-Za-z0-9]", re.I)


def _respond(ctx, conversation, employee, provider):
    """Run one turn for an already stored employee message. Returns (text, data).

    At most one AI request per turn: interpretation when the local engine cannot place the
    message, otherwise wording of DataDesk's own result. Both use masked projections.
    """
    from .. import policy
    state = load_state(conversation)
    from . import configured as configured_families, conversation as dialogue, followup
    resumed = followup.answered(ctx, conversation, employee, state)
    if resumed is not None:
        # Session 23 (D-118): the employee answered DataDesk's clarification; the original request continues.
        return _continue_clarified(ctx, conversation, employee, state, *resumed)
    if state.planned and not state.planned.get("family") and not state.pending_create:
        # Session 26 (S26-08): "what kind of product is it?" is open for exactly one answer. Anything else the employee says is
        # new; a plan without a product type never collects codes or values for whatever comes next.
        from .requests import answers_family_question
        if not answers_family_question(ctx, conversation, employee, state):
            state.planned = None
    u = dialogue.override(employee.text, state, understand(employee.text, state))
    from .objectives import analyse, reconcile
    u = reconcile(u, analyse(employee.text, u, state), state, employee.text, ctx)
    from .requests import shown_row_by_number
    if (state.last or {}).get("intent") == "source" and not (state.draft or state.pending_create) and shown_row_by_number(state, employee.text):
        # Session 28: "use the 20 one but a pack of 25" right after supplier rows were listed starts the product from that row.
        u = replace(u, intent="create", targets=[], source=True, reason="create from supplier row", contested=False)
    from . import answers
    # Session 26 (D-153): a catalogue question whose every word DataDesk understands is answered from one typed query. With
    # live AI a plain result list is still worded by the model; a computed answer (the longest, how many, yes or no, which
    # values) is DataDesk's own fact and needs no AI request.
    led = agent_led(ctx, provider)
    from .agent import every_turn as agent_asks_always, planner
    settled = None if (led and planner()) or u.reason == "create from supplier row" else answers.answer(ctx, conversation, employee, state, u, led)
    if provider is not None and settled is not None and settled.intent == "compare" and len(settled.data.get("compared") or []) == 2:
        # The pair is settled; with live AI the comparison is still worded by the model from its masked projection.
        u, settled = replace(u, intent="compare", targets=list(settled.data["compared"]), reason="described comparison", contested=False), None
    from .objectives import ADOPTED, several_parts
    # Session 29 (D-187): with live AI, a message in several parts never ends at DataDesk's answer to one of them. The exact
    # answer is handed to the model as a completed step and the model completes or explains the rest.
    handed = settled is not None and led and settled.intent in ADOPTED and several_parts(employee.text) and not settled.data.get("aside") \
        and not (settled.data.get("sources") and settled.data.get("results"))     # both parts already answered
    if settled is not None and not handed and not (led and agent_asks_always() and answers.is_list(settled)):
        # Session 27 (D-164): a list DataDesk selected exactly is shown at once. Having the model reword it took seconds, added
        # nothing the cards don't show and could contradict them.
        return settled.text[:2000], {"intent": settled.intent, **settled.data, "worded_by": "local"}
    listed, settled = settled, None
    from . import requests
    if listed is not None:
        u = replace(u, intent="search" if listed.intent not in ADOPTED or ADOPTED[listed.intent] == "search_products" else listed.intent,
                    reason="settled search", targets=[], contested=False)
    else:
        u = requests.refine(ctx, conversation, employee, state, u)      # Session 26 (D-154): the role of every typed code
        u, spoken = requests.converse(ctx, conversation, employee, state, u, led)
        if spoken is not None:
            return spoken.text[:2000], {"intent": spoken.intent, **spoken.data, "worded_by": "local"}
    asks = requests.asks_only(employee.text)
    if ISSUE_QUESTION.search(employee.text) and not (state.draft or state.pending_create):
        # Session 24 (F24-28, post-evaluation): "is there anything wrong with HSG-47-F2?" asks about recorded data issues;
        # DataDesk's lookup lists them (local words, never sent to the AI).
        from .intent import _named
        named = [n for n in _named(u.extraction, state) if re.search(r"\d", n)]
        found, missing = _resolve(ctx, [{"material_id": n} for n in named[:1]]) if named else ([], [])
        if found and not missing:
            result = lookup(ctx, conversation, employee, state, replace(u, intent="lookup", targets=found[:1]))
            return result.text[:2000], {"intent": result.intent, **result.data, "worded_by": "local"}
    from .agent import ASKS as _ASKS, USE_SUPPLIER as _USE_SUPPLIER
    if state.sources and _USE_SUPPLIER.search(employee.text) and not _ASKS.match(employee.text.strip()) and \
            u.intent in ("source", "supplier_fill", "unclear", "search") and not (state.draft or state.pending_create):
        # Session 23 (F22-04): "use the supplier's sizes for it" after rows were shown plans from the shown row,
        # also without the AI (the live path already did this through the model's tool call).
        u = replace(u, intent="create", source=True, reason="create from supplier row")
    if (u.intent in ("lookup", "unclear", "update") or (u.intent in ("source", "supplier_fill") and (
            SUPPLIER_CODE_GIVEN.search(employee.text) or SUPPLIER_LAST.match(employee.text)))) \
            and u.reason != "result lookup" and not (led and "?" in employee.text) \
            and configured_families.explicit_values(ctx.workspace, state, employee.text):
        u = replace(u, intent="update" if state.draft or state.pending_create else "create",
                    reason="explicit configured values")
    if not (state.draft or state.pending_create or state.planned or state.focus or state.results or state.reference) \
            and u.intent in ("unclear", "update", "lookup", "search") and not u.targets \
            and DEICTIC_CHANGE.search(employee.text) and not (led and len(employee.text.split()) > 9):
        # Session 23 (F23-17): "change the bore on it to 22" with nothing in this conversation: ask which product,
        # and continue with the answer (a clarification, not a generic "I'm not sure").
        from .followup import record
        return ("Which product do you mean? Nothing is open in this conversation yet. Give its code (or ask me to find "
                "it) and I'll plan the change as a new product based on it; an approved product itself only changes "
                "through a new revision on its product page.",
                {"intent": "clarify", "worded_by": "local", "local_only": True,
                 "clarification": record("missing_reference", employee, (), "create", "change with no product")})
    percent = percentage_change(ctx, conversation, employee, state)
    if percent is not None:
        return percent.text, {"intent": percent.intent, **percent.data, "worded_by": "local"}
    if u.intent == "create" and u.reason != "relative change" and _unresolved_reference_position(employee.text, u):
        result = _missing_reference_position(state, employee)
        return result.text, {"intent": result.intent, **result.data, "worded_by": "local"}
    active = configured_families._active(state)
    if u.intent == "create" and (active or state.planned):
        target, _ = _resolve(ctx, u.targets[:1]) if u.targets else ([], [])
        named_family = u.extraction["claims"].get("family", {}).get("value")
        if not target and not named_family and not asks:
            # Session 26: "make me a housing from it" while a bearing is in progress names another configured family.
            from .schema import configured as configured_schemas, detect_family
            named_family = detect_family(employee.text, configured_schemas(ctx.workspace))[0]
        target_family = target[0]["family"] if target else named_family
    else:
        target_family = None
    if u.intent == "create" and (active or state.planned) and (
            dialogue.seeks_new_product(employee.text) or (active and target_family and active != target_family)):
        # Session 15: a product of another family while one is in progress is new work, however it is phrased.
        if state.draft or state.pending_create or (active and target_family and active != target_family):
            label = _family_name(target_family) if target_family else "product"
            return (f"I can start the new {label} in a separate conversation and keep your current work here.",
                    {"intent": "switch_task", "switch_request": employee.pk, "aside": True, "worded_by": "local"})
    shared = policy.ai_share(ctx.workspace)
    from . import agent
    if u.intent in ("unclear", "off_topic"):
        # Session 19.2: when the ordered rules recognise nothing but the message carries exactly one read-only
        # objective ("where are those numbers from exactly?"), DataDesk answers that objective. This also serves
        # the local path used when the AI is off, failing or over its allowance.
        from .objectives import analyse
        objectives = analyse(employee.text, u, state).objectives
        local = {"provenance": "provenance", "naming": "conventions", "approval": "approval_workflow",
                 "fields": "fields", "status": "missing", "duplicates": "duplicates", "supplier": "source"}
        if len(objectives) == 1 and objectives[0] in local and (
                objectives[0] not in ("status", "duplicates") or state.draft or state.pending_create or state.planned):
            u = replace(u, intent=local[objectives[0]], reason=f"objective {objectives[0]}")
    if u.intent == "supplier_fill" and re.match(r"\s*(?:does|do|is|are|has|have|what|which|any)\b", employee.text, re.I) \
            and not re.search(r"\b(?:use|take|apply|fill|copy)\b", employee.text, re.I):
        u = replace(u, intent="source", reason="supplier question")   # Session 21: browse, don't fill
    from .objectives import about_topic
    working = bool(state.draft or state.pending_create or state.planned)
    topic = about_topic(employee.text, u) if u.intent not in ("restricted", "suitability", "action") and not (
        agent.planner() and agent.eligible(ctx, provider)) else None
    if topic == "my_work" and working:
        u, topic = replace(u, intent="missing", reason="missing-information question", targets=[]), None      # "what are you still waiting on me for?"
    if topic:
        # Session 21: questions about DataDesk itself get DataDesk's own accurate answer; the task is kept.
        return agent.WORKFLOW[topic], {"intent": "about", "topic": topic, "worded_by": "local", "aside": True}
    in_progress = bool(state.draft or state.pending_create or state.planned)
    if u.intent == "approval_workflow" and not agent.eligible(ctx, provider):
        # Session 19.2: with a product in progress the model-led turn adds what this record still needs.
        return agent.WORKFLOW["approval"], {"intent": "approval_workflow", "worded_by": "local", "aside": True}
    from .glossary import compared as glossary_compared, lookup as glossary_lookup
    from .objectives import analyse
    # Session 22 (F22-24): "find bearings with a 25 mm bore, compare the open and metal shielded ones" is product
    # work that mentions trade terms, not a definition question.
    actionable = bool(analyse(employee.text, u, state).objectives)
    deterministic = (u.intent in {"restricted", "propose_term", "availability", "choose_reference", "changes"}
                     # Session 27: with live AI a suitability question gets a useful answer (what is recorded, what must be
                     # checked); a reply that promises a fit is still refused (agent.Turn.reply).
                     or (u.intent == "suitability" and not led)
                     # Session 23 (F23-07): "mark X as approved" is answered by DataDesk's fixed rule, not the model.
                     or (u.intent == "action" and u.reason == "asked the assistant to approve or release")
                     or employee.text.strip() == CONFIRM_RESTART
                     # Session 17 live finding: masking hides trade terms such as "IBC" from the model, so a
                     # vetted definition is answered locally (no model request).
                     or (u.intent == "general" and not actionable and not (led and OWN_CODES.search(employee.text)) and bool(glossary_compared(employee.text)
                                                                           or glossary_lookup(employee.text))))
    if agent.eligible(ctx, provider) and not deterministic:
        # Session 16: the model leads the turn with DataDesk's tools; DataDesk keeps facts, evidence and actions.
        try:
            return agent.run(ctx, conversation, employee, state, u, provider, settled=listed)
        except ProviderUnavailable as exc:
            from .structured import failure_code
            code = failure_code(exc)
            reason = dialogue.DISPATCH_FAILURES.get(code, "the AI couldn't finish the request")
            # Session 25: a provider failure takes DataDesk's complete offline path (configured families, described
            # references and comparisons, supplier questions), not only the single handler of the label.
            text, data = respond(ctx, conversation, employee, None)
            return text, {**data, "worded_by": "local", "failure": code,
                          "notice": f"I answered with DataDesk's own rules because {reason}."}
    ai_ready = provider is not None and "dimensions" in shared and hasattr(provider, "interpret")
    local_only = {"availability", "terminology", "restricted"} | (set() if ai_ready else {"casual", "off_topic"})
    if u.intent == "general" and (glossary_compared(employee.text) or glossary_lookup(employee.text)):
        result = general(ctx, conversation, employee, state, u)
        return result.text, {"intent": result.intent, **result.data, "worded_by": "local"}
    if u.intent in local_only:
        result = HANDLERS[u.intent](ctx, conversation, employee, state, u)
        return result.text, {"intent": result.intent, **result.data, "worded_by": "local"}
    u, asked = _deterministic_resolution(ctx, conversation, employee, state, u)
    if asked is not None:
        return asked.text[:2000], {"intent": asked.intent, **asked.data, "worded_by": "local"}
    earlier = u.targets[0] if u.reason in ("reference from an earlier list", "described reference", "reference changed") and u.targets \
        else None
    handled = (None if asks or u.intent in {"restart", "conventions", "duplicates", "approval_workflow", "terminology",
                                                                "restricted", "missing", "provenance", "status", "describe", "general", "fields", "choose_reference",
                                    "changes", "casual"}
               or u.reason in ("lifecycle question", "field of the product in focus", "supplier question",
                               "result lookup", "asked the assistant to approve or release")
               else configured_families.route(ctx, conversation, employee, state, chosen=earlier))
    if handled is not None:
        return handled.text[:2000], {"intent": handled.intent, **handled.data, "worded_by": "local"}
    if u.intent == "unclear" and not (state.draft or state.pending_create or state.planned):
        # Session 16: "bearing housings with 4 fixings?" names a configured family and a field value.
        found = _configured_search(ctx, employee, state)
        if found is not None and found.data.get("results"):
            return found.text[:2000], {"intent": found.intent, **found.data, "worded_by": "local"}
    if u.intent in ("unclear", "lookup", "update") and state.configured_search and u.reason != "result lookup" and not (
            state.draft or state.pending_create or state.planned):
        refined = _configured_search(ctx, employee, state)
        if refined is not None and refined.data.get("results") is not None:
            return refined.text[:2000], {"intent": refined.intent, **refined.data, "worded_by": "local"}
    configured_context = bool(active and active not in FAMILY_NAMES) or any(
        row.get("family") not in FAMILY_NAMES for row in state.results)
    uncertain = _uncertain(u, state)
    if u.intent in ("unclear", "update") and _single_measurement(employee.text):
        local = clarify(ctx, conversation, employee, state, u, measurement_only=True)
        if local:
            return local.text, {"intent": local.intent, **local.data, "worded_by": "local"}
    if (uncertain or not _locally_certain(u, state, employee.text, ctx.workspace)) and ai_ready:
        # Session 15: semantic-first. Whenever the local patterns did not establish the task from explicit
        # evidence, the model reads the masked message with the conversation context and chooses the task.
        # DataDesk still performs the task, checks every value and owns every fact and action.
        # Session 12: the model is also asked when DataDesk recognised the task but not the values
        # (e.g. "18 mm on the shaft, 26 in the housing"). If the model can't help, DataDesk's own
        # handler answers as before.
        outcome = _interpret(ctx, conversation, employee, state, u, provider, opaque=configured_context)
        if isinstance(outcome, Result) and outcome.data.get("failure") and u.intent not in ("unclear", "casual",
                                                                                           "off_topic"):
            # The model couldn't help; the local reading of a recognised request still answers it.
            local = HANDLERS.get(u.intent, unclear)(ctx, conversation, employee, state, u)
            return local.text[:2000], {"intent": local.intent, **local.data, "worded_by": "local",
                                       "failure": outcome.data.get("failure"), "notice": outcome.data.get("notice")}
        if isinstance(outcome, Result) and uncertain and outcome.intent == "unclear":
            local = HANDLERS.get(u.intent, unclear)(ctx, conversation, employee, state, u)
            return local.text[:2000], {"intent": local.intent, **local.data, "worded_by": "local",
                                       "failure": outcome.data.get("failure"), "notice": outcome.data.get("notice")}
        if isinstance(outcome, Result):
            return outcome.text[:2000], {"intent": outcome.intent, **outcome.data}
        u, interpreted = outcome
        handler = HANDLERS.get(u.intent, unclear)
        result = handler(ctx, conversation, employee, state, u)
        return result.text[:2000], {"intent": result.intent, **result.data, "worded_by": "local",
                                    "interpreted_by": "ai" if interpreted else None}
    handler = HANDLERS.get(u.intent, unclear)
    result = handler(ctx, conversation, employee, state, u)
    data = {"intent": result.intent, **result.data, "worded_by": "local"}
    text = result.text
    if u.intent == "source" and analyse(employee.text, u, state).has("search"):
        # Session 23: "check our records and the supplier spec" without the AI: both read-only objectives.
        records = _configured_search(ctx, employee, state)
        if records is None or not records.data.get("results"):
            records = search(ctx, conversation, employee, state, u) if u.extraction.get("search") else None
        if records is not None and records.data.get("results"):
            text = records.text + "\n\n" + text
            data.update({k: v for k, v in records.data.items() if k not in ("suggestions", "intent")})
    touched = list(result.data.get("results", [])) + list(result.data.get("compared", [])) + list(u.targets)
    configured = configured_context or result.data.get("configured") or result.data.get("local_only") or any(
        r.get("family") and r.get("family") not in ("rod", "gasket") for r in touched) or bool(
        result.data.get("sources")) or _touches_configured(ctx, result, u)
    if ai_ready and result.intent in AI_WORDED and not configured:
        # Configured-family summaries contain choice values (materials, grades) the policy may not share.
        from .projection import Mask
        request, mask = wording_request(employee, result, Mask(ctx.workspace))
        try:
            worded = provider.phrase(ctx, employee, request)
        except ProviderUnavailable as exc:
            from .structured import failure_code
            data["failure"] = failure_code(exc)
            reason = dialogue.DISPATCH_FAILURES.get(data["failure"], "the AI couldn't finish the request")
            data["notice"] = f"I used DataDesk's local answer because {reason}. Nothing was changed by the failure."
        else:
            restored = mask.unmask(worded) if grounded(worded, request) else None
            if restored:
                text, data["worded_by"] = restored, "ai"
            else:
                data["failure"] = "ungrounded"
                data["notice"] = ("The AI reply mentioned a value DataDesk could not confirm, so DataDesk's own "
                                  "summary is shown instead.")
    return text[:2000], data


PERCENT = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:%|per\s*cent|percent)\s*(wider|narrower|longer|shorter|thicker|thinner|bigger|larger|smaller|"
                     r"more|less)\b(?:\s+(?:on\s+)?(?:the\s+)?([a-z ]{2,20}))?", re.I)


def percentage_change(ctx, conversation, message, state):
    """Session 26: "make it 10% wider" while planning. DataDesk calculates the size exactly and offers it; a percentage is
    never applied by itself, because sizes are agreed in millimetres."""
    match = PERCENT.search(message.text)
    if not match or state.draft or not (state.planned or state.pending_create) or not state.reference:
        return None
    from . import query as catalogue_query, schema
    family = state.reference["family"]
    words = catalogue_query.lexicon(ctx.workspace).get(family)
    release = catalogue_query.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first()
    if words is None or release is None:
        return None
    hint, sign = schema.GROW.get(match[2].lower(), ("", 1))
    reader = catalogue_query._Reader(PERCENT.sub(match[3] or " ", message.text), words)
    key = next((name for name in (reader.span_alias(i)[0] for i in range(len(reader.tokens))) if name), None)
    key = key or (reader.field_hint(hint) if hint else None)
    if key is None:
        options = [words.label_of(k) for k in words.leading if "pitch" not in k]
        return Result("clarify", f"Which size should change by {match[1]}%: {' or '.join(options)}? Sizes are recorded in millimetres, so "
                                 "I'll work out the exact value for you to confirm.", {"local_only": True})
    planned = _plan_preview(ctx, conversation, message, state, family)[0] if state.planned else _pending_fields(conversation, state)
    base = catalogue_query.decimal(planned.get(key) or release.facts.get(key))
    if base is None:
        return None
    value = (base * (100 + sign * Decimal(match[1])) / 100).quantize(Decimal("0.001"))
    if value <= 0:
        return None
    label, shown = words.label_of(key), format(value.normalize(), "f")
    unit = " mm" if key.endswith("_mm") else ""
    return Result("clarify", f"{match[1]}% {match[2].lower()} than {format(base.normalize(), 'f')}{unit} is a {label} of {shown}{unit}. Tap to use "
                             "that, or give the exact value you want.",
                  {"local_only": True, "suggestions": [f"{label.capitalize()} {shown}{unit}"], "field_focus": key})


def agent_led(ctx, provider):
    from . import agent
    return agent.eligible(ctx, provider)


def _locally_certain(u, state, text, workspace=None):
    """True when explicit evidence in the message (codes, labelled values, a resolved product, a fixed
    safety rule) settles the task, so a model reading would add cost without adding understanding."""
    claims = u.extraction["claims"]
    fields = [k for k in claims if k in FIELD_KEYS]
    if u.extraction.get("further"):
        return True         # Session 28: "and another half", "scrap the extra half" were read and stored by DataDesk (D-177)
    if u.reason == "explicit configured values" or u.intent in {"restricted", "propose_term", "suitability", "availability", "terminology", "batch", "retract",
                    "choose_reference",
                    "conflict", "duplicates", "supplier_fill", "source", "restart", "action", "missing", "status",
                    "provenance", "describe", "fields", "conventions", "correct_pair", "which_field",
                    "previous_results"}:
        return True
    if u.intent == "search" and u.reason in ("narrow the previous results", "widen the previous results"):
        return True
    if u.intent == "search" and state.criteria and "family" in claims and not u.extraction["search"] and not fields:
        return True       # S18-F21: "now same thing but gaskets" changes only the family; DataDesk keeps the rest       # S18-F06: a refinement of shown results is performed, never just talked about
    if (state.planned or state.pending_create or state.draft) and "material_id" not in claims and not u.targets \
            and SEARCH_VERB.search(text) and re.search(r"\b(?:similar|existing|already|we\s+(?:have|stock|make)|"
                                                      r"in\s+(?:the\s+|our\s+)?(?:system|catalogue|catalog))\b", text, re.I):
        return False          # "find something similar to an 18 mm rod seal" while planning: look for a reference
    if u.intent == "create":
        if "material_id" in claims or u.targets or "family" in claims or u.source:
            return True
        from . import conversation, schema
        return bool(workspace and conversation.seeks_new_product(text)
                    and schema.detect_family(text, schema.configured(workspace))[0])
    if u.intent == "update":
        return bool(fields) or u.reason in ("relative change", "unnamed value in a correction",
                                            "a value needs a unit or decimal check")
    if u.intent == "search":
        # A family word alone ("the difference between a gasket and an o-ring") doesn't establish a search.
        if u.extraction["search"] or fields or ("family" in claims and SEARCH_VERB.search(text)):
            return True
        # Session 17 live finding: "bolts 40 long M10" names a configured family and its values.
        return bool(_configured_values(workspace, text))
    if u.intent == "lookup":
        # A code mentioned in a longer sentence ("I need a record similar to X") is not proof of a lookup.
        return bool(u.targets) and u.reason in ("identifier lookup", "result lookup")
    if u.intent in ("compare", "closest"):
        return bool(u.targets)
    return False


def _family_question(ctx):
    """Ask which kind of product, naming this business's own families (Session 17)."""
    from .. import families
    labels = [label.lower() for _key, label in families.workspace_families(ctx.workspace)]
    if len(labels) <= 1:
        return f"Is the new product a {labels[0]}?" if labels else "What kind of product is it?"
    return f"Which kind of product is it: {', '.join(labels[:-1])} or {labels[-1]}?"


def _configured_values(workspace, text):
    """A configured family named in the message together with at least one value the schema reads."""
    from . import schema
    schemas = schema.configured(workspace) if workspace else []
    family, _span = schema.detect_family(text, schemas) if schemas else (None, None)
    if not family:
        return {}
    found = next(s for s in schemas if s.key == family)
    return schema.understand(text, found).claims


def _recent(conversation, message, mask, limit=6):
    """Earlier turns for the model: employee words masked like the message, assistant turns as task names."""
    from .projection import masked_words
    turns = []
    for earlier in conversation.messages.filter(pk__lt=message.pk).order_by("-pk")[:limit]:
        if earlier.author == "employee":
            turns.append({"employee": masked_words(earlier.text, mask, include_numbers=False)[0]})
        else:
            intent = (earlier.data or {}).get("intent", "")
            turns.append({"assistant": intent if intent in INTERPRET_INTENTS or intent in (
                "clarify", "switch_task", "availability", "terminology", "restricted", "suitability") else "answer"})
    return list(reversed(turns))


ACTION_CLAIM = re.compile(r"\b(?:i(?:'ve|\s+have)?|we(?:'ve|\s+have)?|it(?:'s|\s+has\s+been|\s+is))\s+(?:now\s+)?"
                          r"(?:saved|applied|approved|verified|created|submitted|exported|updated|changed|published|"
                          r"ordered|sent)\b", re.I)


def _conversational(reply):
    """A model-written conversational reply DataDesk can show: no numbers, codes, handles or action claims."""
    if not isinstance(reply, str):
        return ""
    reply = " ".join(reply.split())
    if not 0 < len(reply) <= 600 or re.search(r"\d", reply) or IDENTIFIER.search(reply) \
            or re.search(r"\b[PC]\d|<N|·|\[withheld\]", reply) or ACTION_CLAIM.search(reply):
        return ""
    return reply


def general(ctx, conversation, message, state, u):
    """Local fallback for a general knowledge question when no model answer can be shown."""
    from .glossary import answer, compared, lookup
    found = compared(message.text) or lookup(message.text)
    if found:
        # Session 17: a vetted short definition, labelled as general background, never company data.
        return Result("general", answer(found), {"aside": True})
    return Result("general", "That sounds like a general question. I can only answer it with AI switched on; "
                             "here I can find products, compare them, check supplier documents or prepare a record.",
                  {"aside": True})


def _uncertain(u, state):
    """Local understanding recognised a task but left values unplaced while a product is in progress."""
    in_progress = state.draft is not None or state.pending_create is not None
    notes = " ".join(u.extraction["notes"])
    if not in_progress or u.intent not in ("update", "search", "unclear"):
        return False
    if "millimetres" in notes or "comma" in notes:
        return False      # DataDesk offers the exact conversion itself (live run: the model only asked again)
    if (state.last or {}).get("field_focus") and "several unnamed" not in notes:
        return False      # DataDesk can offer the field just discussed as a one-tap choice
    return "several unnamed" in notes or "without a dimension name" in notes or u.reason == "unnamed value in a correction"


def _interpret(ctx, conversation, message, state, u, provider, *, opaque=False):
    """Ask the model what an unplaced message means, from a masked projection. Validate everything."""
    from .conversation import DISPATCH_FAILURES
    from .projection import Mask, masked_words
    from .structured import failure_code
    projected = state.results[:5]
    mask = Mask(ctx.workspace, [r["material_id"] for r in projected])
    words, numbers = masked_words(message.text, mask, include_numbers=not opaque)
    if sum(1 for w in words.split() if w != "·") < 1:
        # Nothing meaningful survives masking: answering locally costs nothing and reveals nothing.
        local = HANDLERS.get(u.intent, unclear)(ctx, conversation, message, state, u)
        return Result(local.intent, local.text, {**local.data, "worded_by": "local"})
    results = [{"ref": i + 1, "handle": mask.handle(row["material_id"]),
                **({} if opaque else {"family": row["family"], **row.get("dimensions", {})})}
               for i, row in enumerate(projected)]
    supported = CONFIGURED_INTENTS if opaque else INTERPRET_INTENTS
    fields = () if opaque else INTERPRET_FIELDS
    stage = ("draft" if state.draft else "proposal" if state.pending_create else "plan" if state.planned else "none")
    task = {}
    info = outstanding(ctx, conversation, state) if stage != "none" else None
    if info and not opaque and info["family"] in FAMILY_NAMES:
        task = {"family": FAMILY_NAMES[info["family"]], "missing": [_label(k) for k in info["needed"]][:8],
                "waiting_to_apply": bool(info["waiting"]) or stage == "proposal"}
    context = {"message": words, "numbers": sorted(numbers), "recent": _recent(conversation, message, mask),
               "results": results, "product_in_progress": stage != "none", "stage": stage, "task": task,
               "local_guess": u.intent if u.intent in supported else "unclear",
               "intents": list(supported), "fields": list(fields)}
    try:
        plan = provider.interpret(ctx, message, context)
    except ProviderUnavailable as exc:
        local = unclear(ctx, conversation, message, state, u)
        code = failure_code(exc)
        reason = DISPATCH_FAILURES.get(code, "the AI couldn't finish the request")
        return Result(local.intent, local.text, {**local.data, "failure": code, "worded_by": "local",
                                                "notice": f"I answered locally because {reason}."})
    problem = _invalid_plan(plan, numbers, len(projected))
    if problem or plan["intent"] not in supported or (opaque and plan["values"]):
        local = unclear(ctx, conversation, message, state, u)
        return Result("unclear", local.text, {**local.data, "failure": "invalid_interpretation", "worded_by": "local"})
    if plan["intent"] in CONVERSATIONAL:
        reply = _conversational(plan.get("reply"))
        if reply and plan["intent"] == "general":
            reply += " (General background, not checked against your company's records.)"
        if reply:
            return Result(plan["intent"], reply, {"aside": True, "worded_by": "ai", "interpreted_by": "ai"})
        local = HANDLERS[plan["intent"]](ctx, conversation, message, state, u)
        return Result(local.intent, local.text, {**local.data, "worded_by": "local", "interpreted_by": "ai",
                                                 "failure": "ungrounded" if plan.get("reply") else None})
    if plan["intent"] == "unclear" and u.intent not in ("unclear", "casual", "off_topic"):
        local = HANDLERS.get(u.intent, unclear)(ctx, conversation, message, state, u)
        return Result(local.intent, local.text, {**local.data, "worded_by": "local", "interpreted_by": "ai"})
    if plan["intent"] == "unclear":
        # Session 13: the model's free-text question was often generic ("Which one do you mean?"). DataDesk
        # now asks its own question built from the conversation, with selectable answers.
        local = clarify(ctx, conversation, message, state, u)
        if local is None and plan["question"].strip():
            # No product or results to build a specific question from: the model's own question is
            # usually more natural than the generic local prompt (already checked: no numbers or codes).
            fallback = unclear(ctx, conversation, message, state, u)
            return Result("unclear", plan["question"].strip(), {"suggestions": fallback.data.get("suggestions", []),
                                                               "worded_by": "ai", "interpreted_by": "ai"})
        local = local or unclear(ctx, conversation, message, state, u)
        return Result(local.intent, local.text, {**local.data, "worded_by": "local", "interpreted_by": "ai"})
    targets = [projected[i - 1] for i in plan["result_refs"]]
    if plan["intent"] == "restart" and (state.draft or state.pending_create or state.planned):
        # Dropping work is consequential: a model reading only offers it.
        return Result("clarify", "Do you want to drop the current suggestions and start again?",
                      {"worded_by": "local", "interpreted_by": "ai",
                       "suggestions": ["Start again", "What's still missing?"]})
    if plan["intent"] == "create":
        # A model-selected action or reference always needs the employee's express choice.
        option = "Create a new product"
        text = "Are you starting a new product?"
        typed = list(dict.fromkeys(c["value"] for k, c in u.extraction["claims"].items()
                                   if field_of(k) in ("mention", "reference")))
        if not targets and len(typed) == 1:
            found, _ = _resolve(ctx, [{"material_id": typed[0]}])
            targets = found[:1]
        if len(targets) == 1:
            code = targets[0]["material_id"]
            option += f" based on {code}"
            text = f"Do you want to use {code} as the reference for a new product?"
        return Result("clarify", text, {"worded_by": "local", "interpreted_by": "ai", "suggestions": [option]})
    extraction = dict(u.extraction)
    values = {v["field"]: numbers[v["number"]] for v in plan["values"]}
    employee_claims = u.extraction["claims"]
    unsafe = any(not _plain_millimetres(message.text, value)
                 or (field == "pack" and employee_claims.get(field, {}).get("value") != value)
                 or (field in employee_claims and employee_claims[field]["value"] != value)
                 for field, value in values.items())
    if unsafe:
        local = unclear(ctx, conversation, message, state, u)
        return Result("unclear", "I didn't use that number because it has another unit or describes a change. "
                                 "Give the exact value in millimetres with its name, for example “outer diameter 30 mm”.",
                      {**local.data, "failure": "unit_or_relative", "worded_by": "local"})
    if plan["intent"] in ("search", "closest") and values.get("nominal_mm"):
        extraction["search"] = {**(extraction.get("search") or {}), "near": values["nominal_mm"]}
    if plan["intent"] == "update" and values and (state.draft or state.pending_create):
        return _store_interpreted(ctx, conversation, message, state, values)
    from .intent import Understanding, _words
    return Understanding(plan["intent"], extraction, targets, _words(message.text), "interpreted by AI"), True


NOT_PLAIN_AFTER = re.compile(r"\s*(?:mm\b\s*(?=[a-z]))?(?:cm\b|m\b|metres?|meters?|in\b|inch|\"|”|mils?\b|/|wider|narrower|bigger|"
                             r"smaller|larger|thicker|thinner|longer|shorter|more|less|extra|or\b|to\s+\d|[-–]\s*\d)", re.I)
NOT_PLAIN_BEFORE = re.compile(r"(?:\bby|\bfrom|\bplus|\bminus|[+±–-]|/|\bnot|\bthan|\d\s+to)\s*$", re.I)


def _plain_millimetres(text, value):
    """True when every occurrence of the value is a plain millimetre quantity (review H2)."""
    found = False
    for match in re.finditer(r"(?<![\d.])" + re.escape(value) + r"(?![\d.])", text):
        found = True
        if NOT_PLAIN_AFTER.match(text[match.end():]) or NOT_PLAIN_BEFORE.search(text[:match.start()]):
            return False
    return found


def _invalid_plan(plan, numbers, result_count):
    if not isinstance(plan, dict) or set(plan) - {"reply"} != {"intent", "result_refs", "values", "question"} \
            or not isinstance(plan.get("reply", ""), str) or len(plan.get("reply", "")) > 900:
        return "shape"
    if plan["intent"] not in INTERPRET_INTENTS:
        return "intent"
    refs = plan["result_refs"]
    if not isinstance(refs, list) or len(refs) > 4 or any(type(r) is not int or not 1 <= r <= result_count for r in refs):
        return "refs"
    values = plan["values"]
    if not isinstance(values, list) or len(values) > 4 or any(
            not isinstance(v, dict) or set(v) != {"field", "number"} or v["field"] not in INTERPRET_FIELDS
            or v["number"] not in numbers for v in values) or len({v["field"] for v in values}) != len(values):
        return "values"
    question = plan["question"]
    if not isinstance(question, str) or len(question) > 300 or re.search(r"\d", re.sub(r"<N\d+>|\bP\d+\b", "", question)):
        return "question"
    if question and (CLAIM_WORDS.search(question) or NUMBER_WORDS.search(question)):
        return "question"
    return ""


def _store_interpreted(ctx, conversation, message, state, values):
    """Values the model assigned to fields. Each value is exactly what the employee typed (span-checked)."""
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        item = services._lock(ctx.workspace, locked.item_id) if locked.item_id else None
        parent = None if item else state.pending_create
        if (state.draft and (item is None or item.number != state.draft["number"])
                or item is None and (parent is None or not conversation.proposals.filter(pk=parent.pk,
                                                                                       status="pending").exists())):
            return Result("update", "The draft changed while I was checking this. Reopen it and try again.", {})
        family = item.family if item else parent.family
        stored = {}
        for key, value in values.items():
            match = re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d.])", message.text)
            checked = proposals.check_update(ctx, family, item, {"field": key, "value": value, "origin": "supplied"})
            if not match or not checked["ok"] or not _plain_millimetres(message.text, value):
                continue
            binding = {"kind": "interpreted", "message": message.pk, "field": key, "span": list(match.span()),
                       "value": value}
            conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                          base_number=item.number if item else None).update(status="stale")
            proposals.store(conversation, "field", field=key, value=value, family=family, origin="supplied",
                            draft_proposal=parent, base_number=item.number if item else None,
                            source={"boundary": binding, "interpreted": True})
            stored[key] = value
    if not stored:
        return Result("update", "I couldn't use those values. Name each dimension in millimetres.", {})
    return Result("update", "Suggested: " + ", ".join(_value_text(k, v) for k, v in stored.items())
                  + ". The AI matched your numbers to these fields, so please check them before applying.",
                  {"interpreted_by": "ai"})


# --------------------------------------------------------------------------------------------
# Read-only intents


def _suggestions(ctx):
    from .. import families
    examples = families.examples(ctx.workspace)
    return HELP_SUGGESTIONS if examples[1].startswith("Do we have any rod") else examples[1:]


PROPOSE_TERM = re.compile(r"^\s*propose\s+([a-z][a-z' -]{1,30}?)\s+as\s+a\s+search\s+term\s+for\s+grades?\s+(.+?)\s*$", re.I)


def propose_term(ctx, conversation, message, state, u):
    """Business learning from the conversation: the employee proposes a search term; nothing
    changes until someone else approves it on the Business knowledge page."""
    from django.core.exceptions import PermissionDenied, ValidationError
    from .. import knowledge
    match = PROPOSE_TERM.match(message.text)
    values = [v.strip() for v in re.split(r",|\band\b", match[2]) if v.strip()]
    try:
        item = knowledge.propose(ctx.user, ctx.workspace, "alias", match[1], payload={"field": "grade", "values": values},
                                 reason="Proposed from the assistant after a search that didn't recognise the word.")
    except PermissionDenied:
        return Result("propose_term", "Your account can't propose business knowledge. Ask a steward to add the term.", {})
    except ValidationError as exc:
        return Result("propose_term", "I couldn't propose that term: " + " ".join(exc.messages), {})
    return Result("propose_term", f"Proposed: searches for “{item.key}” would look for grades {', '.join(values)}. "
                                  "Nothing changes until someone else approves it on the Business knowledge page; "
                                  "after that, searches use it and show it as an approved term.", {"knowledge": [item.pk]})


def supplier_fill(ctx, conversation, message, state, u):
    """Seals and gaskets: fill what the product in progress is still missing from a confirmed supplier
    row that agrees with everything already known. Never overwrites; disagreements are reported."""
    from .. import sources
    from . import configured
    active_family = configured._active(state)
    if active_family and active_family not in FAMILY_NAMES:
        codes = [c["value"] for k, c in u.extraction["claims"].items()
                 if field_of(k) in ("supplier", "mention", "reference")]
        for code in codes:
            if sources.configured_code_rows(ctx.workspace, code):
                claims = {**u.extraction["claims"], "supplier": {"value": code}}
                return source(ctx, conversation, message, state, replace(u, extraction={**u.extraction, "claims": claims}))
        result = configured.route(ctx, conversation, message, state)
        if result is not None:
            return result
        return Result("source", "Give the supplier part number or a known product specification so I can look "
                                "for a matching row in the confirmed supplier documents.", {"local_only": True})
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        item = services._lock(ctx.workspace, locked.item_id) if locked.item_id else None
        parent = None if item else state.pending_create
        plan = state.planned if item is None and parent is None else None
        family = item.family if item else parent.family if parent else (plan or {}).get("family")
        if family not in FAMILY_NAMES:
            return Result("source", "First tell me which product or product family to check.", {})
        known = {}
        if item is not None:
            known.update({k: v for k, v in item.revisions.get(number=item.number).facts.items() if v not in services.EMPTY})
        if plan:
            preview, _workings, problem = _plan_preview(ctx, conversation, message, state, family)
            if problem:
                return Result("source", problem, {"local_only": True})
            known.update({k: v for k, v in preview.items() if k in SOURCE_FIELDS and k != "grade"})
        else:
            known.update({p.field: p.value for p in conversation.proposals.filter(
                kind="field", status="pending", draft_proposal=parent, base_number=item.number if item else None)})
        known.update({k: c["value"] for k, c in u.extraction["claims"].items() if k in SOURCE_FIELDS})
        chosen = _source_row(conversation, message, state, None, family) if state.sources and plan is None else None
        if chosen is not None:
            # Continuation (disclosure sweep): the employee chose a row DataDesk listed ("use the first supplier row",
            # "take the nominal and outer diameter from that supplier row"). Following DataDesk's own suggestion used
            # to list the same row again. The chosen row is the evidence; nothing already known is overwritten.
            return _fill_from_row(ctx, conversation, message, family, item, parent, known, chosen)
        searched = u.extraction.get("search") or {}
        stated = searched.get("near") or (searched.get("low") if searched.get("low") == searched.get("high") else "") \
            or (_one_size(message.text) if re.search(r"\bsupplier", message.text, re.I) else "")
        in_play = "" if known.get("supplier") or known.get("nominal_mm") else (
            stated or _size_in_play(ctx, conversation, message, state))
        if in_play:
            # Session 19 (R5): the size is already established by the plan or its reference; search with it.
            # Continuation: a size the employee states in this message ("for a 47.5 rod seal") wins over the
            # reference's size.
            listed = source(ctx, conversation, message, state, replace(u, extraction={
                **u.extraction, "search": {"near": in_play, "family": family}}))
            lead = (f"I checked the current supplier documents near {in_play} mm, the size you gave. " if stated else
                    f"The product in progress is around {in_play} mm (from its reference), so I checked the current "
                    f"supplier documents near that size. ")
            if listed.data.get("sources"):
                listed.text = lead + listed.text + (" Say “use the first supplier row” to suggest its values; "
                                                    "you still verify them.")
            else:
                listed.text = lead + "Nothing matched within the usual tolerance; give a supplier part number if you have one."
            return listed
        if not known.get("supplier") and not known.get("nominal_mm"):
            return Result("source", "Which supplier part or size should I look for? Give the supplier part number or "
                                    "the nominal diameter, and I'll check the confirmed supplier documents.",
                          {"suggestions": ["What's still missing?"]})
        supplier = known.get("supplier", "")
        rows = sources.find_rows(ctx.workspace, supplier=supplier, near=known.get("nominal_mm", ""),
                                 family=family, limit=None)
        compared = [(r, [k for k in SOURCE_FIELDS if r["values"].get(k) and known.get(k)
                         and not sources.same_value(k, r["values"][k], known[k])]) for r in rows]
        agreeing = [r for r, differ in compared if not differ and any(
            known.get(k) and sources.same_value(k, known[k], r["values"].get(k)) for k in SOURCE_FIELDS)]
        disagreements = [(row, fields) for row, fields in compared if fields]
        if disagreements and (supplier or not agreeing):
            row, differ = disagreements[0]
            said = ", ".join(f"{LABELS[k]} {row['values'][k]} (you have {known[k]})" for k in differ)
            return Result("conflict", f"{row['name']} row {row['row']} disagrees: {said}. "
                                      "I kept your values. Check which source is right.",
                          {"sources": [row]})
        if not agreeing:
            return Result("source", "No confirmed supplier row identifies this product type and matches its size "
                                    "or supplier part. Check the product type in the supplier preview.",
                          {"suggestions": ["What's still missing?"]})
        if len(sources.distinct_values(agreeing, SOURCE_FIELDS)) > 1:
            # Show a conflicting pair even when duplicates occupy the first displayed rows.
            first = agreeing[0]
            second = next(r for r in agreeing[1:] if len(sources.distinct_values([first, r], SOURCE_FIELDS)) > 1)
            if supplier:
                return Result("conflict", f"Confirmed rows for {supplier} disagree. Check the two sources before "
                                          "using either of them.", {"sources": [first, second]})
            codes = list(dict.fromkeys(r["values"].get("supplier", "") for r in (first, second)))
            return Result("source", f"{len(agreeing)} supplier rows fit what you've given but differ from each other. "
                                    "Check the rows and identify the right supplier part.",
                          {"sources": [first, second],
                           "suggestions": [f"Check the supplier sheet for supplier part {code}"
                                           for code in codes if code and len(codes) > 1]})
        row = agreeing[0]
        if plan:
            selected = {key: row[key] for key in ("document", "row", "name")}
            listed = ", ".join(_value_text(k, row["values"][k]) for k in ("nominal_mm", "outer_mm", "width_mm",
                                                                          "grade", "pack") if row["values"].get(k))
            part = row["values"].get("supplier", "")
            return Result("source", f"I found a match in {row['name']}, row {row['row']}"
                                   f"{' (supplier part ' + part + ')' if part else ''}{': ' + listed if listed else ''}. "
                                   "Give me the new product code and I'll show what that row can fill in; "
                                   "you verify the values.",
                          {"sources": [row], "planned": {**plan, "source": selected}, "questions": ["material_id"]})
        added = {}
        for key in SOURCE_FIELDS:
            value = row["values"].get(key)
            if not value or key in known:
                continue
            checked = proposals.check_update(ctx, family, item, {"field": key, "value": value, "origin": "imported"})
            if not checked["ok"]:
                continue
            binding = {"kind": "source", "document": row["document"], "row": row["row"], "field": key, "value": value}
            proposals.store(conversation, "field", field=key, value=value, family=family, origin="imported",
                            draft_proposal=parent, base_number=item.number if item else None,
                            source={"boundary": binding, "document": row["name"], "row": row["row"],
                                    **({"local": True} if key in LOCAL_FIELDS else {})})
            added[key] = value
    where = f"{row['name']} {'page ' + str(row['page']) if row.get('page') else 'row ' + str(row['row'])}"
    if not added:
        return Result("source", f"Supplier document {where} agrees with what's already there and adds nothing new.",
                      {"sources": [row]})
    text = (f"From supplier document {where}: " + ", ".join(_value_text(k, v) for k, v in added.items())
            + ". I kept everything you'd already given. Supplier values are suggestions until you verify them.")
    info = outstanding(ctx, conversation, load_state(conversation))
    if info and info["needed"]:
        text += f" Still needed: {_terms(info['needed'])}."
    return Result("source", text, {"sources": [row], "private": [v for k, v in added.items() if k in LOCAL_FIELDS]})


ROW_FIELD_WORDS = {"nominal_mm": r"\bnominal|\brod\s+(?:size|diameter)|\binner\b|\bbore\b|\bid\b",
                   "outer_mm": r"\bouter|\bod\b|\bgroove\b", "width_mm": r"\bwidth|\bwide\b|\bheight",
                   "pack": r"\bpack", "supplier": r"\bpart\s+(?:number|no\.?|code)|\bsupplier\s+(?:reference|code)"}
ALL_SIZES = re.compile(r"\b(?:sizes|dimensions|measurements|diameters)\b", re.I)


def _fill_from_row(ctx, conversation, message, family, item, parent, known, row):
    """Suggest values from the supplier row the employee chose. Only the fields the employee named ("the nominal and
    outer diameter"), or every missing value when none are named; a value already known is kept and any difference
    is reported. Runs inside supplier_fill's transaction."""
    named = [k for k, pattern in ROW_FIELD_WORDS.items() if re.search(pattern, message.text, re.I)]
    if ALL_SIZES.search(message.text):
        named = list(dict.fromkeys(named + ["nominal_mm", "outer_mm", "width_mm"]))
    wanted = named or list(SOURCE_FIELDS)
    differ = [k for k in SOURCE_FIELDS if row["values"].get(k) and known.get(k)
              and not sources_same(k, row["values"][k], known[k])]
    added, refused = {}, []
    for key in wanted:
        value = row["values"].get(key)
        if not value or key in known:
            continue
        checked = proposals.check_update(ctx, family, item, {"field": key, "value": value, "origin": "imported"})
        if not checked["ok"]:
            if key in named:      # a field the family doesn't use (a manufactured seal's supplier part) is skipped
                refused.append(key)
            continue
        binding = {"kind": "source", "document": row["document"], "row": row["row"], "field": key, "value": value}
        proposals.store(conversation, "field", field=key, value=value, family=family, origin="imported",
                        draft_proposal=parent, base_number=item.number if item else None,
                        source={"boundary": binding, "document": row["name"], "row": row["row"],
                                **({"local": True} if key in LOCAL_FIELDS else {})})
        added[key] = value
    where = f"{row['name']} {'page ' + str(row['page']) if row.get('page') else 'row ' + str(row['row'])}"
    parts = []
    if added:
        parts.append(f"From supplier document {where}: " + ", ".join(_value_text(k, v) for k, v in added.items())
                     + ". Supplier values are suggestions until you verify them.")
    missing_named = [k for k in named if not row["values"].get(k)]
    if missing_named:
        parts.append(f"That row doesn't give the {_terms(missing_named)}.")
    if differ:
        unit = lambda k: " mm" if k.endswith("_mm") else ""
        parts.append("I kept what you already have where the row differs: " + ", ".join(
            f"{LABELS[k]} {known[k]}{unit(k)} (the row says {row['values'][k]}{unit(k)})" for k in differ) + ".")
    if refused:
        parts.append(f"The row's {_terms(refused)} didn't pass DataDesk's checks, so I left "
                     f"{'it' if len(refused) == 1 else 'them'} out.")
    if not added and not differ and not missing_named and not refused:
        parts.append(f"Supplier document {where} agrees with what's already there and adds nothing new.")
    text = " ".join(parts)
    info = outstanding(ctx, conversation, load_state(conversation))
    if added and info and info["needed"]:
        text += f" Still needed: {_terms(info['needed'])}."
    return Result("source", text, {"sources": [row], "local_only": True,
                                   "private": [row["values"].get("supplier", "")] + [
                                       v for k, v in added.items() if k in LOCAL_FIELDS]})


def sources_same(key, a, b):
    from .. import sources
    return sources.same_value(key, a, b)


def suitability(ctx, conversation, message, state, u):
    named = [{"material_id": c["value"]} for k, c in u.extraction["claims"].items()
             if field_of(k) in ("compare", "mention", "reference")]
    if len(named) >= 2:
        compared = compare(ctx, conversation, message, state, replace(u, targets=named))
        compared.text += (" I can't say which is better for an application such as oil, pressure or temperature: "
                          "check the material grades and drawings with your engineer or the supplier's data sheet.")
        compared.data["configured"] = True    # contains a judgement caveat; answered locally
        return compared
    target = (u.targets or [None])[0]
    text = ("I can't judge whether a product suits an application such as a fluid, pressure or temperature: "
            "DataDesk only holds the recorded product data, and similar data doesn't prove suitability. ")
    if target and target.get("material_id"):
        found, _missing = _resolve(ctx, [target])
        if found:
            view = services.detail(ctx.user, ctx.workspace, found[0]["id"])
            facts = view["facts"]
            known = [f"{LABELS.get(k, k)} {v}{' mm' if k.endswith('_mm') else ''}" for k, v in facts.items()
                     if k in ("classification", "grade", "nominal_mm", "outer_mm", "width_mm") and v]
            text += f"What's recorded for {found[0]['material_id']}: {', '.join(known)}. "
    text += "Check the material grade and the drawing with your engineer or the supplier's data sheet."
    return Result("suitability", text, {"suggestions": ["Compare the first two", "Where did that grade come from?"]})


def availability(ctx, conversation, message, state, u):
    from .conversation import DISPATCH_FAILURES
    from .providers import AIConfig

    previous = state.last.get("failure")
    if previous in DISPATCH_FAILURES:
        text = f"I answered locally because {DISPATCH_FAILURES[previous]}."
    elif AIConfig.load().provider == "openai":
        text = ("The AI only helps read requests and word replies. If it stops, even halfway through, I carry on with DataDesk's own rules and say so; "
                "the conversation, the plan and your suggestions are kept, and nothing is half-saved. Searching, the product forms, verifying, approval and Excel "
                "all work without it.")
    else:
        text = "This conversation uses DataDesk's local assistant. You can still search, compare and prepare drafts."
    return Result("availability", text, {"aside": True})


def casual(ctx, conversation, message, state, u):
    text = "Happy to help."
    if state.planned and not state.planned.get("material_id"):
        text += " Send me the new product code whenever you're ready."
    elif state.pending_create or state.draft:
        text += " We can pick up where we left off whenever you're ready."
    return Result("casual", text, {"aside": True})


def changes(ctx, conversation, message, state, u):
    """Session 25: what changed against the reference (product in progress) or between a product's last two revisions.
    Only fields this role may see are compared; restricted values never appear."""
    if (state.draft or state.pending_create or state.planned) and not u.targets:
        return provenance(ctx, conversation, message, state, replace(u, targets=[], reason="changes in progress"))
    target = (u.targets or [state.focus] if (u.targets or state.focus) else [None])[0]
    found, _missing = _resolve(ctx, [target]) if target else ([], [])
    if not found:
        return Result("changes", "Which product should I compare with its earlier revision? Give its code.",
                      {"local_only": True})
    item = Item.objects.get(pk=found[0]["id"])
    visible = set(services._fields(ctx.role, item.family)) - set(PRIVATE_COMPARE)
    revisions = list(item.revisions.order_by("-number")[:2])
    if len(revisions) < 2:
        return Result("changes", f"{item.material_id} has only one revision, so there is nothing earlier to compare.",
                      {"local_only": True})
    new, old = revisions[0].facts, revisions[1].facts
    first = services.first_submitted(item)            # Session 32 (D-204): the numbers the product page shows
    shown = [services.shown_revision(r.number, first) for r in revisions]
    changed = [k for k in sorted(visible) if new.get(k, "") != old.get(k, "")]
    if not changed:
        return Result("changes", f"{shown[0]} of {item.material_id} has the same values you can see as "
                                 f"{shown[1].lower()} (only verification or approval details changed).",
                      {"local_only": True})
    lines = "; ".join(f"{LABELS.get(k, _label(k))}: {old.get(k) or 'empty'} → {new.get(k) or 'empty'}" for k in changed)
    return Result("changes", f"{item.material_id}, {shown[1].lower()} → {shown[0].lower()}: {lines}.",
                  {"local_only": True, "focus": _ref(found[0])})


def off_topic(ctx, conversation, message, state, u):
    text = "I can't help with that here. I can help you find products, check supplier information or prepare a record."
    return Result("off_topic", text, {"aside": True})


def terminology(ctx, conversation, message, state, u):
    from .. import knowledge
    from .conversation import PREFIX_QUESTION

    match = PREFIX_QUESTION.search(message.text)
    if not match:
        return conventions(ctx, conversation, message, state, u)
    term = match[1]
    named = [{"material_id": claim["value"]} for key, claim in u.extraction["claims"].items()
             if field_of(key) in {"mention", "reference", "compare"}]
    targets, _ = _resolve(ctx, named[:1] or ([state.focus] if state.focus else []))
    prefix = ""
    family = targets[0]["family"] if targets else ""
    if targets and targets[0]["material_id"].casefold().startswith(term.casefold() + "-"):
        ident = targets[0]["material_id"]
        prefix = f"{term} is the prefix on {ident}, a {_family_name(family)}. "
    _, aliases = knowledge.resolve_words(ctx.workspace, [term], family)
    expansion = aliases.get(term)
    if expansion:
        phrase = ", ".join(expansion["values"])
        return Result("terminology", prefix + f"In approved company search terms, {term} maps to {phrase}.",
                      {"aside": True})
    from .glossary import answer, lookup
    found = lookup(message.text)
    if found:
        return Result("terminology", prefix + answer(found), {"aside": True})
    from . import query as catalogue_query
    lexicons = catalogue_query.lexicon(ctx.workspace)
    for words in lexicons.values():
        field = words.aliases.get((term.lower(),))
        if field and words.label_of(field).lower() != term.lower():
            # "what does OD mean on these?": a short name of a recorded field.
            return Result("terminology", f"{term} is short for {words.label_of(field)}: the {words.label_of(field)} recorded for {words.plural}"
                          f"{', in millimetres' if field.endswith('_mm') else ''}.", {"aside": True})
    for words in lexicons.values():
        # Session 26: no convention explains it, but the records do say where it is used.
        hit = words.values.get(catalogue_query.squash(term))
        if hit:
            key, value = sorted(hit)[0]
            count = catalogue_query.rows_of(ctx.workspace, words.key).filter(**{f"facts__{key}": value}).count()
            prefix += f"{value} is a {words.label_of(key)} recorded on {count} approved {words.plural}. "
            break
    return Result("terminology", prefix + f"I haven't found an approved convention that explains what {term} stands for.",
                  {"aside": True})


def help_(ctx, conversation, message, state, u):
    if u.reason == "no code was suggested":
        return no_code_suggested(ctx, conversation, state)
    return Result("help", HELP_TEXT, {"suggestions": _suggestions(ctx)})


def explain(ctx, conversation, message, state, u):
    last = state.last.get("intent")
    comparison = (state.last or {}).get("comparison") or (state.comparison if last in ("compare", "explain") else None)
    if comparison:
        sentences = plain_differences(comparison)
        names = comparison["products"]
        if sentences:
            text = ("In plain terms: " + "; ".join(sentences) + ". Everything else I compared is the same. "
                    "Those are only the recorded differences: they don't tell us which one suits a particular "
                    "job, so check the application, material and drawing before choosing.")
        else:
            text = (f"{' and '.join(names)} have the same recorded technical values, so one may be a duplicate. "
                    "Check them before creating another product.")
        return Result("explain", text, {"comparison": comparison, "compared": state.compared})
    if last in ("create", "update") and (state.pending_create or state.draft):
        # "Why did you do that?" right after a suggestion is answered with where each value came from.
        sourced = provenance(ctx, conversation, message, state, u)
        sourced.text += " Nothing changes until you apply the suggestions, and you verify each value."
        return sourced
    text = {
        "search": "I searched approved products only, using the family, sizes and terms you gave. Results are "
                  "ordered by how close their recorded nominal diameter is to what you asked for, then by the "
                  "other dimensions you named. Similar dimensions don't prove a product is interchangeable.",
        "closest": "“Closest” means the smallest difference in recorded dimensions from what you asked for, "
                   "nominal diameter first. It doesn't check materials, application or the drawing, so please "
                   "confirm suitability before reusing it.",
        "compare": "The comparison shows each product's latest information you're allowed to see. Values marked "
                   "different are exact differences in the recorded data.",
        "create": "I prepared suggestions only. Nothing changes until you apply them, and you still verify each "
                  "technical value before the record goes for review.",
    }.get(last, "I answer from approved records in this workspace and the details you give me. I suggest changes; "
                "you decide what to apply and verify.")
    return Result("explain", text, {"suggestions": ["What else do you need?", "Start again"]})


def _criteria(u, state, ctx):
    extraction = u.extraction
    claims = extraction["claims"]
    search = extraction["search"] or {}
    from .. import knowledge
    family = claims.get("family", {}).get("value", "") or search.get("family", "")
    criteria = finder.Criteria(family=family, near=search.get("near", ""), low=search.get("nominal_min", ""),
                               high=search.get("nominal_max", ""))
    for key in ("outer_mm", "width_mm", "pack", "grade", "classification"):
        if key in claims:
            criteria.exact[key] = claims[key]["value"]
    if "nominal_mm" in claims and not (criteria.low or criteria.high):
        criteria.near = claims["nominal_mm"]["value"]
    # Session 25 (D-138): exact unless the employee's own words make the size approximate ("around 20", "closest").
    criteria.approximate = finder.approximate_in(u.extraction.get("text", "")) or u.intent == "closest"
    exact = re.search(r"\b(?:only|just|exactly)\s+(?:the\s+)?(\d+(?:\.\d+)?)\s*(?:mm|mil|millimet\w*)?\b(?!\s*(?:wider|"
                      r"narrower|bigger|smaller|larger))", u.extraction.get("text", ""), re.I)
    if exact and criteria.near == exact[1]:
        # "just the 19 mm ones": that exact nominal size, not everything near it (Session 16).
        criteria.low = criteria.high = exact[1]
        criteria.near = ""
    # A typed code that is really a grade or classification (e.g. "PU93 rod seals") filters by it.
    from ..catalogue import facets, released_revisions
    mentions = [c["value"] for k, c in claims.items() if field_of(k) == "mention"]
    if mentions:
        vocab = facets(released_revisions(ctx.workspace))
        for value in mentions:
            for name in ("grade", "classification"):
                hit = next((v for v in vocab[name] if v.lower() == value.lower()), None)
                if hit and name not in criteria.exact:
                    criteria.exact[name] = hit
    words, aliases = knowledge.resolve_words(ctx.workspace, u.words, family)
    criteria.words = words
    criteria.knowledge = aliases
    if not criteria.family and aliases:
        criteria.family = next((a["family"] for a in aliases.values() if a.get("family")), "")
    criteria.kept = []
    previous = state.criteria if state is not None else None
    if previous and u.reason == "widen the previous results":
        # S18-F21: "go back to all materials" keeps the family, size and other details and drops only what is named.
        from .intent import EXPAND
        said = EXPAND.search(u.extraction.get("text", "")).group(0).lower()
        drop = {"grade"} if re.search(r"material|grade", said) else {"classification"}
        widened = finder.Criteria(family=previous.get("family", ""), near=previous.get("near", ""),
                                  low=previous.get("low", ""), high=previous.get("high", ""))
        widened.approximate = bool(previous.get("approximate"))
        widened.exact = {k: v for k, v in (previous.get("exact") or {}).items() if k not in drop}
        # Classification words stay when only the material is widened; "all types" drops them too.
        widened.words = [] if "classification" in drop else list(previous.get("words", []))
        widened.knowledge = {}
        widened.kept = [_describe_criteria(widened)] if _describe_criteria(widened) else []
        return widened
    if previous and _refines(u, criteria):
        # A refinement keeps everything the employee hasn't changed (Session 16): "only rod seals" keeps
        # the 20 mm size; "make that 19" keeps the family.
        sized = criteria.near or criteria.low or criteria.high
        if not sized and (previous.get("near") or previous.get("low") or previous.get("high")):
            criteria.near, criteria.low, criteria.high = previous.get("near", ""), previous.get("low", ""), \
                previous.get("high", "")
            criteria.approximate = criteria.approximate or bool(previous.get("approximate"))
            criteria.kept.append(_describe_criteria(finder.Criteria(near=criteria.near, low=criteria.low,
                                                                    high=criteria.high,
                                                                    approximate=criteria.approximate)))
        if not criteria.family and previous.get("family"):
            criteria.family = previous["family"]
            criteria.kept.append(FAMILY_PLURAL.get(criteria.family, criteria.family))
        moved = bool(criteria.family and previous.get("family") and criteria.family != previous["family"])
        for key, value in (previous.get("exact") or {}).items():
            if key in ("outer_mm", "width_mm") and (moved or criteria.family == "gasket"):
                continue        # Session 26: a seal's outer diameter is not a condition for the gaskets asked for next
            if key not in criteria.exact and not (key in ("grade", "classification") and criteria.words):
                criteria.exact[key] = value
                criteria.kept.append(f"{LABELS.get(key, key)} {value}")
    return criteria


def _refines(u, criteria):
    """A request that leaves out the size or the family refines the previous search instead of replacing it."""
    if u.intent not in ("search", "closest") and not re.search(r"\b(?:only|just|those|these|them|ones)\b|^\W*(?:and\s+)?"
                                                                r"(?:any|what\s+about|how\s+about)\b",
                                                                (u.extraction or {}).get("text", ""), re.I):
        return False
    return not ((criteria.near or criteria.low or criteria.high) and criteria.family)


def _criteria_memory(c):
    return {"family": c.family, "near": c.near, "low": c.low, "high": c.high, "approximate": c.approximate,
            # Session 26: only the words the catalogue matched are part of the search. "hiya", "switching over" used to be
            # remembered as conditions, and every later refinement of that search was lost.
            "exact": {k: v for k, v in c.exact.items()}, "words": list(getattr(c, "matched_words", c.words))}


def _mm_text(value):
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except Exception:
        return str(value)


def _describe_criteria(c):
    parts = []
    if c.near:
        parts.append(f"around {c.near} mm nominal" if c.approximate else f"{c.near} mm nominal")
    elif c.low and c.high and c.low == c.high:
        parts.append(f"{c.low} mm nominal")
    elif c.low or c.high:
        parts.append(f"between {c.low or '0'} and {c.high or 'any'} mm nominal")
    for key in ("outer_mm", "width_mm"):
        if key in c.exact:
            parts.append(f"{LABELS[key]} {c.exact[key]} mm")
    if "pack" in c.exact:
        parts.append(f"{c.exact['pack']} per pack")
    for key in ("grade", "classification"):
        if key in c.exact:
            parts.append(f"{LABELS[key]} {c.exact[key]}")
    matched = [w for w in c.words if w in getattr(c, "matched_words", c.words)]
    if matched:
        parts.append("matching “" + " ".join(matched) + "”")
    return ", ".join(parts)


def _brief(row):
    dims = row["dimensions"]
    sizes = " × ".join(f"{dims[k]}" for k in ("nominal_mm", "outer_mm", "width_mm") if k in dims)
    extra = f", {dims['pack']} per pack" if "pack" in dims else ""
    grade = f", grade {row['grade']}" if row.get("grade") else ""
    return f"{row['material_id']} ({sizes} mm{grade}{extra})"


def _configured_search(ctx, message, state=None, structured=None):
    previous = state.configured_search if state else None
    found = finder.find_configured(ctx.user, ctx.workspace, message.text, previous=previous, structured=structured)
    if found is None:
        return None
    described = ", ".join(f"{_label(k)} {v}" for k, v in found["filters"].items())
    if found["any_of"]:
        described += (", " if described else "") + ", ".join(f"{_label(k)} {' or '.join(v)}"
                                                             for k, v in found["any_of"].items())
    # A size ranked by closeness (no exact match) stays part of the search for later refinements.
    memory = {"family": found["family"], "filters": {**found["filters"], **found.get("nearest", {})},
              "any_of": found["any_of"], "ranges": found.get("ranges", {})}
    symbols = {">": "over", "<": "under", ">=": "at least", "<=": "at most"}
    if found.get("ranges"):
        # Session 25: an inclusive range is described once ("length 25 to 40"), not as two half-labelled limits.
        ranges = dict(found["ranges"])
        parts = []
        for key in sorted({k.split("__")[0] for k in ranges}):
            low, high = ranges.get(key + "__min"), ranges.get(key + "__max")
            if low and high:
                parts.append(f"{_label(key)} {low[1]} to {high[1]}")
            for k in (key, key + "__min", key + "__max"):
                if k in ranges and not (low and high and k != key):
                    op, v = ranges[k]
                    parts.append(f"{_label(key)} {symbols[op]} {v}")
        described += (", " if described else "") + ", ".join(parts)
    notes = [n[0].upper() + n[1:] + ("" if n.endswith(".") else ".") for n in found["notes"]]
    if found["refined"] and not any(n.startswith("I kept ") for n in notes):
        notes.insert(0, "I kept your earlier search details and changed only what you just said.")
    if found.get("nearest"):
        described += (", " if described else "") + ", ".join(f"{_label(k)} close to {v}" for k, v in found["nearest"].items())
    if not found["results"]:
        return Result("search", f"I couldn't find any approved {found['label']}{' with ' + described if described else ''}."
                      + "".join(" " + n for n in notes if n.startswith("Nothing has ")),
                      {"results": [], "notes": notes, "configured_search": memory,
                       "suggestions": ["Start again"]})
    singular = ((families.spec(found.get("family") or "") or {}).get("label", "") or "").lower()
    label = singular if found["total"] == 1 and singular else found["label"]
    text = (f"I found {found['total']} approved {label}{' with ' + described if described else ''}. "
            + (("Here are the five closest. " if found.get("nearest") else "Here are the first five. ")
               if found["total"] > 5 else "")
            + "First: " + ", ".join(f"{r['material_id']} ({r['summary']})" for r in found["results"][:3]) + ".")
    top = found["results"][0]["material_id"]
    return Result("search", text, {"results": found["results"], "notes": notes, "configured_search": memory,
                                   "local_only": found["refined"], "exact_missing": bool(found.get("nearest")),
                                   "suggestions": (["Compare the first two"] if len(found["results"]) > 1 else [])
                                   + [f"Create a new product based on {top}"]})


def search(ctx, conversation, message, state, u, criteria=None):
    if criteria is None:
        configured = _configured_search(ctx, message, state)
        if configured is not None:
            return configured
        criteria = _criteria(u, state, ctx)
    if criteria is not None and not criteria.family and not any(
            k in FAMILY_NAMES for k, _l in families.workspace_families(ctx.workspace)):
        # S18-F23: a business without seals or gaskets never gets the seal search (it showed empty "( mm)" rows).
        labels = [label.lower() + "s" for _k, label in families.workspace_families(ctx.workspace)]
        return Result("search", "I couldn't tell what to search for. Name the product and a detail, for example "
                                f"“{labels[0] if labels else 'bolts'} in M10”.", {"results": []})
    if criteria.empty():
        return Result("search", "What should I look for? You can give a product type and size, for example "
                                "“rod seals around 20 mm” or “gaskets between 15 and 25 mm”.",
                      {"suggestions": ["Rod seals around 20 mm", "Gaskets between 15 and 25 mm"]})
    found = finder.find(ctx.user, ctx.workspace, criteria)
    criteria.matched_words = [w for w in criteria.words if w not in found["unmatched"]]
    memory = _criteria_memory(criteria)
    rows = found["results"]
    what = FAMILY_PLURAL[criteria.family]
    described = _describe_criteria(criteria)
    restricted = [w for w in found["unmatched"] if w in COST_WORDS]
    judgement = [w for w in found["unmatched"] if w in SUITABILITY_WORDS]
    unmatched = [w for w in found["unmatched"] if w not in COST_WORDS and w not in SUITABILITY_WORDS
                 and w not in FILLER_WORDS]
    from .projection import VOCAB
    hinted = _terminology_hints(ctx, unmatched)
    notes = [_unknown_note(w, near) for w, near in _technical_unknowns(ctx, unmatched).items()
             if w not in VOCAB and w not in COMMON_WORDS and w not in hinted]
    chips = [v for k, v in hinted.items() if k.startswith("__chip__")]
    notes += [v for k, v in hinted.items() if not k.startswith("__chip__")]
    priced = "I can't search or rank by price or cost: that information is restricted. " if restricted else ""
    for word in unmatched:
        if word in hinted:
            # Session 26: a trade name ("viton") was neither used nor mentioned in the reply itself.
            priced += f"I haven't filtered by “{word}”: it isn't an approved search term here. "
    if judgement:
        notes.append("I can't judge whether a product suits an application; I only compare recorded data. "
                     "Check the application with your engineer or the drawing.")
    found["unmatched"] = unmatched
    if u.extraction["notes"]:
        # Cycle 4 (E25-02): in a search, "used only to search" is exactly what happened; saying so made the model
        # doubt the size and ask which dimension it was.
        notes += [n[0].upper() + n[1:] + "." for n in u.extraction["notes"] if "only to search" not in n]
    if getattr(criteria, "kept", None):
        notes.insert(0, "I kept your earlier " + " and ".join(criteria.kept) + " and changed only what you just said.")
    if not rows:
        text = f"I couldn't find any approved {what}{' ' + described if described else ''}."
        if criteria.near:
            text += " Try a wider size range, or check the family."
        return Result("search", text, {"results": [], "criteria": described, "notes": notes,
                                       "unmatched": found["unmatched"], "search_criteria": memory,
                                       "suggestions": ["Try a wider size range"]})
    count = found["total"]
    lead = f"I found {count} approved {what}{' ' + described if described else ''}."
    if count > len(rows):
        lead += f" Here are the {len(rows)} closest."
    top = ", ".join(_brief(r) for r in rows[:3])
    ranking = found.get("ranking")
    if found.get("exact_missing"):
        # Session 25 (D-138): the requested size is never silently widened. Nearby sizes are offered separately.
        others = _describe_criteria(finder.Criteria(exact=criteria.exact, words=criteria.words))
        asked = found.get("asked") or criteria.near or criteria.low
        text = (f"None of the approved {what}{' with ' + others if others else ''} has exactly {_mm_text(asked)} mm nominal. "
                f"The nearest sizes, shown as alternatives rather than matches: {top}.")
        return Result("search", text, {"results": _keep(rows), "criteria": described, "notes": notes,
                                       "unmatched": found["unmatched"], "search_criteria": memory, "ranking": "near",
                                       "exact_missing": True, "knowledge": [k["id"] for k in found["used_knowledge"]],
                                       "suggestions": chips[:1] + [f"Show everything around {_mm_text(asked)} mm"]})
    if found.get("unmatched_sizes"):
        # Session 26 (S26-03): none has the stated outer diameter or width; the rows are alternatives, never matches.
        missing = " or ".join(f"{LABELS[k]} {criteria.exact[k]} mm" for k in found["unmatched_sizes"])
        rest = finder.Criteria(family=criteria.family, near=criteria.near, low=criteria.low, high=criteria.high, words=criteria.words,
                               exact={k: v for k, v in criteria.exact.items() if k not in found["unmatched_sizes"]})
        rest.matched_words = criteria.matched_words
        others = _describe_criteria(rest)
        return Result("search", f"None of the approved {what}{' ' + others if others else ''} has {missing}. The nearest, shown as alternatives "
                                f"rather than matches: {top}.",
                      {"results": _keep(rows), "criteria": described, "notes": notes, "unmatched": found["unmatched"],
                       "search_criteria": memory, "ranking": "near", "exact_missing": True,
                       "knowledge": [k["id"] for k in found["used_knowledge"]]})
    if ranking == "exact":
        text = f"{lead} {'First ' + str(min(3, len(rows))) + ': ' if len(rows) > 3 else ''}{top}."
    elif ranking in ("near", "dimensions"):
        text = f"{lead} Closest first: {top}."
    elif ranking == "range":
        text = f"{lead} Smallest first: {top}."
    else:
        text = (f"{lead} You didn't give a size, so these are listed smallest first: {top}. "
                "Tell me the size you need and I'll rank them by how close they are.")
    if count > len(rows) and ranking not in ("near", "dimensions"):
        text = text.replace(f" Here are the {len(rows)} closest.", f" Here are the first {len(rows)}.")
    text = priced + text
    suggestions = ["Which one is closest?", "Compare the first two",
                   f"Create a new product based on {rows[0]['material_id']}"] if len(rows) > 1 else \
        [f"Create a new product based on {rows[0]['material_id']}"]
    return Result("search", text, {"results": _keep(rows), "criteria": described, "notes": notes,
                                   "unmatched": found["unmatched"], "search_criteria": memory, "ranking": ranking,
                                   "knowledge": [k["id"] for k in found["used_knowledge"]],
                                   "suggestions": chips[:1] + suggestions})


def _technical_unknowns(ctx, words):
    """{word: closest catalogue term or ""} for unmatched words that plausibly name a grade or classification.

    Ordinary conversation words ("yo", "sitting", "system") are simply not filters, so they get no warning.
    A word earns a note only when it contains a digit (code-like, e.g. "N80") or nearly matches a real
    grade or classification word in this catalogue (e.g. "compct" -> "compact"). Session 16.
    """
    from difflib import get_close_matches
    from ..catalogue import facets, released_revisions
    if not words:
        return {}
    vocab = facets(released_revisions(ctx.workspace))
    terms = {t.lower() for t in vocab["grade"]} | {w.lower() for c in vocab["classification"]
                                                   for w in re.findall(r"[A-Za-z][A-Za-z-]{2,}", c)}
    found = {}
    from .vocabulary import WORDS, repair
    for word in words:
        if repair(word) in WORDS:
            continue          # a misspelt ordinary or family word ("gaskit", "thats") is not a missing term
        close = get_close_matches(word.lower(), sorted(terms), n=1, cutoff=0.75)
        if re.search(r"\d", word) or close:
            found[word] = close[0] if close else ""
    return found


def _unknown_note(word, near):
    if near:
        return f"I didn't filter by “{word}”. Did you mean “{near}”? Say it that way and I'll use it."
    return f"I didn't recognise “{word}” as a grade, classification or approved term, so I didn't filter by it."


def _terminology_hints(ctx, words):
    """{word: note} for trade names whose usual grade codes appear in this catalogue."""
    if not any(w in TERMINOLOGY for w in words):
        return {}
    from ..catalogue import facets, released_revisions
    grades = facets(released_revisions(ctx.workspace))["grade"]
    hints = {}
    for word in words:
        prefixes = TERMINOLOGY.get(word)
        if not prefixes:
            continue
        related = [g for g in grades if any(g.upper().startswith(p) and (len(p) > 1 or g[1:2].isdigit()) for p in prefixes)][:6]
        if related:
            hints[f"__chip__{word}"] = f"Propose {word} as a search term for grades {', '.join(related)}"
            hints[word] = (f"“{word}” usually refers to {prefixes[0]} material. Grades in your catalogue that may be "
                           f"related: {', '.join(related)}. I didn't filter by them because similar names aren't always "
                           f"the same material; say “grade {related[0]}” to search one, or ask a steward to approve "
                           f"“{word}” as a search term in Business knowledge.")
        else:
            hints[word] = f"“{word}” usually refers to {prefixes[0]} material, but no approved grade in your catalogue looks related."
    return hints


def _keep(rows):
    return [{k: r[k] for k in ("id", "material_id", "family", "number", "classification", "grade", "dimensions",
                                "reasons", "cautions", "distance") if k in r} for r in rows]


def _closest_by_all_sizes(ctx, state):
    """Session 27.1: "what's closest?" after asking for 65 × 77 × 6.3: every stated size counts, the stated type and material stay."""
    from decimal import Decimal
    from . import answers, query as q
    asked = q.from_legacy(state.criteria, state.configured_search, q.lexicon(ctx.workspace))
    sizes = [c for c in asked.conditions if c.numeric_equal] if asked is not None and len(asked.families) == 1 else []
    if len(sizes) < 2:
        return None
    words = q.lexicon(ctx.workspace)[asked.families[0]]
    others = replace(asked, conditions=tuple(c for c in asked.conditions if c not in sizes), extreme=None)
    ranked = []
    for rev in q.select(ctx.workspace, others):
        held = [q.decimal(rev.facts.get(c.field)) for c in sizes]
        if None not in held:
            ranked.append((sum((abs(h - c.values[0]) for h, c in zip(held, sizes)), Decimal(0)), rev.item.material_id, rev))
    ranked.sort(key=lambda row: row[:2])
    if not ranked:
        return None
    best = ranked[0][2]
    off = [f"{words.label_of(c.field)} {best.facts[c.field]} instead of {q.plain(c.values[0])}" for c in sizes if q.decimal(best.facts[c.field]) != c.values[0]]
    cards = [q.card(rev) for _gap, _code, rev in ranked[:5]]
    tied = [code for gap, code, _rev in ranked[:5] if gap == ranked[0][0]]
    text = f"{answers.join(tied)} {'is' if len(tied) == 1 else 'are equally'} closest" + (f": {', '.join(off)}." if off else ": every size matches.")
    return Result("closest", text + " The next ones are below, nearest first. Similar sizes don't prove it's interchangeable.",
                  {"results": cards, "highlight": tied[0] if len(tied) == 1 else None, "local_only": True, "search_criteria": state.criteria,
                   "configured_search": state.configured_search, "focus": _ref(cards[0]) if len(tied) == 1 else None})


def closest(ctx, conversation, message, state, u):
    configured = _configured_search(ctx, message, state) if u.extraction["search"] is None else None
    if configured is not None and configured.data.get("results"):
        best = configured.data["results"][0]
        configured.text = (f"Closest by the details you gave: {best['material_id']} ({best['summary']}). "
                           + configured.text + " Matching details don't prove it's interchangeable, so check it "
                           "before reusing it.")
        configured.data.update({"highlight": best["material_id"], "focus": _ref(best)})
        return Result("closest", configured.text, configured.data)
    rows = state.results
    search_data = {}
    if u.extraction["search"] or (not rows and u.extraction["claims"].get("family")):
        searched = search(ctx, conversation, message, state, u)
        rows = searched.data.get("results", [])
        if not rows:
            return Result("closest", searched.text, searched.data)
        search_data = {k: searched.data[k] for k in ("search_criteria", "configured_search", "ranking")
                       if k in searched.data}
    if not rows:
        return Result("closest", "I don't have any search results to choose from yet. What are you looking for? "
                                 "For example “rod seals around 18 mm”.", {"suggestions": ["Rod seals around 18 mm"]})
    active = state.criteria or {}
    if not (u.extraction["search"] or active.get("near") or (active.get("exact") or {}).get("outer_mm")
            or (active.get("exact") or {}).get("width_mm")):
        # Never call something "closest" without a size to measure against (Session 16).
        return Result("closest", "Closest to what size? These results weren't ranked by size because no size was "
                                 "given. Tell me the nominal diameter you need, for example “around 20 mm”.",
                      {"suggestions": ["Around 20 mm", "Around 18 mm"]})
    sized = _closest_by_all_sizes(ctx, state) if not u.extraction["search"] else None
    if sized is not None:
        return sized
    best, runner = finder.closest(rows)
    reasons = "; ".join(best["reasons"]) or "it is the nearest recorded size"
    # Session 25: the opening sentence had been lost, so every unique "closest" answer raised an error (a server error
    # in the offline path; the live path fell back). Found by the offline run of the matched set.
    shown = _brief(best) if best.get("dimensions") else f"{best['material_id']} ({best.get('summary', '')})"
    text = f"Closest by the recorded values: {shown} - {reasons[0].lower() + reasons[1:]}."
    if best.get("cautions"):
        text += " Note: " + "; ".join(c[0].lower() + c[1:] for c in best["cautions"]) + "."
    if runner and runner["distance"] == best["distance"]:
        tied = [row["material_id"] for row in rows if row["distance"] == best["distance"]]
        text = (f"{', '.join(tied)} tie on the recorded search criteria: {reasons[0].lower() + reasons[1:]}. "
                "Compare the other recorded dimensions, classification and grade before choosing a reference.")
    elif runner:
        text += f" Next closest is {_brief(runner)}."
    text += " Similar dimensions don't prove it's interchangeable, so check the application and drawing."
    unique = runner is None or runner["distance"] != best["distance"]
    return Result("closest", text, {**search_data, "results": rows, "focus": _ref(best) if unique else None,
                                    "local_only": True, "highlight": best["material_id"] if unique else None,
                                    "suggestions": [f"Create a new product based on {best['material_id']}",
                                                    "Compare the first two"]})


SUPPLIER_HAS = re.compile(r"\b(?:does|do|did|has|have)\s+(?:the|our|a|any)\s+suppliers?(?:'s)?\s+(?:\w+\s+)?(?:have|has|list|lists|"
                          r"carry|carries|stock|stocks|got|offer|offers|sell|sells)\b|\bsuppliers?\s+(?:have|has|lists?|carry|"
                          r"stock)\s+(?:a|an|any)\b", re.I)
BASE_PHRASE = re.compile(r"\b(?:from|off|like|using|copy(?:ing)?|on)\s+(?:the|that|this)\b|\bas\s+(?:the|a)\s+(?:base|"
                         r"reference|starting\s+point)\b", re.I)


def _deterministic_resolution(ctx, conversation, message, state, u):
    """Session 25: DataDesk's own resolution of described references and comparisons for the offline path (also used
    after a provider failure). It reuses the agent's resolver (agent.Turn: described_pair, ambiguous_side, select_text),
    so both paths read the employee's description the same way. Returns (understanding, clarifying Result or None)."""
    from dataclasses import replace as _replace
    from .agent import COMPARE_WORDS, DESCRIBED_ONE, Turn
    from .interpretation import description_part
    from .objectives import CREATE_CUE, analyse
    text = message.text
    if u.intent in ("restricted", "suitability", "action", "approval_workflow", "about") or state.draft or u.reason == "create from supplier row":
        return u, None              # Session 28: a supplier row chosen by its number is not a described catalogue reference
    analysis = analyse(text, u, state)
    from .requests import asks_only
    question = bool(re.search(r"\?\s*$", text)) or asks_only(text) or bool(re.match(r"\s*any\b", text, re.I))     # "do one like ..." is a request
    if SUPPLIER_HAS.search(text) and (u.intent in ("search", "unclear", "lookup", "closest") or question) \
            and not (analysis.has("product") and not question):
        # Supplier questions browse supplier rows, also while a plan is open (they never set the plan's values).
        return _replace(u, intent="source", source=True, reason="supplier question"), None
    if u.intent in ("missing", "status", "fields") and analysis.has("product") and CREATE_CUE.search(text) \
            and not (state.pending_create or state.planned):
        # "new rod seal plan from ROD-0743, nothing else yet - what's missing?": the plan is the work; its reply says
        # what is still needed (offline path; the live path runs both steps).
        from .intent import _named
        named = [{"material_id": n} for n in _named(u.extraction, state)]
        found, _missing = _resolve(ctx, named[:1]) if named else ([], [])
        u = _replace(u, intent="create", targets=u.targets or found[:1],
                     reason="plan with a missing-information question")
    turn = None
    if COMPARE_WORDS.search(text) and (len(_resolve(ctx, u.targets)[0]) < 2 or DESCRIBED_ONE.search(text)):
        turn = Turn(ctx, conversation, message, state, u)
        asked = turn.ambiguous_side()
        if asked is not None:
            return u, asked
        pair = turn.described_pair()
        if pair:
            return _replace(u, intent="compare", targets=pair, reason="described comparison"), None
        if state.results and DESCRIBED_ONE.search(text) and len(_resolve(ctx, u.targets)[0]) < 2:
            # Session 25 (long conversation): "compare the 8.8 and 10.9 ones" where one side is shown and the other
            # is not: say which side was found and ask for the other, never compare with a guessed product.
            from .interpretation import comparison_sides
            pool = list({r["material_id"]: r for r in [*turn.earlier_rows(), *state.results[:6]][::-1]
                         if r.get("material_id")}.values())
            # A product from an earlier list that contradicts the list on screen (same family) is never used.
            sides = [(w, [r for r in f if not turn._contradicts_shown_list(r)]) for w, f in comparison_sides(text, pool)]
            if len(sides) == 2 and all(len(f) == 1 for _w, f in sides) and \
                    sides[0][1][0]["material_id"] != sides[1][1][0]["material_id"]:
                # Each side fits exactly one product, shown now or earlier in the conversation.
                pair, missing = _resolve(ctx, [sides[0][1][0], sides[1][1][0]])
                if len(pair) == 2 and not missing:
                    return _replace(u, intent="compare", targets=pair, reason="described comparison"), None
            if len(sides) == 2 and sorted(len(f) for _w, f in sides)[0] == 1 and max(len(f) for _w, f in sides) > 1:
                # One side fits one product, the other several (shown now or earlier in the conversation): ask which.
                from .followup import record
                words, several = next((w, f) for w, f in sides if len(f) > 1)
                unique = next(f[0] for _w, f in sides if len(f) == 1)
                codes = [r["material_id"] for r in several[:5]]
                clarification = record("reference", message, several[:5], "compare", text)
                clarification["other"] = unique["material_id"]
                return u, Result("clarify", f"{_join_codes(codes)} {'both' if len(codes) == 2 else 'all'} fit “{words}”. "
                                            f"Which one should I compare with {unique['material_id']}?",
                                 {"results": several[:5], "local_only": True, "clarification": clarification,
                                  "suggestions": [f"Compare {c} with {unique['material_id']}" for c in codes[:3]]})
            shown_sides = comparison_sides(text, state.results[:6])
            if len(shown_sides) == 2 and sorted(len(f) for _w, f in shown_sides)[0] == 0 and any(
                    f for _w, f in shown_sides):
                sides = shown_sides       # the list on screen decides what "none of the products shown" means
            if len(sides) == 2 and sorted(len(f) for _w, f in sides)[0] == 0 and any(f for _w, f in sides):
                fits = next(f for _w, f in sides if f)
                words = next(w for w, f in sides if not f)
                codes = [r["material_id"] for r in fits[:5]]
                lead = (f"{codes[0]} fits" if len(codes) == 1 else f"{_join_codes(codes)} fit")
                return u, Result("clarify", f"{lead} “{next(w for w, f in sides if f)}”, but none of the products shown "
                                            f"fits “{words}”. Give that product's code, or ask me to list them, and "
                                            "I'll compare the two.",
                                 {**({"focus": _ref(fits[0])} if len(fits) == 1 else {}), "local_only": True,
                                  "suggestions": [f"List the ones that fit “{words}”"]})
        return u, None
    from .requests import NEW_ONE, STRONG
    wants = analysis.has("product") or bool(re.search(r"\b(?:copy|clone|duplicate|replicate|reproduce)\s+(?:the|that|our)\b", text, re.I)) or bool(NEW_ONE.search(text)) or (bool(STRONG.search(text)) and bool(u.extraction["claims"].get("material_id")))
    if wants and not state.pending_create and not _resolve(ctx, u.targets)[0] and not question \
            and not re.search(r"\bsuppliers?\b", text, re.I):
        # Session 26 (D-154): a reference described in words is resolved by the same catalogue query as a search, so
        # "the widest of the 26 OD ones" and "the 27 OD one at 4.5 wide" select exactly what a search would show.
        from .requests import described_reference
        found = described_reference(ctx, text, state)
        if found is not None:
            _phrase, rows, tie = found
            if len(rows) == 1:
                return _replace(u, intent="create", targets=[rows[0]], reason="described reference"), None
            asked = choose_reference(ctx, conversation, message, state, _replace(u, targets=rows[:5]))
            if tie:
                more = f" The first {min(5, len(rows))} of {len(rows)} are below." if len(rows) > 5 else ""
                asked.text = f"{_join_codes([r['material_id'] for r in rows[:5]])} share the {tie}. Which one should be the reference?{more}"
            if not state.planned:
                # The new product is being planned while DataDesk asks which reference; a size given meanwhile belongs to it.
                family = rows[0]["family"]
                asked.data["planned"] = {"family": family, "reference": None, "start": message.pk, "material_id": "",
                                         **({"configured": True} if family not in FAMILY_NAMES else {})}
            return u, asked
    single = re.search(r"\b(?:the|that)\s+(?:[\w.-]+\s+){1,5}(?:one|version|option|variant)\b(?!s)", text, re.I)
    if (analysis.has("product") and not state.pending_create and not _resolve(ctx, u.targets)[0]
            and not re.search(r"\bsuppliers?\b", text, re.I) and BASE_PHRASE.search(text)
            and (single or re.search(r"\b(?:on|from|off)\s+the\s+\S*\d", text, re.I))):
        # A singular described product ("the 50 OD one", "the foot mount one"), never a group ("the zinc ones we
        # normally sell") or a supplier row (handled by the supplier path).
        turn = turn or Turn(ctx, conversation, message, state, u)
        try:
            picked = turn.select_text(description_part(text))
        except ValueError:
            rows = getattr(turn, "clarify_rows", None)
            if rows and len(rows) > 1:
                return u, choose_reference(ctx, conversation, message, state, _replace(u, targets=rows))
            if state.results:
                from .followup import record
                phrase = DESCRIBED_PHRASE.search(description_part(text))
                said = phrase[0] if phrase else description_part(text).strip()
                data = {"results": state.results, "local_only": True,
                        "clarification": record("missing_reference", message, (), "create",
                                                "description fits no shown product")}
                family = _named_family(ctx, text, u)
                if family and not state.planned:
                    # Session 25 (long conversation): the new product is still being planned while DataDesk asks for
                    # its reference, so later changes ("make it 55 long") belong to the plan, not to a new search.
                    data["planned"] = {"family": family, "reference": None, "start": message.pk, "material_id": "",
                                       **({"configured": True} if family not in FAMILY_NAMES else {})}
                return u, Result("clarify", f"None of the products shown fits “{said}”. Which "
                                            "product should be the reference? Name its code, or ask me to search again.",
                                 data)
            return u, None
        if picked:
            found, _missing = _resolve(ctx, [picked])
            target = {**picked, **found[0]} if found else picked
            return _replace(u, intent="create", targets=[target], reason="described reference"), None
    return u, None


def _named_family(ctx, text, u):
    """The product family a message names (built-in or owner-configured), or ""."""
    claimed = (u.extraction["claims"].get("family") or {}).get("value")
    if claimed:
        return claimed
    from .schema import configured, detect_family
    family, _span = detect_family(text, configured(ctx.workspace))
    return family or ""


def _ref(row):
    return {k: row[k] for k in ("id", "material_id", "number", "family") if k in row}


def _resolve(ctx, targets):
    """Concrete products for targets given by id or typed identifier. Returns (found, missing)."""
    found, missing = [], []
    for target in targets:
        item = None
        if target.get("id"):
            item = Item.objects.filter(pk=target["id"], workspace_id=ctx.workspace).first()
        if item is None and target.get("material_id"):
            item, _release = finder.by_identifier(ctx.user, ctx.workspace, target["material_id"])
        if item is None:
            missing.append(target.get("material_id", "that product"))
        elif all(f["id"] != str(item.pk) for f in found):
            found.append({"id": str(item.pk), "material_id": item.material_id, "family": item.family})
    return found, missing


CHOICE_QUESTION = re.compile(r"\b(?:should\s+i\s+(?:just\s+)?(?:use|pick|go\s+with)|use\s+either|"
                             r"which\s+(?:one|of\s+(?:them|these|those|the\s+two))?\s*(?:should|would|do|could)\s+"
                             r"(?:i|we|you)\s+(?:use|pick|choose|go\s+with|recommend|fit)|which\s+is\s+better|"
                             r"which\s+(?:one\s+)?(?:is\s+)?(?:best|right|better)\s+for|better\s+for|ok\s+for|suit\w*|"
                             r"recommend\w*)\b", re.I)


def compare(ctx, conversation, message, state, u):
    found, missing = _resolve(ctx, u.targets)
    if missing:
        return Result("compare", f"I couldn't find {', '.join(missing)} in this workspace. Check the product code.",
                      {"suggestions": ["Start again"]})
    if len(found) < 2:
        return Result("compare", "Which products should I compare? Name two product codes, or search first and "
                                 "say “compare the first two”.", {})
    comparison = catalogue_compare(ctx.user, ctx.workspace, [UUID(f["id"]) for f in found[:4]])
    names = [p["material_id"] for p in comparison["products"]]
    same, differ = [], []
    rows = []
    for row in comparison["rows"]:
        label = _label(row["field"])
        unit = " mm" if row["field"].endswith("_mm") else ""
        values = [(c["value"] + unit if c["value"] not in ("", None) else "—") for c in row["cells"]]
        if all(v == "—" for v in values):
            continue
        rows.append({"field": row["field"], "label": label[0].upper() + label[1:], "values": values,
                     "verdict": row["verdict"]})
        # Session 28: "drawing_rev" was missing here, so "drawing revision (A vs B)" reached the provider in the summary. The cards still
        # show every value the employee may see; the sentence names only values that may leave DataDesk.
        if row["field"] in ("notes", "cost", "drawing", "drawing_rev", "supplier", "supplier_code", "alt_names") or (
                any(f["family"] not in FAMILY_NAMES for f in found) and row["field"] in set().union(
                    *[_restricted_keys(f["family"]) for f in found if f["family"] not in FAMILY_NAMES])):
            continue
        if row["verdict"] == "match":
            same.append(f"{label} ({values[0]})")
        elif row["verdict"] == "differs":
            differ.append(f"{label} ({' vs '.join(values)})")
    text = f"Comparing {' and '.join(names)}."
    if differ:
        text += " They differ in " + "; ".join(differ) + "."
    if same:
        text += " Same " + ", ".join(same) + "."
    if not differ:
        text += (" The recorded technical values are the same, so one may be a duplicate. DataDesk never merges or retires "
                 "records itself: check with whoever approves records whether one should be retired, and check before "
                 "creating another.")
    if CHOICE_QUESTION.search(message.text):
        # S18-F12: "which one should I use in a dusty spot?" asks for a choice DataDesk can't make. Give general
        # background on the values that differ (labelled as such) and say who decides.
        from .glossary import terms as glossary_terms
        differing = " ".join(v for r in rows if r["verdict"] == "differs" for v in r["values"])
        background = " ".join(dict.fromkeys(d for _t, d in glossary_terms(differing)))
        text += (" I can't tell you which one suits that job: that depends on the application and the "
                 "manufacturer's data, so check with your engineer or the supplier."
                 + (f" General background (not company data): {background}" if background else ""))
    return Result("compare", text, {"compared": found[:4], "comparison": {"products": names, "rows": rows},
                                    "results": state.results,
                                    "suggestions": [f"Create a new product based on {names[0]}",
                                                    f"Create a new product based on {names[1]}"]})


def _same_characters(ctx, code):
    """Codes with exactly the typed letters and digits, only separated differently ("RS104080"). Offered, never assumed."""
    plain = re.sub(r"[^A-Za-z0-9]", "", code)
    if not 5 <= len(plain) <= 40:
        return []
    found = list(Item.objects.filter(workspace_id=ctx.workspace, material_id__iregex="^" + "[-_/. ]*".join(plain) + "$").order_by(
        "material_id").values_list("material_id", flat=True)[:3])
    if not found:
        # Session 27: "BLT-M12X70-ZP" for BLT-M12X070-ZP: the same letters and numbers with other leading zeros.
        parts = [r"0*" + (p.lstrip("0") or "0") if p.isdigit() else re.escape(p) for p in re.findall(r"\d+|[A-Za-z]", plain)]
        found = list(Item.objects.filter(workspace_id=ctx.workspace, material_id__iregex="^" + "[-_/. ]*".join(parts) + "$").order_by(
            "material_id").values_list("material_id", flat=True)[:3])
    return found


def lookup(ctx, conversation, message, state, u):
    found, missing = _resolve(ctx, u.targets)
    if not found and missing:
        configured = _configured_search(ctx, message)
        if configured is not None:
            return configured
        from ..catalogue import facets, released_revisions
        vocab = facets(released_revisions(ctx.workspace))
        if any(m.lower() == v.lower() for m in missing for name in vocab for v in vocab[name]):
            return search(ctx, conversation, message, state, u)    # "PU93 rod seals": a grade, not a code
    if not found and missing:
        # S18-F08: a supplier part number ("RX-2432") is not a product code; answer from the supplier documents.
        from .. import sources
        code = missing[0]
        if (sources.find_rows(ctx.workspace, supplier=code) or sources.replaced_rows(ctx.workspace, code)
                or sources.configured_code_rows(ctx.workspace, code)):
            claims = {**u.extraction["claims"], "supplier": {"id": "supplier", "value": code, "span": [0, 0]}}
            return source(ctx, conversation, message, state, replace(u, extraction={**u.extraction, "claims": claims}))
    if not found:
        name = missing[0] if missing else "that product"
        close = _same_characters(ctx, name)
        if close:
            return Result("lookup", f"There is no product with the code {name}. Codes are exact; did you mean {_join_plain(close)}?",
                          {"suggestions": close, "not_found": True})
        return Result("lookup", f"I couldn't find a product with the code {name} in this workspace. Codes are exact, "
                                "including leading zeros.", {"suggestions": ["Start again"], "not_found": True})
    target = found[0]
    view = services.detail(ctx.user, ctx.workspace, target["id"])
    revision = view["released_number"] or view["number"]
    snapshot = view["facts"]
    if view["released_number"] and revision != view["number"]:
        item = Item.objects.get(pk=target["id"], workspace_id=ctx.workspace)
        snapshot = item.revisions.get(number=revision).facts
    facts = {k: v for k, v in snapshot.items() if k in (*EXTERNAL_FIELDS, *LOCAL_FIELDS) and v}
    status = {"approved": "approved", "draft": "a draft", "review": "waiting for review",
              "returned": "returned for correction", "historical": "an unverified historical import"}[view["status"]]
    dims = ", ".join(f"{LABELS[k]} {facts[k]}{' mm' if k.endswith('_mm') else ''}"
                     for k in ("nominal_mm", "outer_mm", "width_mm", "pack") if k in facts)
    from .. import families
    family_name = FAMILY_NAMES.get(view["family"]) or (families.spec(view["family"]) or {}).get("label", "product").lower()
    text = f"{view['material_id']} is a {family_name}, currently {status} ({view['revision_label'].lower()})."
    lifecycle_now = Item.objects.filter(pk=target["id"], workspace_id=ctx.workspace).values_list("lifecycle", flat=True).first()
    if lifecycle_now and lifecycle_now != "active":
        # Continuation (long conversation): a withdrawn product is not described as "currently approved".
        text = f"{view['material_id']} is a {family_name} ({view['revision_label'].lower()}, approved, now withdrawn)."
        if u.reason == "lifecycle question":
            from ..models import Retirement
            replaced = Retirement.objects.filter(item_id=target["id"], status="approved").order_by("-pk").values_list(
                "replacement__material_id", flat=True).first()
            text = (f"{view['material_id']} was replaced by {replaced}. " if replaced else
                    f"No replacement is recorded for {view['material_id']}; search for an approved alternative. ") + text
    if revision != view["number"]:
        text += f" The catalogue facts shown here are from approved revision {services.revision_no(view['id'], revision)}."
    if facts.get("classification") or facts.get("grade"):
        text += f" {facts.get('classification', '')}{', grade ' + facts['grade'] if facts.get('grade') else ''}."
    if view["family"] not in FAMILY_NAMES:
        # Session 25 (long conversation): an owner-configured product is described by its family's public fields
        # ("which one is open?" -> "... closure Open"), not only by the seal fields it may happen to share.
        from .configured import _join, _value_text
        from .schema import for_family
        spec = for_family(view["family"])
        public = [f.key for f in (spec.fields if spec else []) if f.access == "public"
                  and f.key not in ("alt_names", "classification", "grade") and snapshot.get(f.key) not in (None, "")]
        dims = _join(_value_text(spec, k, snapshot[k]) for k in public) if public else dims
    if dims:
        text += f" {dims[0].upper() + dims[1:]}."
    if not view["released_number"]:
        text += " It has no approved revision yet, so it can't be used as a reference."
    item_obj = Item.objects.get(pk=target["id"], workspace_id=ctx.workspace)
    retired = item_obj.lifecycle != "active"
    if retired:
        # Session 23 (D-122): withdrawn products are shown as history, never offered for reuse.
        from ..lifecycle import retired_notice
        text += " " + retired_notice(item_obj) + " It can't be used as a reference or exported again."
    elif u.reason == "lifecycle question" and view["released_number"]:
        # Session 25 (long conversation): "is BRG-25-O still in use?" gets a direct answer.
        text += " It is still in use: it has not been withdrawn, so it can be used as a reference and exported."
    issues = list(item_obj.data_issues.filter(status__in=("open", "under_review", "resolution_proposed"))[:3])
    if issues:
        blocking = sum(1 for i in issues if i.severity == "blocking")
        text += (f" It has {len(issues)} open data issue{'s' if len(issues) != 1 else ''}"
                 + (f" ({blocking} blocking approval)" if blocking else "") + ": "
                 + "; ".join(i.description.rstrip(".") for i in issues) + ".")
    elif ISSUE_QUESTION.search(message.text):
        # Session 25 (long conversation): asked about issues and there are none - say so explicitly.
        text += " No open data issues are recorded for it."
    row = {"id": target["id"], "material_id": view["material_id"], "family": view["family"],
           "number": revision, "classification": facts.get("classification", ""),
           "grade": facts.get("grade", ""), "dimensions": {k: facts[k] for k in ("nominal_mm", "outer_mm", "width_mm",
                                                                                   "pack") if k in facts},
           "reasons": [], "cautions": ([] if view["released_number"] else ["Not approved yet"])
           + (["Withdrawn"] if retired else []), "distance": 0}
    suggestions = [f"Create a new product based on {view['material_id']}"] if view["released_number"] and not retired else []
    data = {"results": [row], "focus": _ref(row), "suggestions": suggestions}
    if issues or retired:
        # Session 23: issue descriptions and withdrawal notes are internal free text written by employees; they are
        # shown in DataDesk's own words and never sent to the AI (default deny).
        data["local_only"] = True
    return Result("lookup", text, data)


def _configured_browse(ctx, conversation, message, state, family):
    """Session 21: supplier rows of an owner-configured family matched on the measurement the employee names
    ("a bearing with that bore", "a housing with a 62 mm seat"), from their number or the plan's own value.
    Read-only: rows are listed with their document and row, never filled into the plan."""
    from .. import sources
    from .schema import for_family, understand as spec_understand
    spec = for_family(family)
    if spec is None:
        return None
    numeric = [f for f in spec.fields if f.type in ("decimal", "integer")]
    text = message.text.casefold()
    named = [f for f in numeric if any(re.search(rf"\b{re.escape(a.split()[-1].casefold())}s?\b", text)
                                       for a in (*f.aliases, f.name))]
    numbers = re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", message.text)
    planned = {}
    if state.planned or state.reference:
        planned = _plan_preview(ctx, conversation, message, state, family)[0] if state.planned else {}
    rows = sources.configured_rows(ctx.workspace, family, {})
    stated = {k: c["value"] for k, c in spec_understand(message.text, spec).claims.items() if not c.get("conflict")
              and spec.field(k) and spec.field(k).type in ("choice", "decimal", "integer") and k != "supplier_code"}
    if stated:
        # "for M10 bolts", "in zinc": every value the employee states narrows the rows (Session 21).
        rows = [r for r in rows if all(sources.same_value(k, r["values"].get(k, ""), v) for k, v in stated.items())]
    field = (named or ([] if stated else [f for f in numeric if f.required] or numeric) or [None])[0]
    wanted = (numbers[0] if numbers and not stated else None) or (planned.get(field.key) if field and named else None)
    comparative = COMPARATIVE.search(text)
    if field and wanted and comparative:
        # Session 22: "anything with a bigger seat" compares with the stated or planned value, never equality.
        from decimal import Decimal, InvalidOperation
        larger = comparative.group("more") is not None

        def beyond(value):
            try:
                return Decimal(str(value)) > Decimal(wanted) if larger else Decimal(str(value)) < Decimal(wanted)
            except (InvalidOperation, TypeError):
                return False
        rows = [r for r in rows if beyond(r["values"].get(field.key, ""))]
        stated_word = "over" if larger else "under"
        wanted_text = f"{stated_word} {wanted}"
    elif field and wanted:
        rows = [r for r in rows if sources.same_value(field.key, r["values"].get(field.key, ""), wanted)]
    label = spec.label.lower()
    parts = [f"{spec.field(k).name} {v}{' mm' if k.endswith('_mm') else ''}" for k, v in stated.items() if spec.field(k)]
    if field and wanted and field.key not in stated:
        shown_value = wanted_text if comparative else wanted
        parts.append(f"{field.name} {shown_value}{' mm' if field.unit == 'mm' else ''}")
    what = ", ".join(parts) or label
    if not rows:
        return Result("source", f"No current supplier document lists a {label} with {what}. Supplier rows are only "
                                "what has been uploaded and confirmed on the Supplier documents page.",
                      {"sources": [], "local_only": True})
    allowed = set(services._fields(ctx.role, family)) - _restricted_keys(family)
    visible = [{**r, "values": {k: v for k, v in r["values"].items() if k in allowed | {"item_no"}}} for r in rows[:5]]
    first = visible[0]
    shown = ", ".join(f"{(spec.field(k).name if spec.field(k) else k)} {v}{' mm' if k.endswith('_mm') else ''}"
                      for k, v in first["values"].items() if k not in ("item_no", "supplier_code") and v)
    asked = re.match(r"\W*(?:(?:and|so|ok(?:ay)?)[\s,]+)*(?:does|do|has|have|is\s+there|are\s+there|any)\b", message.text, re.I) and not re.search(
        r"\b(?:fit|same|differ\w*|compar\w+|like|better|ours?|than)\b", message.text, re.I)       # "Yes" only where it answers the question
    text = (f"{'Yes: ' if asked else ''}{len(rows)} supplier row{'s' if len(rows) != 1 else ''} with {what}. The first is in {first['name']}, "
            f"row {first['row']} (supplier item {first['values'].get('item_no', '-')}): {shown}. Values from supplier "
            "documents are suggestions; you verify them. Say “use that supplier row” to suggest its values.")
    return Result("source", text, {"sources": visible, "local_only": True,
                                   "private": [r["values"].get("item_no", "") for r in rows[:5]]})


COMPARATIVE = re.compile(r"\b(?:(?P<more>bigger|larger|greater|wider|longer|more\s+than|over|above)|"
                         r"(?P<less>smaller|narrower|shorter|less\s+than|under|below))\b", re.I)


def _configured_browse_any(ctx, conversation, message, state):
    """Session 22: "what does the supplier spec list for M10?" names values but no family. Every configured family
    whose stated values match is browsed; rows of all of them are shown with their family."""
    from .. import sources
    from .schema import configured, understand as spec_understand
    found, label_parts = [], []
    for spec in configured(ctx.workspace):
        stated = {k: c["value"] for k, c in spec_understand(message.text, spec).claims.items()
                  if not c.get("conflict") and spec.field(k) and spec.field(k).type in ("choice", "decimal", "integer")
                  and k != "supplier_code"}
        if not stated:
            continue
        label_parts = label_parts or [f"{spec.field(k).name} {v}" for k, v in stated.items()]
        allowed = set(services._fields(ctx.role, spec.key)) - _restricted_keys(spec.key)
        for row in sources.configured_rows(ctx.workspace, spec.key, {}):
            if all(sources.same_value(k, row["values"].get(k, ""), v) for k, v in stated.items()):
                found.append({**row, "values": {k: v for k, v in row["values"].items() if k in allowed | {"item_no"}}})
    if not label_parts:
        return None
    what = ", ".join(label_parts)
    if not found:
        return Result("source", f"No current supplier document lists anything with {what}. Supplier rows are only "
                                "what has been uploaded and confirmed on the Supplier documents page.",
                      {"sources": [], "local_only": True})
    lines = []
    for row in found[:5]:
        spec_label = _family_name(row.get("family", ""))
        values = ", ".join(f"{k.replace('_mm', '').replace('_', ' ')} {v}{' mm' if k.endswith('_mm') else ''}"
                           for k, v in row["values"].items() if k not in ("item_no",) and v)
        lines.append(f"{spec_label} in {row['name']}, row {row['row']} (supplier item {row['values'].get('item_no', '-')}): "
                     f"{values}")
    text = (f"{len(found)} supplier row{'s' if len(found) != 1 else ''} with {what}: " + "; ".join(lines)
            + ". Values from supplier documents are suggestions; you verify them.")
    return Result("source", text, {"sources": found[:5], "local_only": True,
                                   "private": [r["values"].get("item_no", "") for r in found[:5]]})


COMPARE_THAN = re.compile(r"\b(more|fewer|less|bigger|larger|smaller|longer|shorter|wider|narrower|higher|lower)\s+"
                          r"(?:a\s+|an\s+)?([a-z][a-z ]{1,24}?)\s+than\s+(?:the\s+)?([A-Za-z0-9][\w./-]*\d[\w./-]*)", re.I)


def supplier_compare(ctx, item, f, bound, more):
    """Session 24 (D-131): current supplier rows with more or less of a field than a product's recorded value
    (exact Decimal comparison, read locally). Shared by the model's compare argument and DataDesk's own reading."""
    from decimal import Decimal, InvalidOperation
    from .. import sources
    rows = sources.configured_rows(ctx.workspace, item.family) if item.family not in FAMILY_NAMES else \
        sources.find_rows(ctx.workspace, family=item.family, limit=None)
    kept = []
    for row in rows:
        try:
            value = Decimal(str(row["values"].get(f.key, "")))
        except (InvalidOperation, ValueError):
            continue
        if (value > bound) if more else (value < bound):
            kept.append(row)
    kept.sort(key=lambda r: abs(Decimal(str(r["values"][f.key])) - bound))
    word = "more" if more else "less"
    if not kept:
        return Result("source", f"No current supplier document lists a {_family_name(item.family)} with {f.name} "
                                f"{word} than {item.material_id}'s {bound}.", {"sources": [], "local_only": True})
    first = kept[0]
    label = first["values"].get("item_no") or first["values"].get("supplier_code") or first["values"].get("supplier", "")
    text = (f"{len(kept)} supplier row{'s' if len(kept) != 1 else ''} with {f.name} {word} than {item.material_id}'s "
            f"{bound}. Closest: {label} in {first['name']}, row {first['row']} ({f.name} {first['values'][f.key]}). "
            "Supplier values are suggestions you verify.")
    return Result("source", text, {"sources": kept[:5], "local_only": True})


def _source_comparison(ctx, message):
    """'a pulley with more teeth than PLY-30-5-20': the named product's recorded value is the bound."""
    from decimal import Decimal, InvalidOperation
    from .interpretation import fields_for, resolve_field
    match = COMPARE_THAN.search(message.text)
    if not match:
        return None
    found, missing = _resolve(ctx, [{"material_id": match[3]}])
    if missing or not found:
        return None
    item = Item.objects.get(pk=found[0]["id"])
    release = services.latest_release(item)
    word = match[2].strip().split()[-1]
    f = resolve_field(fields_for(ctx.workspace, item.family), word) or resolve_field(
        fields_for(ctx.workspace, item.family), match[2].strip())
    if release is None or f is None or f.type not in ("decimal", "integer"):
        return None
    try:
        bound = Decimal(str(release.facts.get(f.key, "")))
    except (InvalidOperation, ValueError):
        return None
    return supplier_compare(ctx, item, f, bound, match[1].lower() in ("more", "bigger", "larger", "longer", "wider",
                                                                       "higher"))


def source(ctx, conversation, message, state, u):
    """Find rows in confirmed supplier documents (local; never sent to AI)."""
    from .. import sources
    from . import configured as configured_families, schema as schemas
    compared = _source_comparison(ctx, message)
    if compared is not None:
        return compared
    claims = u.extraction["claims"]
    active = configured_families._active(state)
    if not (claims.get("supplier") or claims.get("supplier_code")):
        family = active if active and active not in FAMILY_NAMES else None
        if not family and not active:
            family = schemas.detect_family(message.text, schemas.configured(ctx.workspace))[0] or None
        if family and family not in FAMILY_NAMES:
            browsed = _configured_browse(ctx, conversation, message, state, family)
            if browsed is not None:
                return browsed
        if not family and not active and not claims.get("nominal_mm") and not (u.extraction["search"] or {}).get("near"):
            browsed = _configured_browse_any(ctx, conversation, message, state)
            if browsed is not None:
                return browsed
    # Session 28: "what CNAF-1 gaskets has the supplier got?": a grade or type this business records is a value, not a supplier part.
    from . import query as q
    values = {v for w in q.lexicon(ctx.workspace).values() for v in w.values}
    supplier = claims.get("supplier", {}).get("value", "") or next(
        (c["value"] for k, c in claims.items() if field_of(k) in ("mention", "reference") and q.squash(c["value"]) not in values), "")
    near = (u.extraction["search"] or {}).get("near", "") or claims.get("nominal_mm", {}).get("value", "")
    if not supplier and not near and re.search(r"\b(?:that|this|the\s+same|its|it'?s)\s+size\b|\bfor\s+(?:it|that|this)\b",
                                               message.text, re.I):
        # Session 17: "that size" means the product being planned (or the one just discussed).
        near = _size_in_play(ctx, conversation, message, state)
    if not supplier and not near:
        # Session 25 (offline fallback, gasket workflow): "does the supplier list one at 20?" names the size without a
        # unit; it is only a search hint for supplier rows (never a product value).
        bare = re.search(r"\b(?:at|around|about|for|of|size)\s+(\d+(?:\.\d+)?)\b(?!\s*(?:per|pack|pcs|pieces|%))",
                         message.text, re.I)
        if bare and re.search(r"\bsuppliers?\b", message.text, re.I):
            near = bare[1]
    in_play_note = ""
    if not supplier and not near and (state.planned or state.pending_create or state.draft):
        # Session 19 (R5): "check our supplier documents" while a product is in progress uses its size.
        near = _size_in_play(ctx, conversation, message, state)
        if near:
            in_play_note = (f"The product in progress is around {near} mm (from its reference), so I checked the "
                            "current supplier documents near that size. ")
    if not supplier and not near:
        # S18-F08: this question used to be returned even after "that size" had been worked out.
        return Result("source", "Which supplier part or size should I look for? For example “find supplier part "
                                "AX-2210 in the supplier list” or “supplier list rows around 20 mm”.", {"sources": []})
    rows = sources.find_rows(ctx.workspace, supplier=supplier, near=near)
    # Session 19.2: rows of another product family are not evidence for this one (a rod-seal request listed
    # a gasket row first). Rows that don't say their family stay, after those that match.
    active = ((state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "")
              or (state.planned or {}).get("family") or (state.criteria or {}).get("family")
              or (state.configured_search or {}).get("family") or "")
    # Session 25: a family named in this question ("a 20 mm rod seal") decides which rows come first.
    active = claims.get("family", {}).get("value") or active
    if active and not supplier:
        rows = sorted([r for r in rows if r.get("family") in (active, "")], key=lambda r: r.get("family") != active) \
            or rows
    older = sources.replaced_rows(ctx.workspace, supplier) if supplier else []
    configured_rows = sources.configured_code_rows(ctx.workspace, supplier) if supplier and not rows else []
    if configured_rows:
        first = configured_rows[0]
        labels = families.labels(first["family"])
        allowed = set(services._fields(ctx.role, first["family"])) - _restricted_keys(first["family"])
        shown = ", ".join(f"{re.sub(r'\s*\(.*?\)', '', labels.get(k, k)).lower()} {v}{' mm' if k.endswith('_mm') else ''}"
                          for k, v in first["values"].items() if k in allowed - {"supplier_code", "item_no"} and v)
        visible = [{**r, "values": {k: v for k, v in r["values"].items()
                                    if k in (set(services._fields(ctx.role, r["family"]))
                                             - _restricted_keys(r["family"])) | {"item_no"}}}
                   for r in configured_rows]
        text = (f"{supplier} is in {first['name']}, row {first['row']} (a {_family_name(first['family'])}, supplier "
                f"item {first['values'].get('item_no', '-')}): {shown}. Values from supplier documents are suggestions; "
                "you verify them.")
        return Result("source", text, {"sources": visible, "local_only": True,
                                       "private": [supplier, first["values"].get("item_no", "")]})
    if not rows:
        what = f"supplier part {supplier}" if supplier else f"rows around {near} mm"
        text = f"{in_play_note}I couldn't find {what} in the current supplier documents."
        if older:
            text += (f" It was listed in {older[0]['name']}, which was replaced by {older[0]['replaced_by']} on "
                     f"{older[0]['replaced_on']:%d %b %Y}, so it may have been withdrawn. Check with the supplier "
                     f"before using the old values.")
        return Result("source", text, {"sources": [], "private": [supplier]})
    first = rows[0]
    dims = ", ".join(_value_text(k, v) for k, v in first["values"].items() if k != "supplier")
    text = (f"{in_play_note}I found {len(rows)} supplier row{'s' if len(rows) != 1 else ''}. The first is "
            f"{first['values'].get('supplier', 'a row')} in {first['name']}, row {first['row']}"
            f"{': ' + dims if dims else ''}. Values from supplier documents are suggestions; you verify them.")
    if not first.get("family") and set(FAMILY_NAMES) <= {k for k, _l in families.workspace_families(ctx.workspace)}:
        text += " That row doesn't say whether it's a rod seal or a gasket, so check it describes the product you mean."
    if older:
        before = older[0]["values"]
        changed = [f"{_label(k)} was {before[k]}" for k in first["values"]
                   if k != "supplier" and before.get(k) and not sources.same_value(k, before[k], first["values"][k])]
        if changed:
            text += (f" This is the current document; the older {older[0]['name']} differed ({'; '.join(changed)}). "
                     f"New work uses the current values.")
    return Result("source", text, {"sources": rows, "private": [r["values"].get("supplier", "") for r in rows],
                                   "suggestions": ["Create a new product from the first supplier row"]})


# --------------------------------------------------------------------------------------------
# Draft-related read-only intents


def _size_in_play(ctx, conversation, message, state):
    """The nominal size of the product being planned or prepared, else of the product in focus."""
    if state.pending_create:
        values = {p.field: p.value for p in state.pending_create.conversation.proposals.filter(
            kind="field", status="pending", draft_proposal=state.pending_create)}
        if values.get("nominal_mm"):
            return values["nominal_mm"]
        if state.pending_create.reference_id:
            return state.pending_create.reference.facts.get("nominal_mm", "")
    if state.draft:
        draft = services.detail(ctx.user, ctx.workspace, state.draft["id"])
        value = _pending_fields(conversation, state).get("nominal_mm") or draft["facts"].get("nominal_mm")
        return value if value not in services.EMPTY else ""
    if state.planned:
        facts, _workings, problem = _plan_preview(ctx, conversation, message, state, state.planned.get("family"))
        if problem:
            return ""
        if facts.get("nominal_mm", "") not in services.EMPTY:
            return facts["nominal_mm"]
    target = state.reference or state.focus
    if target:
        release, _problem = _approved_reference(ctx, target, "")
        value = release.facts.get("nominal_mm") if release else None
        if value is not None and value not in services.EMPTY:   # configured families have no nominal size
            return value
    return ""


def _pending_fields(conversation, state):
    query = conversation.proposals.filter(kind="field", status="pending")
    if state.draft:
        query = query.filter(base_number=state.draft["number"], draft_proposal__isnull=True)
    elif state.pending_create:
        query = query.filter(draft_proposal=state.pending_create)
    else:
        return {}
    return {p.field: p.value for p in query}


def outstanding(ctx, conversation, state):
    """(stage, needed, waiting, family) for the product in progress, or None."""
    if state.draft:
        view = services.detail(ctx.user, ctx.workspace, state.draft["id"])
        waiting = _pending_fields(conversation, state)
        needed = [a["field"] for a in view["assessment"] if a["kind"] in ("missing", "unknown", "not_applicable")
                  and a["field"] not in waiting]
        problems = [a["message"] for a in view["assessment"] if a["kind"] in ("conflict", "incompatible", "length")]
        stage = "draft"
        if not needed and not waiting and not problems:
            stage = "verify" if not view["verified"] else ("review" if view["status"] in ("draft", "returned")
                                                           else view["status"])
        from .. import learning
        conventions = [a["message"] for a in learning.advice(ctx.workspace, state.draft["family"],
                                                             view["material_id"], view["facts"])]
        return {"stage": stage, "needed": needed, "waiting": waiting, "problems": problems,
                "family": state.draft["family"], "status": view["status"], "verified": view["verified"],
                "notice": (view.get("reference") or {}).get("notice", ""), "conventions": conventions}
    if state.pending_create:
        create = state.pending_create
        waiting = _pending_fields(conversation, state)
        copied = tuple(copied_values(ctx, create.reference)) if create.reference_id else ()
        needed = [f for f in required_fields(create.family) if f not in waiting and f not in copied]
        return {"stage": "apply", "needed": needed, "waiting": waiting, "problems": [], "family": create.family,
                "copied": [f for f in copied if f not in waiting], "code": create.value}
    if state.planned:
        missing = [] if state.planned.get("family") else ["family"]
        if not state.planned.get("material_id"):
            missing.append("material_id")
        family = state.planned.get("family", "")
        if family:
            last = conversation.messages.filter(author="employee").order_by("-pk").first()
            facts, workings, problem = _plan_preview(ctx, conversation, last, state, family) if last else ({}, {}, "")
            missing += [f for f in required_fields(family) if f not in facts]
        else:
            facts, workings, problem = {}, {}, ""
        return {"stage": "plan", "needed": missing, "waiting": {}, "problems": [problem] if problem else [],
                "family": family, "facts": facts, "workings": workings,
                "unverified": True}
    return None


def _label(key):
    if key in LABELS:
        return LABELS[key]
    from .. import families
    from ..models import Workspace
    for ws in Workspace.objects.exclude(policy={}).only("policy"):
        for spec in ws.policy.get("families", []):
            for f in spec["fields"]:
                if f["key"] == key:
                    return re.sub(r"\s*\(.*?\)", "", f["label"]).strip().lower()
    del families
    return key.replace("_mm", "").replace("_", " ")


def _restricted_keys(family):
    from .. import families
    return set(families.field_keys(family, ("restricted",)))


def _family_name(family):
    if family in FAMILY_NAMES:
        return FAMILY_NAMES[family]
    from .. import families
    return (families.spec(family) or {}).get("label", "product").lower()


def _plan_preview(ctx, conversation, message, state, family):
    """Compute the same proposed values used for status, descriptions and supplier lookup."""
    from .. import sources
    from . import configured, schema

    planned = state.planned or {}
    start = planned.get("start") or message.pk
    target = planned.get("reference")
    reference, problem = _approved_reference(ctx, target, family) if target else (None, "")
    facts = copied_values(ctx, reference) if reference else {}
    view = schema.for_family(family)
    if not view:
        return facts, {}, problem
    if family in FAMILY_NAMES:
        claims = _claims_since(conversation, message, start, reference.facts if reference else None)
        changes = _planned_relative(conversation, message, start, view, claims)
    else:
        claims, changes, _questions, _notes = configured._collect(conversation, message, start, view,
                                                                  reference.facts if reference else None)
    def valid(key, value, origin="supplied"):
        return value not in services.EMPTY and proposals.check_update(
            ctx, family, None, {"field": key, "value": value, "origin": origin})["ok"]
    selected = planned.get("source")
    only, overridden = _row_fields(selected, claims)
    own = {k: c["value"] for k, (_m, c) in claims.items() if valid(k, c["value"]) and k not in overridden}
    imported = {}
    if selected:
        row = sources.confirmed_row(ctx.workspace, selected["document"], selected["row"])
        if row and row["family"] in ("", family):
            source_fields = SOURCE_FIELDS if family in FAMILY_NAMES else {f.key for f in view.fields if f.access != "restricted"}
            imported = {k: v for k, v in row["values"].items()
                        if k in source_fields and (k not in claims or k in overridden)
                        and (only is None or k in only) and valid(k, v, "imported")}
    if family not in FAMILY_NAMES:
        changed = {k for k, v in own.items() if facts.get(k) != v} | {c["field"] for _m, c in changes}
        for key in families.dependents(family, changed):
            facts.pop(key, None)
    facts.update(imported)
    facts.update(own)
    workings = {}
    from .configured import SUPPLIER_SAID
    for _employee, change in changes:
        key = change["field"]
        field_spec = view.field(key)
        base, origin = own.get(key), "your message"
        reusable = reference and field_spec and (field_spec.access == "public" or key in families.reuse_fields(family))
        if change.get("anchor") == "reference":
            base = None      # "keep the outer diameter from the reference": only the reference's value counts
        # Continuation: the same precedence as the stored suggestion (configured._base_value): a change starts from the
        # supplier row only when its message mentions the supplier ("1 mm narrower than the supplier says") or there is
        # no reference value; "1 mm wider" said about the reference stays relative to the reference.
        if not base and imported.get(key) and change.get("anchor") != "reference" and (
                SUPPLIER_SAID.search(_employee.text) or not (reusable and reference.facts.get(key) not in services.EMPTY)):
            base, origin = imported[key], "the supplier row"
        if not base and reusable:
            base = reference.facts.get(key)
            origin = reference.item.material_id
        total = schema.apply_delta(base, change["delta"]) if base not in services.EMPTY else None
        if total is not None and field_spec and valid(key, total):
            workings[key] = (base, origin, change["delta"], field_spec.unit)
            facts[key] = total
    return facts, workings, problem


def _kept_from_reference(conversation, message, start, family, claims):
    """Fields whose stated value was later replaced by "keep the <field> from the reference"."""
    from .schema import for_family
    view = for_family(family) if family else None
    if view is None:
        return set()
    return {c["field"] for turn, c in _planned_relative(conversation, message, start, view, claims)
            if c.get("anchor") == "reference" and (c["field"] not in claims or claims[c["field"]][0].pk < turn.pk)}


def kept_start(state):
    """Where a request began when DataDesk's last reply asked which product should be the reference (no plan exists)."""
    last = state.last or {}
    return (last.get("kept_plan") or {}).get("start") if last.get("intent") == "clarify" else None


def _row_fields(source, claims):
    """Continuation: a supplier row chosen "for the outer diameter" supplies only the fields named, and for those the
    later instruction wins over a value the employee gave earlier. Returns (fields or None, overridden keys)."""
    only = (source or {}).get("fields") or None
    at = (source or {}).get("at") or 0
    overridden = {k for k in (only or ()) if k in claims and claims[k][0].pk < at}
    return only, overridden


def _named_row_fields(text):
    named = [k for k, pattern in ROW_FIELD_WORDS.items() if re.search(pattern, text, re.I) and k != "supplier"]
    if ALL_SIZES.search(text):
        named = list(dict.fromkeys(named + ["nominal_mm", "outer_mm", "width_mm"]))
    return named


def _terms(fields):
    names = [_label(f) for f in fields]
    if "drawing" in fields and "drawing_rev" in fields:
        names = [n for n in names if n not in ("drawing reference", "drawing revision")] + ["drawing reference and revision"]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def missing(ctx, conversation, message, state, u):
    info = outstanding(ctx, conversation, state)
    if info is None:
        return Result("missing", "There's no product in progress in this conversation. Would you like to find a "
                                 "product or start a new one?", {"suggestions": _suggestions(ctx)[:2]})
    needed, waiting = info["needed"], info["waiting"]
    issues_noted = False
    suggested_code = None
    if info["stage"] == "plan":
        if "material_id" in needed:
            text = "To start the new product I still need its product code" + (
                " and what kind of product it is." if "family" in needed else ".")
            family_now = info.get("family")
            if family_now:
                from ..learning import next_code
                suggestion = next_code(ctx.workspace, family_now)
                if suggestion:
                    # Session 23 (BR02, D-127): a suggestion from the approved pattern; nothing is reserved.
                    style = f"{suggestion['example']} style" if suggestion.get("example") else suggestion["pattern"]
                    text += (f" Following your approved code pattern ({style}), the next free code "
                             f"would be {suggestion['code']}; it's only a suggestion until you use it.")
                    suggested_code = {"family": family_now, "code": suggestion["code"]}
        else:
            text = f"The plan is for {state.planned['material_id']}. You can continue preparing its suggestions."
        family = info.get("family")
        if family:
            reference = (state.planned or {}).get("reference")
            if reference and reference.get("material_id"):
                text += f" Reference: {reference['material_id']} (approved revision {services.revision_no(reference.get('id'), reference.get('number'))})."
            for key, (base, origin, delta, unit) in info["workings"].items():
                suffix = f" {unit}" if unit else ""
                sign = "−" if delta.startswith("-") else "+"
                text += (f" Planned {_label(key)}: {info['facts'][key]}{suffix} " + (
                         f"(the same as {origin})." if delta == "0" else
                         f"({base}{suffix} from {origin} {sign} {delta.lstrip('-')}{suffix})."))
            noted = info["facts"]
            later = [f for f in needed if f != "material_id"]
            if info["problems"]:
                text += " " + " ".join(info["problems"])
            if noted:
                # Session 27: the values themselves, so "where had we got to?" answers the question.
                told = [f for f in required_fields(family) if f in noted and f not in info["workings"]]
                text += (" So far: " + _join_codes([_value_text(f, noted[f]) if family in FAMILY_NAMES else f"{_label(f)} {noted[f]}"
                                                    for f in told]) + " (not yet verified).") if told else ""
            if later:
                text += f" Still unknown: the {_terms(later)}."
            text += (" Nothing can be approved until a draft exists, every value is verified by you and someone else "
                     "approves it.")
    elif info["stage"] == "apply":
        text = f"First apply the suggestion to create {info['code']}."
        if needed:
            text += f" After that I still need the {_terms(needed)}."
        else:
            text += " All required information is suggested; you'll verify it in the draft."
        if info.get("copied"):
            text += (" Classification and grade come from the reference." if info["family"] in FAMILY_NAMES
                     else f" The {_terms(info['copied'])} {'comes' if len(info['copied']) == 1 else 'come'} from the reference.")
    else:
        parts = []
        if needed:
            parts.append(f"I still need the {_terms(needed)}.")
        if waiting:
            parts.append(f"Suggestions for the {_terms(list(waiting))} are waiting for you to apply.")
        parts += info["problems"]
        if not parts:
            parts.append({"verify": "All required information is there. Next, check each value against its source, "
                                    "tick Verify beside it and save.",
                          "review": "Everything is complete and verified. You can submit it for review.",
                          "approved": "It is approved. Nothing else is needed."}.get(
                info["stage"], "It is with the reviewer now. Nothing else is needed from you."))
        text = " ".join(parts)
    if info.get("notice"):
        text += " " + info["notice"]
    if state.draft:
        # Session 23 (BR19): recorded data issues on the draft, with whether they block approval and who acts.
        open_issues = list(Item.objects.get(pk=state.draft["id"]).data_issues.filter(
            status__in=("open", "under_review", "resolution_proposed")).order_by("severity")[:4])
        if open_issues:
            issues_noted = True
            text += " Open data issues: " + "; ".join(
                f"{i.description.rstrip('.')} ({'blocks approval, an approver must resolve it' if i.severity == 'blocking' else 'observation'})"
                for i in open_issues) + "."
        # Session 17 (D-71): approved company conventions, advisory only.
        text += " Company conventions to check: " + " ".join(info["conventions"])
    return Result("missing", text, {"missing": needed, "stage": info["stage"],
                                    "conventions": info.get("conventions", []),
                                    "local_only": info["stage"] == "plan" or issues_noted,
                                    **({"suggested_code": suggested_code} if suggested_code else {})})


def status(ctx, conversation, message, state, u):
    info = outstanding(ctx, conversation, state)
    if info is None or info["stage"] in ("plan", "apply"):
        return missing(ctx, conversation, message, state, u)
    view = services.detail(ctx.user, ctx.workspace, state.draft["id"])
    done = sum(1 for f in required_fields(info["family"]) if view["facts"].get(f) not in services.EMPTY)
    total = len(required_fields(info["family"]))
    text = (f"{state.draft['material_id']} is {view['status'].replace('review', 'in review')}: {done} of {total} "
            f"required values are filled{', verified' if view['verified'] else ', not yet verified'}.")
    detail = missing(ctx, conversation, message, state, u)
    return Result("status", f"{text} {detail.text}", {**detail.data, "progress": [done, total]})


def describe(ctx, conversation, message, state, u):
    from .. import knowledge
    typed = [{"material_id": c["value"]} for k, c in u.extraction["claims"].items() if field_of(k) in ("mention", "reference")]
    in_progress = bool(state.draft or state.pending_create or (state.planned or {}).get("family"))
    # Session 19 (R6): with a product in progress, only a code the employee typed redirects the description.
    named = typed if in_progress else ([t for t in u.targets if t.get("material_id")] or typed)
    if named:
        # "write the customer description for GK-100104": that approved product (Session 16).
        found, missing = _resolve(ctx, named[:1])
        if not found:
            return Result("describe", f"I couldn't find {missing[0]} in this workspace.", {"local_only": True})
        if found[0]["id"] != (state.draft or {}).get("id"):
            state = replace(state, focus=_ref(found[0]), draft=None, planned=None, pending_create=None)
    if state.draft:
        view = services.detail(ctx.user, ctx.workspace, state.draft["id"])
        facts, family = dict(view["facts"]), state.draft["family"]
    elif state.pending_create:
        family = state.pending_create.family
        facts = copied_values(ctx, state.pending_create.reference) if state.pending_create.reference_id else {}
    elif (state.planned or {}).get("family") and not named:
        family = state.planned["family"]
        facts, _workings, problem = _plan_preview(ctx, conversation, message, state, family)
        if problem:
            return Result("describe", problem, {"local_only": True})
        if family in FAMILY_NAMES:
            needs = [f for f in ("grade", "nominal_mm") if facts.get(f, "") in services.EMPTY]
            if needs:
                return Result("describe", f"The new product's description is built from its classification, grade and "
                                          f"nominal diameter. The plan doesn't have the {_terms(needs)} yet, so I can't "
                                          "write it; tell me and I'll preview it.", {"missing": needs})
    elif state.focus:
        release, problem = _approved_reference(ctx, state.focus, state.focus.get("family"))
        if problem:
            return Result("describe", problem, {})
        approval = release.approval
        texts = services._description(release.item.family, release.facts, workspace=ctx.workspace,
                                      version=approval.knowledge_version, family_version=approval.family_version)
        return Result("describe", f"{release.item.material_id} (approved revision {services.revision_no(release.item_id, release.number)}) · "
                                  f"Customer description: “{texts['short']}”",
                      {"description": {**texts, "length": len(texts["short"]),
                                       "knowledge_version": approval.knowledge_version, "preview": False},
                       "local_only": True, "focus": state.focus})
    else:
        return Result("describe", "Open an approved product or start a draft to see its customer description.", {})
    waiting = _pending_fields(conversation, state)
    preview = {**facts, **waiting}
    if family not in FAMILY_NAMES:
        # Session 25 (long conversation): a value the family's description format uses is still unknown, so the
        # preview would read "Bolt x 55 8.8 Black oxide". DataDesk says what it needs instead of a broken text.
        from .. import families
        from .schema import for_family
        spec, schema = families.spec(family) or {}, for_family(family)
        used = [k for k in re.findall(r"\{(\w+)\}", spec.get("description", "")) if k != "label"]
        unknown = [k for k in used if str(preview.get(k, "") or "").strip() in ("", "?", "N/A")]
        if unknown and schema is not None:
            names = [schema.field(k).name if schema.field(k) else k.replace("_", " ") for k in unknown]
            uses = [schema.field(k).name if schema.field(k) else k.replace("_", " ") for k in used]
            return Result("describe", f"The customer description of a {schema.label.lower()} is built from its "
                                      f"{_join_plain(uses)}. The {_join_plain(names)} "
                                      f"{'is' if len(names) == 1 else 'are'} not known yet, so I can't write it; tell "
                                      "me and I'll preview it.", {"missing": unknown, "local_only": True})
        texts = services._description(family, preview)
        text = f"Customer description: “{texts['long']}”"
        if waiting:
            text += " This preview includes suggestions you haven't applied yet."
        return Result("describe", text, {"description": {**texts, "length": len(texts["short"]),
                                                         "knowledge_version": 0, "preview": bool(waiting)}})
    needs = [f for f in ("grade", "nominal_mm") if preview.get(f, "") in services.EMPTY]
    if needs:
        return Result("describe", f"I need the {_terms(needs)} before I can write the description.", {"missing": needs})
    texts, version = knowledge.describe(ctx.workspace, family, preview, internal=True)
    short = texts["short"]
    text = f"Customer short description: “{short}” ({len(short)} of 40 characters)."
    if len(short) > 40:
        text += " It is too long for the customer profile; review the wording or grade."
    text += f" Customer description: “{texts['long']}”"
    if waiting:
        text += " This preview includes suggestions you haven't applied yet."
    return Result("describe", text, {"description": {**texts, "length": len(short), "knowledge_version": version,
                                                     "preview": bool(waiting)}})


def conventions(ctx, conversation, message, state, u):
    """Company conventions for the family asked about (S18-F09). Approved knowledge is stated as the rule;
    patterns DataDesk only observed in approved records are labelled as observations, with their support,
    because frequency alone does not make a convention correct or mandatory."""
    from .. import knowledge, learning
    from . import schema
    family = (u.extraction["claims"].get("family") or {}).get("value", "") if u else ""
    if not family:
        family = schema.detect_family(message.text, schema.configured(ctx.workspace))[0] or ""
    if not family and state is not None:
        # Session 26: "what's the next free code?" while working on a seal asks about seals.
        family = ((state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "") or (
            state.planned or {}).get("family") or (state.criteria or {}).get("family") or (state.configured_search or {}).get("family") or "")
    numbering = bool(re.search(r"\b(?:numb\w*|codes?|coded|identifiers?|ids?|part\s+numbers?)\b", message.text, re.I))
    active = [i for i in knowledge.active(ctx.workspace) if not family or i.family in (family, "")]
    if numbering:
        active.sort(key=lambda i: i.kind != "code")
    approved = {(i.kind, i.key, i.family) for i in knowledge.active(ctx.workspace)}
    observed = [f for f in learning.findings(ctx.workspace)
                if (not family or f["family"] == family) and (f["kind"], f["key"], f["family"]) not in approved]
    if numbering:
        active = [i for i in active if i.kind == "code"] or active
        observed = [f for f in observed if f["kind"] == "code" and not any(
            i.kind == "code" and i.family == f["family"] for i in active)]
    else:
        observed.sort(key=lambda f: f["kind"] == "code")
    parts = []
    suggested_code = None
    from .intent import NEXT_CODE
    label = FAMILY_NAMES.get(family) or ((families.spec(family) or {}).get("label", "") or "").lower() if family else ""
    if family and NEXT_CODE.search(message.text):
        # Session 25: "what code should my next rod seal get?" is answered with the next free code in the APPROVED
        # pattern (BR02, D-127), never the pattern's example (which already exists). It is a suggestion only.
        found = learning.next_code(ctx.workspace, family)
        if found:
            suggested_code = {"family": family, "code": found["code"]}
            parts.append(f"The next unused {label} code in the approved pattern ({found['example']} style) is "
                         f"{found['code']}. It's a suggestion: nothing is reserved, and DataDesk checks the code is still "
                         "free when the draft is created.")
        else:
            parts.append(f"There's no approved code pattern for {label}s, so I can't suggest the next code; use the "
                         "code your team assigns.")
    if active:
        parts.append("Approved conventions: " + " ".join(knowledge.sentence(i) for i in active[:4]))
    if observed:
        notes = []
        for f in observed[:2]:
            example = f["payload"].get("example")
            if f["kind"] == "code":
                others = [e.get("material_id") or e.get("item") for e in f["exceptions"][:2]]
                others = [o for o in others if o]
                notes.append(f["reason"].replace("follow this pattern", f"look like {example}").rstrip(".")
                             + (f"; the rest are exceptions such as {', '.join(others)}" if others else "") + ".")
            else:
                notes.append(f["reason"].rstrip(".") + ".")
        lead = ("Not approved as a rule yet, but observed in approved records: " if active or not parts else "")
        parts.append((lead or "Not approved as a rule yet, but observed in approved records: ") + " ".join(notes)
                     + " An observed pattern only becomes a rule when someone proposes it on the Business knowledge "
                       "page and another person approves it.")
    if not parts or (len(parts) == 1 and NEXT_CODE.search(message.text) and not active and not observed):
        from ..catalogue import released_revisions
        codes = list(released_revisions(ctx.workspace).filter(item__family=family).order_by("item__material_id")
                     .values_list("item__material_id", flat=True)[:400]) if family else []
        # Session 25 (F24-09 themes): with no approved convention, real approved codes are shown as examples (clearly not
        # a rule), so the employee is not left with nothing and nothing is invented from general practice.
        examples = [codes[i] for i in sorted({0, len(codes) // 2, len(codes) - 1})] if len(codes) >= 3 else codes
        text = ("No naming or code convention has been approved for this workspace yet, and the approved records don't "
                "follow one pattern closely enough for me to call it a convention.")
        if examples:
            text += (f" Examples of approved {label} codes (examples only, not a rule): {', '.join(examples)}.")
        text += " A steward can propose a convention on the Business knowledge page; another person approves it."
        return Result("conventions", " ".join([*parts, text]) if parts else text,
                      {"local_only": True, **({"suggested_code": suggested_code} if suggested_code else {})})
    # Session 19: company conventions are DataDesk facts; the live model reworded them into vague or wrong
    # statements, so they are shown in DataDesk's own words.
    return Result("conventions", " ".join(parts), {"knowledge": [i.pk for i in active[:4]], "local_only": True,
                                                   **({"suggested_code": suggested_code} if suggested_code else {})})


def family_fields(ctx, conversation, message, state, u, family=""):
    """Which fields a product family needs (Session 17): from the built-in contract or the owner's
    configured family definition. Restricted fields are not listed."""
    from .. import families
    from .disclosure import required_fields
    available = [key for key, _label in families.workspace_families(ctx.workspace)]
    named = (u.extraction["claims"].get("family") or {}).get("value", "") if u else ""
    if not named:
        from . import schema
        named = schema.detect_family(message.text, schema.configured(ctx.workspace))[0] or ""
    info = outstanding(ctx, conversation, state)
    family = (family or named or (info or {}).get("family") or (state.criteria or {}).get("family")
              or (available[0] if available else "rod"))
    others = [label.lower() for key, label in families.workspace_families(ctx.workspace) if key != family]
    if family in FAMILY_NAMES:
        text = f"A {FAMILY_NAMES[family]} needs: " + ", ".join(_label(f) for f in required_fields(family)) + "."
    else:
        found = families.spec(family) or {"fields": [], "label": family}
        needed = [f["label"].lower() for f in found["fields"] if f["required"] and f["access"] != "restricted"]
        optional = [f["label"].lower() for f in found["fields"] if not f["required"] and f["access"] != "restricted"]
        text = f"A {found['label'].lower()} record needs: {', '.join(needed)}."
        if optional:
            text += f" Optional: {', '.join(optional)}."
    if others:
        text += f" Other product families here: {', '.join(others)}."
    text += " Every technical value is verified by an employee before review."
    return Result("knowledge", text, {"configured": family not in FAMILY_NAMES, "intent": "fields"})


def action(ctx, conversation, message, state, u):
    text = ("I can't approve, verify, export or delete records from the conversation, and approval always needs someone "
            "other than the person who prepared the revision. Use the product page: a complete draft that you have "
            "verified is submitted for review, and someone with approval permission decides it there.")
    info = outstanding(ctx, conversation, state)
    if info and info["stage"] == "review":
        text = "The draft is complete and verified. Use “Submit for review” under Suggested changes to send it."
    return Result("action", text, {})


CONFIRM_RESTART = "Yes, drop it and start fresh"


def resume(ctx, conversation, message, state, u):
    """Pick the active task back up after an aside, from the stored state (Session 16).

    Session 19 (R7): the most recent task wins. A search made after a product was planned is what "where were we"
    means; the plan is mentioned so the employee can switch back to it."""
    product_task = state.draft or state.pending_create or state.planned
    asked_for_product = re.search(r"\b(?:new\s+(?:product|one|seal|gasket|item|bolt|bearing)|plan|draft|record)\b",
                                  message.text, re.I)
    if product_task and not asked_for_product:
        # Session 28: "back to the seal I was doing" names the product in progress, which wins over a newer search.
        from . import query as q
        from .answers import IN_HAND
        family = (state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "") or (state.planned or {}).get("family")
        words = q.lexicon(ctx.workspace).get(family) if family else None
        names = {w for w in ((words.label, words.label.split()[-1], words.plural) if words is not None else ()) if w}
        if state.reference and state.reference.get("id") and family:
            # Session 29: "back to the u-cup" names the plan by its reference's type (or grade), not only by the family name.
            release = q.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first()
            for key in ("classification", "grade", "seal_type", "mount"):
                value = str((release.facts.get(key) if release is not None else "") or "")
                if len(value) >= 3:
                    names |= {value, value.split()[0]} if len(value.split()[0]) >= 3 else {value}
        asked_for_product = IN_HAND.search(message.text) or (names and re.search(
            r"\b(?:the|my|our|that)\s+(?:" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")\b", message.text, re.I))
    if product_task and state.results and _search_is_newer(conversation) and not asked_for_product:
        c = state.criteria or {}
        what = FAMILY_PLURAL.get(c.get("family", ""), "products")
        size = f" around {c['near']} mm" if c.get("near") else ""
        top = ", ".join(_brief(r) for r in state.results[:3] if r.get("dimensions"))
        name = (state.draft or {}).get("material_id") or (
            state.pending_create.value if state.pending_create else "") or "The new product plan"
        text = (f"Sure. Most recently we were looking at {what}{size}." + (f" The top results were {top}." if top else "")
                + f" {name} is still waiting too; say “back to the new product” to carry on with it.")
        return Result("resume", text, {"results": state.results, "search_criteria": state.criteria,
                                       "configured_search": state.configured_search, "restored_search": state.active_search,
                                       "active_task": "search",
                                       "suggestions": ["Back to the new product", "Compare the first two"]})
    if product_task:
        info = missing(ctx, conversation, message, state, u)
        lead = "Sure, back to it. "
        return Result("resume", lead + info.text, {**info.data, "intent": "resume", "active_task": "product"})
    if state.results:
        c = state.criteria or {}
        what = FAMILY_PLURAL.get(c.get("family", ""), "products")
        size = f" around {c['near']} mm" if c.get("near") else ""
        top = ", ".join(_brief(r) for r in state.results[:3] if r.get("dimensions"))
        text = (f"Sure. We were looking at {what}{size}." + (f" The top results were {top}." if top else "")
                + " Want to compare them, look closer at one, or use one as a reference?")
        return Result("resume", text, {"results": state.results, "search_criteria": state.criteria,
                                       "configured_search": state.configured_search, "restored_search": state.active_search,
                                       "active_task": "search",
                                       "suggestions": ["Compare the first two", "Tell me about the first one"]})
    return Result("resume", "We hadn't started anything yet. What would you like to work on?",
                  {"suggestions": _suggestions(ctx)[:3]})


def _search_is_newer(conversation):
    """True when the newest search came after the newest step on the product in progress."""
    product_steps = ("create", "update", "missing", "supplier_fill", "describe", "correct_pair", "status", "retract",
                     "batch", "conflict")
    for data in conversation.messages.filter(author="assistant").order_by("-pk").values_list("data", flat=True)[:40]:
        intent = (data or {}).get("intent")
        task = (data or {}).get("active_task")
        if task:
            return task == "search"
        if intent in ("search", "closest", "previous_results") and (
                "search_criteria" in data or "configured_search" in data):
            return True
        if intent in product_steps:
            return False
    return False


def previous_results(ctx, conversation, message, state, u):
    """Step back by search occurrence, even if two searches displayed the same products."""
    previous = next((snapshot for snapshot in state.searches
                     if state.active_search and snapshot[0] < state.active_search), None)
    if u.reason == "earlier list named by its family" and u.targets:
        # Session 25: the list the employee named by its family, not simply the one before the current list.
        wanted = [t.get("material_id") for t in u.targets]
        previous = next((snapshot for snapshot in state.searches
                         if [r.get("material_id") for r in (snapshot[1] or [])][:len(wanted)] == wanted), previous)
    if previous is None:
        return Result("previous_results", "There's no earlier result list in this conversation.",
                      {"results": state.results})
    source, earlier, criteria, configured = previous
    top = ", ".join(_brief(r) for r in earlier[:3] if r.get("dimensions")) or ", ".join(
        r["material_id"] for r in earlier[:3])
    text = f"Back to the earlier results: {top}." if top else "That earlier search found no approved products."
    return Result("previous_results", text,
                  {"results": earlier, "search_criteria": criteria, "configured_search": configured,
                   "restored_search": source,
                   "suggestions": ["Compare the first two", "Tell me about the first one"] if earlier else []})


def restart(ctx, conversation, message, state, u):
    work = state.pending_create or state.planned or conversation.proposals.filter(status="pending").exists()
    if work and message.text.strip() != CONFIRM_RESTART:
        # Dropping planned or proposed work is consequential: ask first (Session 16).
        return Result("clarify", "Do you want me to drop what we've prepared so far and start fresh, or keep it "
                                 "and carry on?", {"suggestions": [CONFIRM_RESTART, "Keep it and carry on"],
                                                   "aside": True})
    with transaction.atomic():
        conversation.proposals.filter(status="pending").update(status="stale")
    text = "Okay, starting again. I've cleared the earlier results and suggestions."
    if state.draft:
        text = (f"This conversation stays linked to the draft {state.draft['material_id']}. I've cleared the earlier "
                "results and suggestions. To work on a different product, start a new conversation.")
    return Result("restart", text, {"restart": True, "planned": None, "suggestions": _suggestions(ctx)[:3]})


NUMERIC_FIELDS = ("nominal_mm", "outer_mm", "width_mm", "pack")


def _single_measurement(text):
    from .schema import NUMBER, UNIT

    correction = r"(?:\s*(?:actually|sorry|i meant|make it)\b[, ]*)*"
    return re.fullmatch(correction + NUMBER + UNIT + r"\s*[.!?]?\s*", text, re.I)


def clarify(ctx, conversation, message, state, u, *, measurement_only=False):
    """The smallest useful question, built locally from the conversation, with selectable answers."""
    number = _single_measurement(message.text)
    info = outstanding(ctx, conversation, state)
    if info and info["stage"] != "plan" and number:
        family = info["family"]
        value, supplied_unit = number.groups()
        supplied_unit = (supplied_unit or "").lower()
        if "/" in value or "," in value or (supplied_unit and supplied_unit not in
                                             {"mm", "millimetre", "millimetres", "millimeter", "millimeters"}):
            raw = f"{value} {supplied_unit}".strip()
            return Result("clarify", f"Which field does {raw} belong to? Give its name with the original "
                                     "unit or fraction so I can preserve the measurement you supplied.", {})
        if family in FAMILY_NAMES:
            fields = [f for f in NUMERIC_FIELDS if f in required_fields(family)]
            unit = lambda f: " mm" if f.endswith("_mm") else ""
        else:
            from .schema import for_family
            s = for_family(family)
            fields = [f.key for f in s.fields if f.type in ("decimal", "integer") and f.access != "restricted"]
            unit = lambda f: " mm" if s.field(f).unit == "mm" else ""
        fields = [f for f in fields if (not supplied_unit or unit(f)) and (f != "pack" or "." not in value)]
        ranked = [f for f in fields if f == (state.last or {}).get("field_focus")]
        ranked += [f for f in fields if f in info["needed"] and f not in ranked]
        ranked += [f for f in fields if f not in ranked]
        if not ranked:
            return None
        first = ranked[0]
        just_discussed = first == (state.last or {}).get("field_focus")
        why = "still missing" if first in info["needed"] and not just_discussed else ""
        lead = f"Is {value}{unit(first)} the {_label(first)}{' (' + why + ')' if why else ''}?"
        return Result("clarify", lead + " Tap the right detail, or say it with its name.",
                      {"suggestions": [f"{_label(f).capitalize()} {value}{unit(f)}" for f in ranked[:4]],
                       "field_focus": first})
    if measurement_only:
        return None
    if info and info["stage"] != "plan":
        needed = info["needed"][:3]
        text = "What would you like to do with the draft?"
        if needed:
            text += f" It still needs the {_terms(needed)}."
        return Result("clarify", text, {"suggestions": ["What's still missing?", "Where did the values come from?",
                                                       "Check the supplier document"]})
    if state.results:
        options = state.results[:3]
        listed = "; ".join(f"{i + 1}) {_brief(r) if r.get('dimensions') else r['material_id']}"
                           for i, r in enumerate(options))
        return Result("clarify", f"Which product do you mean? The last results were: {listed}.",
                      {"suggestions": [f"Use the {o} one" for o in ("first", "second", "third")[:len(options)]]
                       + (["Compare the first two"] if len(options) > 1 else []), "results": state.results})
    return None


def _off_topic(text, u, state):
    """No product signal at all: no values, codes, result references, product or trade words or digits."""
    from .glossary import terms as glossary_terms
    from .intent import DEICTIC, ORDINAL, REFINE, SEARCH_TERMS
    from .vocabulary import CLASSIFICATION_WORDS, MATERIAL_WORDS
    words = {w.lower().rstrip("s") for w in re.findall(r"[A-Za-z][A-Za-z-]+", text)}
    trade = {w.rstrip("s") for w in CLASSIFICATION_WORDS | MATERIAL_WORDS}
    shown = {w.lower().rstrip("s") for r in state.results for k in ("classification", "grade")
             for w in re.findall(r"[A-Za-z][A-Za-z-]+", str(r.get(k) or ""))}
    if words & (trade | shown) or glossary_terms(text) or REFINE.search(text):
        return False      # S18-F21: "what about U-cups instead" is about products
    from .intent import HELP
    if HELP.search(text):
        return False      # a question about the assistant itself
    if (state.planned or state.pending_create or state.draft) and re.search(
            r"\b(?:so\s+far|worked\s+out|unsure|not\s+sure|plan|next|progress|it|this|that)\b", text, re.I):
        return False      # Session 19: a question about the product in progress
    return not (u.extraction["claims"] or u.extraction["search"] or u.targets or re.search(r"\d", text)
                or ORDINAL.search(text) or SEARCH_TERMS.search(text) or DEICTIC.search(text)
                or re.search(r"\b(?:draft|record|supplier|product|code|approv\w*|export|import|missing|compare|"
                             r"description|reference|size|grade|material|family|search|result)", text, re.I))


def _task_summary(state):
    criteria = state.criteria or {}
    if state.draft:
        return f"the draft {state.draft.get('material_id', '')}".strip()
    if state.pending_create or state.planned:
        return "the new product"
    if criteria.get("family") or criteria.get("near") or criteria.get("low"):
        what = FAMILY_PLURAL.get(criteria.get("family") or "", "products")
        size = (f" around {criteria['near']} mm" if criteria.get("near") else
                f" between {criteria.get('low') or '0'} and {criteria.get('high') or 'any'} mm" if criteria.get("low") else "")
        return f"the {what}{size}"
    if state.results:
        return "those results"
    return ""


APPLY_REQUEST = re.compile(r"^\W*(?:(?:ok(?:ay)?|yes|yep|yeah|sure|great|perfect|fine|right|cool|thanks|"
                           r"looks?\s+(?:good|fine|right)|that'?s?\s+(?:good|fine|right))\W+)*(?:please\s+)?(?:"
                           r"(?:apply|accept|confirm|save|keep|use|add)\b(?:\s+(?:it|them|those|these|that|all|"
                           r"everything|the\s+suggestions?|the\s+changes|the\s+values|all\s+of\s+them|them\s+all|"
                           r"please))*|go\s+ahead|do\s+it|make\s+(?:it|the\s+draft)|create\s+the\s+draft)\W*$", re.I)


def no_code_suggested(ctx, conversation, state):
    """Continuation: "use that code" when DataDesk has not just suggested one (no approved code pattern, or the
    suggestion was several turns ago): the employee types the code; nothing is invented."""
    from .. import learning
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    label = FAMILY_NAMES.get(family) or ((families.spec(family) or {}).get("label", "") or "product").lower()
    pattern = learning.next_code(ctx.workspace, family) if family else None
    if pattern:
        return Result("help", f"I haven't just suggested a code. The next free {label} code in your approved pattern is "
                              f"{pattern['code']}; say “use that code” to take it, or type the code you want.",
                      {"local_only": True, "suggested_code": {"family": family, "code": pattern["code"]}})
    return Result("help", f"I haven't suggested a code: there's no approved code pattern for {label}s, so please type the "
                          "code your team assigns.", {"local_only": True, "questions": ["material_id"]})


def apply_guidance(ctx, conversation, state):
    """Continuation (offline review): "apply them", "go ahead", "accept all" after DataDesk prepared suggestions.
    Applying is the employee's own step in the panel, so the reply says exactly where and what happens next."""
    pending = conversation.proposals.filter(status="pending") if conversation else None
    if pending is not None and pending.exists():
        creates = pending.filter(kind="create").first()
        text = ("Applying is your step, so you see every value before it's saved: in the Suggested changes panel beside "
                "the chat, keep the suggestions you want ticked and press Apply selected (unticked ones are dismissed).")
        if creates is not None:
            text += f" That creates the draft {creates.value}."
        text += (" Applied values are saved as not yet verified; you verify them on the product page before you "
                 "submit it for review.")
        return Result("help", text, {"local_only": True})
    if state.planned and not state.draft:
        return Result("help", "Nothing is ready to apply yet: the new product needs its product code first. What code "
                              "should it have?", {"local_only": True, "questions": ["material_id"]})
    if state.draft:
        info = outstanding(ctx, conversation, state)
        needed = (info or {}).get("needed") or []
        tail = (f" It still needs the {_terms(needed)}." if needed else
                " Its details are complete: verify the values on the product page, then submit it for review.")
        return Result("help", f"There's nothing waiting to apply for {state.draft.get('material_id', 'the draft')}."
                              + tail, {"local_only": True})
    return Result("help", "There's nothing to apply right now. Start a new product or name a product code and I'll "
                          "prepare suggestions.", {"local_only": True})


def unclear(ctx, conversation, message, state, u):
    if APPLY_REQUEST.match(message.text.strip()):
        return apply_guidance(ctx, conversation, state)
    if u.reason == "values without a product":
        text = ("I can see sizes in your message but not what you'd like to do with them. Do you want to find "
                "existing products with those sizes, or start a new product?")
        return Result("unclear", text, {"suggestions": ["Find products with those sizes", "Create a new rod seal"]})
    from . import query
    kinds = [w.plural for w in query.lexicon(ctx.workspace).values()] if not _task_summary(state) else []
    here = f" The approved products here are {_join_plain(kinds)}." if kinds else ""
    if here and re.search(r"\d|\b(?:which|list|find|show|any|stock|" + "|".join(query.EXTREMES) + r")\b", message.text, re.I) and not re.search(
            r"\b(?:you|your|weather|time|day|lunch|coffee|weekend|joke|news|game)\b", message.text, re.I):
        # Session 26: "17 tooth sprockets" in a business without sprockets: say what there is, not only that it wasn't understood.
        contextual = clarify(ctx, conversation, message, state, u)
        return contextual if contextual is not None else Result(
            "unclear", f"I couldn't match that to anything recorded.{here} Name one of those with a size or a detail, or give a product code.",
            {"suggestions": _suggestions(ctx)[:3]})
    if _off_topic(message.text, u, state):
        # S18-F05: small talk is not a product question; answer it and keep the task exactly as it was.
        task = _task_summary(state)
        text = "That one's outside what I can see; I only know this company's product data."
        if task:
            text += f" Whenever you're ready, we can carry on with {task}."
        return Result("unclear", text, {"aside": True, "suggestions": ["Carry on"] if task else _suggestions(ctx)[:3]})
    contextual = clarify(ctx, conversation, message, state, u)
    if contextual is not None:
        return contextual
    return Result("unclear", "I'm not sure what you'd like to do. I can find existing products, compare them, start "
                             "a new product from a reference, or check what's missing on a draft.",
                  {"suggestions": _suggestions(ctx)[:3]})


# --------------------------------------------------------------------------------------------
# Proposal intents (create / update). Values come only from the employee's claims or an
# approved reference the employee chose. Nothing is applied here.


def _bind(conversation, field_name, value, upto):
    """Employee evidence for a value: the newest message in this conversation that states it."""
    from .interpretation import claims_of
    for candidate in conversation.messages.filter(author="employee", pk__lte=upto).order_by("-pk")[:20]:
        for key, claim in claims_of(candidate, conversation.workspace_id).items():
            bare = field_name == "material_id" and field_of(key) == "mention" and candidate.text.strip() == value
            if (field_of(key) == field_name or bare or (field_name == "reference" and field_of(key) in
                                                        ("reference", "mention", "compare"))) and claim["value"] == value:
                return {"kind": "employee", "message": candidate.pk, "field": field_name, "span": claim["span"],
                        "value": value}
    return None


DESCRIBED_PHRASE = re.compile(r"\b(?:the|that)\s+(?:[\w.-]+\s+){1,5}(?:ones?|version|option|variant)\b", re.I)


KEEP = re.compile(r"\b(?:keep|leave|same|stays?|back\s+to|revert|restore|original|reference)\b", re.I)


def _claims_since(conversation, message, start, reference_facts=None):
    """Field claims from the messages since the plan started; newer values replace older ones.

    Session 25 (cycle 4, E25-03): with the chosen reference's facts, a value inside a "the ... one" phrase that equals
    the reference's own recorded value ("from the 40 OD one, 1 mm more OD") described the reference; it is not a
    value for the new product."""
    from .interpretation import claims_of, stored as stored_ops
    merged = {}
    for candidate in _plan_messages(conversation, message, start):
        phrases = [m.span() for m in DESCRIBED_PHRASE.finditer(candidate.text)] if reference_facts else []
        # Session 26 (S26-12): words that chose a reference ("use the 43 OD one") are never values of the new product, also after
        # the employee moves to another reference (the plan then claimed an outer diameter nobody had asked for).
        chosen = [m.span("phrase") for m in REFERENCE_DESCRIPTION.finditer(candidate.text)]
        wanted = (candidate.data or {}).get("carried_request") if candidate.pk != message.pk else None
        for key, claim in claims_of(candidate, conversation.workspace_id).items():
            if key not in FIELD_KEYS or (wanted and key not in wanted):
                continue                # Session 27: of an earlier request only the values asked for again
            span = claim.get("span") or [0, 0]
            if any(a <= span[0] and span[1] <= b for a, b in chosen):
                continue
            if phrases and str(reference_facts.get(key, "")) == str(claim["value"]) and any(
                    start_ <= span[0] and span[1] <= end for start_, end in phrases):
                continue
            merged[key] = (candidate, claim)
        if merged and KEEP.search(candidate.text):
            from .schema import for_family, understand as read_changes
            for view in (for_family("rod"), for_family("gasket")):
                for change in read_changes(candidate.text, view).relative:
                    if change.get("anchor") == "reference" and not change.get("rest"):
                        merged.pop(change["field"], None)       # S26-10: withdrawn for good, also for a later relative change
        for op in stored_ops(candidate):
            if op.get("kind") == "keep" and op.get("choice"):
                merged.pop(op["field"], None)       # Session 27.1: "forget all of that, just a straight copy": the changed grade goes back too
        if reference_facts:
            for key, words in (("grade", r"(?:material\s+)?grade|material|compound"), ("classification", r"classification|type")):
                # Session 26: "leave the grade as it was" withdraws the grade given earlier; the reference's stays.
                if re.search(r"\b(?:keep|leave|put)\s+(?:the\s+)?(?:" + words + r")\s+(?:back\s+(?:to\s+)?)?(?:the\s+same|unchanged|alone|"
                             r"(?:as|how|like|where|what)\s+it\s+(?:is|was)|as\s+is)\b|\b(?:go\s+back\s+to|revert\s+to|restore|back\s+to|use|keep)\s+the\s+"
                             r"(?:reference|original|old|first)(?:'s|s)?\s+(?:" + words + r")\b", candidate.text, re.I):
                    merged.pop(key, None)
    return merged


def _plan_messages(conversation, message, start):
    """Use product-work evidence only. A catalogue or supplier query can contain unrelated measurements."""
    # Session 29 (D-194): "ok carry on - outside 1 mm bigger" resumes the plan and changes it. The reply's preview counted the change, so the
    # prepared product must too; a plain "back to the housing" carries no values and adds nothing.
    steps = {"create", "update", "correct_pair", "retract", "resume"}
    turns = conversation.messages.filter(pk__range=(start or message.pk, message.pk)).order_by("pk")
    employee = None
    evidence = []
    for turn in turns:
        if turn.author == "employee":
            employee = turn
            if turn.pk == message.pk or turn.data.get("carried_plan_evidence") or turn.data.get("carried_request"):
                evidence.append(turn)
                employee = None
        elif employee and (turn.data.get("intent") in steps or (turn.data.get("intent") == "clarify" and employee.pk in (
                (turn.data.get("planned") or {}).get("start"), (turn.data.get("kept_plan") or {}).get("start")))):
            # Continuation: a clarification that kept the plan started by this message ("which rubber sealed one?")
            # leaves the message's own changes ("but with C3 clearance") as evidence for the plan.
            evidence.append(employee)
            employee = None
    return evidence


def _approved_reference(ctx, target, family):
    """(revision, problem) for a chosen reference: it must exist, be approved and match the family."""
    found, missing_names = _resolve(ctx, [target])
    if not found:
        return None, f"I couldn't find {missing_names[0]} in this workspace."
    item = Item.objects.get(pk=found[0]["id"])
    if item.lifecycle != "active":
        from ..lifecycle import retired_notice
        return None, retired_notice(item) + " Withdrawn products can't be used as a reference."
    release = services.latest_release(item)
    if release is None:
        return None, f"{item.material_id} has no approved revision, so it can't be used as a reference."
    selected_revision = target.get("number")
    if selected_revision is not None and release.number != selected_revision:
        return None, (f"{item.material_id} changed from approved revision {services.revision_no(item.pk, selected_revision)} to "
                      f"{services.revision_no(item.pk, release.number)}. "
                      "Review the new revision and name its product code to choose it again before I calculate "
                      "or suggest values.")
    if family and item.family != family:
        return None, (f"{item.material_id} is a {_family_name(item.family)}, not a {_family_name(family)}. "
                      "Choose a reference in the same family.")
    return release, ""


def create(ctx, conversation, message, state, u):
    """New product: wraps the planning/proposal steps and reports withheld input as notes."""
    result = _create(ctx, conversation, message, state, u)
    extra = [n[0].upper() + n[1:] + "." for n in u.extraction["notes"]]
    if extra:
        result.data["notes"] = list(result.data.get("notes", [])) + extra
    if "(calculated from" in result.text:
        result.data["notes"] = [n for n in result.data.get("notes", [])
                                if "relative change" not in n and "needs a current value" not in n]
    return result


def _unresolved_reference_position(text, u):
    from .intent import NUMBERED, ORDINAL
    if re.search(r"\b(?:first|second|third|last)\s+(?:one|bolt|\w+)?\s*(?:is|'s|will\s+be|can\s+be|should\s+be|=|:)\s*(?:called\s+|coded\s+)?(?=\S*\d)(?=\S*[A-Za-z])\S+", text, re.I):
        return False            # Session 27.1: "ok first one is BLT-M8X045-ZP-Q": a code for the product being planned
    return not u.targets and not u.source and bool(ORDINAL.search(text) or NUMBERED.search(text))


def _missing_reference_position(state=None, message=None):
    if state is not None and not state.results and not state.searches and not state.reference:
        # Session 22 (F22-21): "a new one like the last one we did" with nothing earlier in the conversation.
        data = {"local_only": True}
        if message is not None:
            from .followup import record
            data["clarification"] = record("missing_reference", message, (), "create", "no earlier product")
        return Result("create", "There's no earlier product in this conversation to base it on. Which product should "
                      "I use? Give its code, or tell me what to search for.", data)
    return Result("create", "There isn't a product at that position in the current search. "
                  "Name the reference product or run another search before choosing it.", {"local_only": True})


def _create(ctx, conversation, message, state, u):
    claims = u.extraction["claims"]
    in_hand = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    if in_hand and in_hand not in FAMILY_NAMES and not claims.get("family"):
        # Session 26 (S26-06): the product in progress belongs to a configured family; the seal and gasket path never
        # prepares it (it crashed). Its own step found nothing to use in this message.
        return Result("create", f"I couldn't use that for the new {_family_name(in_hand)}. Say the detail with its name, or ask what is still "
                                "needed.", {"local_only": True})
    target_family = next((t.get("family") for t in u.targets if t.get("family")), "")
    if not target_family and u.targets:
        resolved, _missing = _resolve(ctx, u.targets[:1])
        target_family = resolved[0]["family"] if resolved else ""
    if target_family and target_family not in FAMILY_NAMES:
        label = _family_name(target_family)
        resolved, _missing = _resolve(ctx, u.targets[:1])
        item = Item.objects.filter(pk=resolved[0]["id"]).first() if resolved else None
        if item is not None and item.lifecycle != "active":
            # Session 25 (long conversation): a withdrawn product named as the reference is explained, and the work in
            # progress is kept.
            from ..lifecycle import retired_notice
            kept = " Your current work is unchanged." if (state.pending_create or state.planned or state.draft) else ""
            return Result("create", f"{retired_notice(item)} It can't be used as a reference.{kept}",
                          {"results": state.results, "local_only": True})
        return Result("create", f"I couldn't start a new {label} from that message. Try “create a new {label}” "
                                "and give its details.", {"results": state.results})
    if RELATIVE.search(message.text) and not (u.targets or state.reference or state.pending_create or state.draft):
        u.extraction["notes"].append("a change such as “2 mm wider” needs a current value first; give the exact "
                                     "value in millimetres, or say it again once the draft is suggested")
    if state.draft:
        return Result("create", f"This conversation is already working on {state.draft['material_id']}. Start a new "
                                "conversation to create another product.", {"suggestions": []})
    planned = dict(state.planned or {})
    # Continuation (D-146 for seals and gaskets): once suggestions are prepared the plan lives on the create suggestion;
    # its recorded start keeps every value and relative change given since then (a new reference recalculates them).
    start = planned.get("start") or ((state.pending_create.source or {}).get("plan_start") if state.pending_create
                                     else None) or kept_start(state) or _asked_copy(conversation, message, u) or message.pk
    family = claims.get("family", {}).get("value") or planned.get("family", "")
    if state.pending_create and not planned:
        family = family or state.pending_create.family
    target = u.targets[0] if u.targets else None
    reference = None
    notes = []
    if target:
        reference, problem = _approved_reference(ctx, target, family)
        if problem:
            return Result("create", problem, {"planned": planned or None, "results": state.results})
    elif planned.get("reference"):
        reference, problem = _approved_reference(ctx, planned["reference"], family)
        if problem:
            return Result("create", problem, {"planned": planned, "local_only": True})
    elif state.pending_create and state.pending_create.reference_id:
        reference, problem = _approved_reference(ctx, state.reference, family)
        if problem:
            return Result("create", problem, {"local_only": True})
    family = family or (reference.item.family if reference else "")
    shown = {r.get("family") for r in state.results} - {None, ""}
    if not family and len(shown) == 1 and next(iter(shown)) in FAMILY_NAMES and (
            RELATIVE.search(message.text) or re.search(r"\b(?:like|similar|based|original|reference|one\s+of)\b",
                                                         message.text, re.I)):
        family = next(iter(shown))       # Session 19: "a new one 2 mm wider than the original" after a rod seal search
    identity = claims.get("material_id", {}).get("value") or planned.get("material_id", "")
    if not identity and u.reason == "product code given":
        identity = message.text.strip().rstrip(".")
    suggestion = (state.last or {}).get("suggested_code") or {}
    if not identity and u.reason == "suggested code accepted" and suggestion.get("code") and (
            not family or suggestion.get("family") == family):
        # Continuation: "use that code" after DataDesk suggested the next free code (D-127). The employee accepted
        # DataDesk's suggestion; the code is checked again when the draft is created.
        identity = suggestion["code"]
        family = family or suggestion.get("family", "")
    if not identity and state.pending_create:
        identity = state.pending_create.value
    ref_summary = ({"id": str(reference.item_id), "material_id": reference.item.material_id, "number": reference.number,
                    "family": reference.item.family} if reference else None)
    new_plan = {"family": family, "reference": ref_summary, "start": start, "material_id": identity}
    # S18-F10: a supplier part named while planning ("use the supplier part RX-2028") is the chosen row.
    chosen_row = (_source_row(conversation, message, state, planned, family)
                  if u.source or planned.get("source") or claims.get("supplier")
                  or re.search(r"\bsupplier", message.text, re.I)
                  or (state.sources and THE_ROW.search(message.text)) else None)
    if chosen_row:
        new_plan["source"] = {k: chosen_row[k] for k in ("document", "row", "name")}
        previous = planned.get("source") or {}
        named_fields = _named_row_fields(message.text) if re.search(r"\b(?:row|line|supplier)\b", message.text, re.I) else []
        if named_fields:
            new_plan["source"].update(fields=named_fields, at=message.pk)
        elif (previous.get("document"), previous.get("row")) == (chosen_row["document"], chosen_row["row"]):
            new_plan["source"].update({k: previous[k] for k in ("fields", "at") if k in previous})
        if not family and chosen_row.get("family") in FAMILY_NAMES:
            family = new_plan["family"] = chosen_row["family"]
        # Session 25 (D-140): the row's family comes only from evidence (a stated type, a document named for one family,
        # or the full nominal x outer x width set, sources.builtin_family); a pack quantity alone no longer implies a
        # gasket. Without that evidence the employee is asked.

    if not family:
        question = _family_question(ctx)
        if chosen_row:
            # Session 25 (D-140): say what is missing instead of guessing a family from sizes.
            code = chosen_row.get("values", {}).get("supplier") or f"row {chosen_row.get('row')}"
            question = (f"I'll use the supplier row {code}, but it doesn't state its product type and its values "
                        f"alone don't establish it. {question}")
        # Review C: the supplier row is named for the employee only; its supplier and item number never leave DataDesk.
        withheld = [v for v in ((chosen_row or {}).get("values", {}).get(k) for k in ("supplier", "item_no")) if v]
        return Result("create", question,
                      {"planned": new_plan, "results": state.results,
                       **({"local_only": True, "private": withheld} if chosen_row else {}),
                       "suggestions": ["A manufactured rod seal", "A purchased gasket"]})
    if not identity:
        lead = (f"Okay, a new {FAMILY_NAMES[family]} based on {reference.item.material_id} (approved revision "
                f"{services.revision_no(reference.item_id, reference.number)}). I'll copy its classification and grade only."
                if reference else f"Okay, a new {FAMILY_NAMES[family]}.")
        candidates = []
        if not reference and not chosen_row:
            candidates = _reference_candidates(ctx, conversation, message, state, u, family)
        if candidates:
            # S18-F10: "based on one of our 22 mm U-cups": show those as possible references instead of asking.
            lead += (f" These approved {FAMILY_PLURAL[family]} {'match' if _all_described(ctx, conversation, message, start, family, candidates) else 'are the nearest to'} "
                     "what you described: "
                     + ", ".join(_brief(r) for r in candidates[:3])
                     + ". Say “use the first one” (or name one) to copy its classification and grade.")
        elif not reference:
            if state.results and not chosen_row:
                # Session 28: a plan from a supplier row ("get a new one going from the supplier's row") is not asked for a reference.
                lead += " Should I use one of the products I found as the reference? Say “use the first one”, or name a code."
            elif not chosen_row:
                lead += " If it should copy classification and grade from an existing product, tell me which one."
        values = _claims_since(conversation, message, start, reference.facts if reference else None)
        only, overridden = _row_fields(new_plan.get("source"), values)
        values = {k: v for k, v in values.items() if k not in overridden and k not in _kept_from_reference(
            conversation, message, start, family, values)}
        if values:
            # Session 25: the noted values are stated, so the employee sees exactly what DataDesk will use.
            lead += " Noted from you: " + ", ".join(_value_text(k, claim["value"]) for k, (_m, claim) in values.items()
                                                    if k in LABELS) + "."
        if chosen_row:
            row_values = {k: v for k, v in chosen_row["values"].items()
                          if k in SOURCE_FIELDS and k not in values and k in required_fields(family)
                          and (only is None or k in only)}
            if row_values:
                lead += (f" Supplier part {chosen_row['values'].get('supplier', '')} in {chosen_row['name']} (row "
                         f"{chosen_row['row']}, the current version) gives "
                         + ", ".join(_value_text(k, v) for k, v in row_values.items())
                         + f"; I'll suggest {'that' if len(row_values) == 1 else 'those'} for you to verify.")
            lead += supplier_material(ctx.workspace, family, chosen_row["values"], {
                **values, **(copied_values(ctx, reference) if reference else {})})[0]
        if RELATIVE_VAGUE.search(message.text) and not re.search(r"\d\s*(?:mm|millimet\w*)?\s*(?:wider|narrower|bigger|"
                                                                 r"smaller|larger|thicker|thinner|longer|shorter)",
                                                                 message.text, re.I) and not _vague_is_answered(ctx, family, message.text, values):
            lead += " How much " + RELATIVE_VAGUE.search(message.text)[1].lower() + " should it be, in millimetres?"
        workings = {}
        if reference or chosen_row:
            preview = replace(state, planned=new_plan)
            facts, workings, _problem = _plan_preview(ctx, conversation, message, preview, family)
            same = [_label(k) for k, w in workings.items() if w[2] == "0" and reference and w[1] == reference.item.material_id]
            if same:            # Session 27: "only" was wrong as soon as the employee asked for the sizes too
                lead = lead.replace("I'll copy its classification and grade only.", "I'll copy its classification and grade, and keep its "
                                    + _join_plain([f"{k} ({facts[n]} mm)" if n.endswith("_mm") else f"{k} ({facts[n]})" for n, k in
                                                   ((n, _label(n)) for n, w in workings.items()) if k in same]) + ".")
            for key, (base, origin, delta, unit) in workings.items():
                if _label(key) in same:
                    continue
                suffix = f" {unit}" if unit else ""
                sign = "−" if delta.startswith("-") else "+"
                lead += (f" Planned {_label(key)}: {facts[key]}{suffix} " + (
                         f"(the same as {origin})." if delta == "0" else
                         f"(calculated from {base}{suffix} from {origin} {sign} {delta.lstrip('-')}{suffix})."))
        asked = {}
        pool = (candidates or state.results)[:5]
        if not reference and not chosen_row and len(pool) >= 2:
            # Session 23 (D-118): the reference question is recorded; naming one of these continues this request.
            from .followup import record
            asked = {"clarification": record("reference", message, pool, "create", "which reference")}
        return Result("create", f"{lead} What product code should the new product have?",
                      {"planned": new_plan, "results": candidates or state.results, "questions": ["material_id"],
                       "local_only": bool(workings or chosen_row),
                       **({"candidates": True} if candidates else {}), **asked})
    problem = _identity_problem(ctx, identity, reference)
    if problem:
        new_plan["material_id"] = ""
        return Result("create", problem, {"planned": new_plan, "results": state.results, "questions": ["material_id"]})
    return _propose(ctx, conversation, message, state, family, identity, reference, start, notes, chosen_row)


RELATIVE_VAGUE = re.compile(r"\b(?:a\s+(?:bit|little|touch|tad)|slightly|bit)\s+(wider|narrower|bigger|smaller|larger|"
                            r"thicker|thinner|longer|shorter)\b", re.I)


WHICH_FIELDS = {"wider": ("width", 1), "narrower": ("width", -1), "longer": ("length", 1), "shorter": ("length", -1),
                "thicker": ("thickness", 1), "thinner": ("thickness", -1), "bigger": ("nominal", 1),
                "larger": ("nominal", 1), "smaller": ("nominal", -1)}


def which_field(ctx, conversation, message, state, u):
    """"Which of those two is wider?": the recorded values of the products just compared (S18)."""
    from .intent import WHICH_FIELD
    word = WHICH_FIELD.search(message.text)[1].lower()
    stem, sign = WHICH_FIELDS[word]
    found, _missing = _resolve(ctx, u.targets[:4])
    rows = []
    for target in found:
        release = services.latest_release(Item.objects.get(pk=target["id"], workspace_id=ctx.workspace))
        if not release:
            continue
        labels = {**LABELS, **families.labels(target["family"])}
        allowed = set(services._fields(ctx.role, target["family"])) - _restricted_keys(target["family"])
        facts = {k: v for k, v in release.facts.items() if k in allowed}
        key = next((k for k in facts if k.startswith(stem) or stem in labels.get(k, "").lower()), None)
        if stem == "nominal" and key is None:
            key = next((k for k in ("bore_mm", "outer_mm", "length_mm") if k in facts), None)
        value = _number(facts.get(key)) if key else None
        if value is not None:
            rows.append((target["material_id"], value, key))
    if len(rows) < 2:
        return Result("which_field", f"I can't tell which is {word}: the products just compared don't both record that "
                                     "value. Compare them again or name the field.", {})
    label = _label(rows[0][2])
    listed = ", ".join(f"{code} {value:g} mm" for code, value, _k in rows)
    best = max(rows, key=lambda r: sign * r[1])
    if sum(1 for r in rows if r[1] == best[1]) > 1:
        return Result("which_field", f"They're the same {label}: {listed}.", {"compared": found})
    return Result("which_field", f"{best[0]} is {word}: {label} {listed}.", {"compared": found})


EXTREME_DIRECTION = {"biggest": 1, "largest": 1, "highest": 1, "greatest": 1, "most": 1, "widest": 1, "longest": 1,
                     "thickest": 1, "deepest": 1, "smallest": -1, "lowest": -1, "least": -1, "fewest": -1,
                     "narrowest": -1, "shortest": -1, "thinnest": -1}
EXTREME_IMPLIES = {"widest": "width", "narrowest": "width", "longest": "length", "shortest": "length",
                   "thickest": "thickness", "thinnest": "thickness", "deepest": "width"}
FIELD_SYNONYMS = {"od": "outer", "outside": "outer", "id": "bore", "inner": "bore", "rod": "nominal", "size": "nominal",
                  "diameter": "nominal", "quantity": "pack", "wide": "width", "long": "length", "thick": "thickness",
                  "tooth": "teeth", "height": "width"}


def _shown_values(row):
    return {**(row.get("dimensions") or {}), **(row.get("facts") or {})}


def _field_named(words, keys, family):
    """The numeric field the employee's words name among the shown products' fields ("outer diameter" -> outer_mm)."""
    labels = {**LABELS, **(families.labels(family) if family and family not in FAMILY_NAMES else {})}
    tokens = [FIELD_SYNONYMS.get(t, t) for t in re.findall(r"[a-z]+", words.lower())]
    tokens = [t for t in tokens if t not in ("the", "a", "an", "of", "one", "ones", "in", "mm", "value")]
    if not tokens:
        return None
    scored = []
    for key in keys:
        name = re.sub(r"\s*\(.*?\)", "", labels.get(key, key.replace("_", " "))).lower()
        vocabulary = set(re.findall(r"[a-z]+", name)) | set(re.findall(r"[a-z]+", key.lower()))
        if "nominal" in vocabulary or key in ("bore_mm",):
            vocabulary |= {"nominal", "bore"}
        hits = sum(1 for t in tokens if t in vocabulary or t.rstrip("s") in vocabulary)
        if hits:
            scored.append((hits, -len(vocabulary), key))
    return max(scored)[2] if scored else None


def list_extreme(ctx, conversation, message, state, u):
    """Continuation (long conversation): "which of these has the biggest outer diameter?" over the products on screen.
    The list stays as it is; ties are named; a field the shown products don't record is said plainly."""
    from .intent import ELLIPTIC_EXTREME, LIST_EXTREME
    match = LIST_EXTREME.search(message.text) or ELLIPTIC_EXTREME.match(message.text)
    rows = [r for r in (state.results or [])[:8] if r.get("material_id")]
    named_family = next((f for f in {r.get("family") for _s, listed, _c, _x in state.searches for r in listed or []}
                         if f and re.search(rf"\b{re.escape(FAMILY_PLURAL.get(f, f).split()[-1].rstrip('s'))}s?\b",
                                            message.text, re.I)), None)
    if len(rows) <= 1 or (named_family and any(r.get("family") != named_family for r in rows)):
        # Continuation: "which of the washers is the thickest?" after one washer was looked up: the most recent list
        # with several products (of the family named, if any) is the one meant.
        earlier = next((listed for _s, listed, _c, _x in state.searches if listed and len(listed) > 1 and (
            not named_family or all(r.get("family") == named_family for r in listed))), None)
        if earlier:
            rows = [r for r in earlier[:8] if r.get("material_id")]
    word = match["dir"].lower()
    sign = EXTREME_DIRECTION[word]
    family = next((r.get("family") for r in rows if r.get("family")), "")
    numeric = []
    for key in dict.fromkeys(k for r in rows for k in _shown_values(r)):
        if key in PRIVATE_COMPARE or key in ("cost", "notes"):
            continue
        if any(_number(_shown_values(r).get(key)) is not None for r in rows):
            numeric.append(key)
    labels = {**LABELS, **(families.labels(family) if family and family not in FAMILY_NAMES else {})}
    plain = lambda k: re.sub(r"\s*\(.*?\)", "", labels.get(k, k.replace("_", " "))).lower()
    key = _field_named(match["field"].strip() or EXTREME_IMPLIES.get(word, ""), numeric, family)
    if key is None and not match["field"].strip() and (state.last or {}).get("extreme_field") in numeric:
        key = state.last["extreme_field"]        # "and the shortest?" after "which is the longest?"
    keep = {"results": rows, "local_only": True}
    if key is None:
        options = _terms([plain(k) for k in numeric]) if numeric else "a recorded size"
        return Result("list_extreme", f"{word.capitalize()} in which value? The products shown record {options}.", keep)
    def exact(value):
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return None
    values = [(r, exact(_shown_values(r).get(key))) for r in rows]
    values = [(r, v) for r, v in values if v is not None and v.is_finite()]
    if not values:
        return Result("list_extreme", f"None of the products shown records the {plain(key)}.", keep)
    best = max(v for _r, v in values) if sign > 0 else min(v for _r, v in values)
    winners = [r["material_id"] for r, v in values if v == best]
    unit = " mm" if key.endswith("_mm") else (" per pack" if key == "pack" else "")
    number = format(best.normalize(), "f")
    of = f"Of the {len(rows)} shown, " if len(rows) > 1 else ""
    if len(winners) == len(values) and len(values) > 1:
        text = f"They all record the same {plain(key)}: {number}{unit}."
    elif len(winners) == 1:
        text = f"{of}{winners[0]} has the {word} {plain(key)}: {number}{unit}."
    else:
        text = f"{of}{_join_codes(winners)} share the {word} {plain(key)}: {number}{unit}."
    others = sorted({format(v.normalize(), "f") for _r, v in values if v != best}, key=Decimal, reverse=sign > 0)
    if others and len(winners) < len(values):
        text += f" The others record {', '.join(o + unit for o in others[:4])}."
    return Result("list_extreme", text, {**keep, "extreme_field": key,
                                         **({"focus": _ref(next(r for r, v in values if v == best))}
                                            if len(winners) == 1 else {})})


def correct_pair(ctx, conversation, message, state, u):
    """"I meant 54 not 52": change the value that is currently 52 to 54 (S18-F11). The new value is exactly what
    the employee typed (span-checked like any other value); nothing is applied until they apply it."""
    from .intent import CORRECTION_PAIR
    match = CORRECTION_PAIR.search(message.text)
    new, old = (match[1], match[2]) if match[1] else (match[4], match[3])
    current = {}
    if state.draft:
        current.update(services.detail(ctx.user, ctx.workspace, state.draft["id"])["facts"])
    if state.planned and not (state.draft or state.pending_create):
        current.update({k: c["value"] for k, (_m, c) in _claims_since(conversation, message,
                                                                         state.planned.get("start")).items()})
    current.update(_pending_fields(conversation, state))
    same = lambda a, b: _number(a) is not None and _number(a) == _number(b)
    fields = [k for k, v in current.items() if same(v, old)]
    family = (state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "") \
        or (state.planned or {}).get("family", "")
    if len(fields) == 1 and family in FAMILY_NAMES and (state.draft or state.pending_create):
        key = fields[0]
        stored = _store_interpreted(ctx, conversation, message, state, {key: new})
        if stored.data.get("interpreted_by"):
            unit = " mm" if key.endswith("_mm") else ""
            return Result("update", f"Got it: the {_label(key)} is now suggested as {new}{unit} instead of {old}{unit}. "
                                    "Apply it under Suggested changes when you're ready.", {})
        return stored
    if len(fields) == 1:
        key = fields[0]
        unit = " mm" if key.endswith("_mm") else ""
        return Result("clarify", f"Change the {_label(key)} from {old}{unit} to {new}{unit}? Tap to confirm.",
                      {"suggestions": [f"{_label(key).capitalize()} {new}{unit}"], "field_focus": key})
    return Result("clarify", f"Which value should be {new} instead of {old}? Say it with its name, for example "
                             f"“nominal diameter {new}”.", {})


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _inline_terms(ctx, conversation, message, start, family, wanted):
    """Classification or grade values the employee wrote without a label ("a new U-cup rod seal") that exactly
    match an approved value of this family. Offered as one-tap confirmations, never recorded silently (S18-F10)."""
    wanted = [k for k in ("classification", "grade") if k in wanted]
    if not wanted:
        return {}
    from ..catalogue import released_revisions
    texts = " ".join(conversation.messages.filter(author="employee", pk__gte=start or message.pk,
                                                  pk__lte=message.pk).values_list("text", flat=True))
    found = {}
    rows = released_revisions(ctx.workspace).filter(item__family=family)
    for key in wanted:
        values = sorted({v for v in rows.values_list(f"facts__{key}", flat=True).distinct()[:200] if v},
                        key=len, reverse=True)
        # The family's own name ("a new rod seal", "gasket") is not a classification the employee chose.
        values = [v for v in values if v.lower().rstrip("s") not in {"rod seal", "seal", "gasket", "product"}]
        hit = next((v for v in values if len(v) >= 3 and re.search(r"(?<![\w-])" + re.escape(v) + r"(?![\w-])",
                                                                    texts, re.I)), None)
        if hit:
            found[key] = hit
    return found


def _plan_conditions(ctx, conversation, message, start, family):
    """The conditions of everything said about the product being planned, read together."""
    from . import query
    words = query.lexicon(ctx.workspace).get(family)
    if words is None:
        return ()
    said = ". ".join(m.text for m in _plan_messages(conversation, message, start)) if start else message.text
    return query.read(said, words).query.conditions


def _all_described(ctx, conversation, message, start, family, rows):
    """Session 26: "match what you described" is said only when every product shown has every described value."""
    from . import query
    conditions = _plan_conditions(ctx, conversation, message, start, family)
    facts = {str(r.item_id): r.facts for r in query.rows_of(ctx.workspace, family).filter(item_id__in=[r["id"] for r in rows[:3]])}
    return all(c.holds(facts.get(str(r["id"]), {}).get(c.field)) for r in rows[:3] for c in conditions)


def _reference_candidates(ctx, conversation, message, state, u, family):
    """Approved products matching the size and words of a new-product request, as possible references."""
    from .intent import _words
    if (state.planned or {}).get("family") == family and (state.planned or {}).get("start") not in (None, message.pk):
        # Session 26: a later detail ("pack of 5") narrows what was already described; alone it listed unrelated products.
        from . import query
        conditions = _plan_conditions(ctx, conversation, message, state.planned["start"], family)
        return _keep([query.card(r, conditions) for r in query.select(ctx.workspace, query.Query((family,), conditions))[:5]]) if conditions else []
    criteria = _criteria(replace(u, intent="search", words=u.words or _words(message.text)), None, ctx)
    criteria.family = family
    criteria.approximate = True     # possible references near a new product's size, not a search for that size
    if not (criteria.near or criteria.low or criteria.high or criteria.words or criteria.exact):
        return []
    found = finder.find(ctx.user, ctx.workspace, criteria)
    if found["unmatched"] and not (criteria.near or criteria.low or criteria.high):
        return []
    return _keep(found["results"][:5])


def _identity_problem(ctx, identity, reference):
    try:
        validate_cell("material_id", identity)
    except ValueError:
        return f"“{identity}” can't be used as a product code. Use letters, numbers and dashes without spaces."
    if reference and identity.lower() == reference.item.material_id.lower():
        return (f"{identity} is the reference product. A new product needs its own code, so the reference is never "
                "changed. What code should the new product have?")
    clash = Item.objects.filter(workspace_id=ctx.workspace, material_id__iexact=identity).first()
    if clash:
        return (f"{clash.material_id} already exists in this workspace, so I won't create it again. Choose a new code, "
                "or open the existing product.")
    return ""


def _asked_copy(conversation, message, u):
    """Session 28: "copy the 63 PU93 U-cup" → (the model asks which of three) → "the 8 wide one". The plan starts at the copy request, so
    its instruction to keep the reference's sizes still holds. Only when the question listed the product now chosen."""
    from .schema import EVERYTHING_ELSE
    target = (u.targets or [{}])[0].get("material_id")
    asked = conversation.messages.filter(author="assistant", pk__lt=message.pk).order_by("-pk").first()
    if not target or asked is None or "?" not in asked.text or target not in {r.get("material_id") for r in (asked.data or {}).get("results") or []}:
        return None
    request = conversation.messages.filter(author="employee", pk__lt=asked.pk).order_by("-pk").first()
    if request is None or not EVERYTHING_ELSE.search(request.text):
        return None
    request.data = {**(request.data or {}), "carried_plan_evidence": True}
    request.save(update_fields=["data"])
    return request.pk


def _vague_is_answered(ctx, family, text, values):
    """Session 28: "just a bit narrower - 7 wide" gives the size itself; asking "how much narrower?" would contradict it."""
    from . import query as q, schema
    words = q.lexicon(ctx.workspace).get(family)
    hint = schema.GROW.get(RELATIVE_VAGUE.search(text)[1].lower(), ("", 1))[0]
    key = q._Reader("", words).field_hint(hint) if hint and words is not None else None
    return bool(key) and key in (values or {})


def _planned_relative(conversation, message, start, family_schema, absolute):
    """Keep the most recent delta for each field relative to the chosen reference."""
    from .interpretation import ops_for
    from .schema import understand

    changes = {}
    for turn in _plan_messages(conversation, message, start):
        for change in understand(turn.text, family_schema, ops_for(turn, family_schema,
                                                                    conversation.workspace_id)).relative:
            field = change["field"]
            if change.get("rest") and (field in absolute or field in changes):
                continue        # "everything else stays": never over a value or change the employee already gave
            if field and (field not in absolute or turn.pk > absolute[field][0].pk):
                changes[field] = (turn, change)
    return list(changes.values())


def _accepted_suggestion(conversation, message, identity):
    """Continuation: the employee accepted the next free code DataDesk had just suggested ("use that code"). The binding
    names both messages so the suggestion and its acceptance are re-checked when the draft is created (evidence.py)."""
    from .intent import USE_SUGGESTED_CODE
    suggested = conversation.messages.filter(author="assistant", pk__lt=message.pk).order_by("-pk").first()
    code = ((suggested.data or {}).get("suggested_code") or {}).get("code") if suggested else None
    if code != identity or not USE_SUGGESTED_CODE.search(message.text):
        return None
    return {"kind": "accepted_suggestion", "message": message.pk, "suggested_in": suggested.pk, "field": "material_id",
            "value": identity}


def _propose(ctx, conversation, message, state, family, identity, reference, start, notes, row=None):
    identity_binding = _bind(conversation, "material_id", identity, message.pk) or _accepted_suggestion(
        conversation, message, identity)
    if identity_binding is None:
        # Continuation: suggestions prepared again (a new reference, a rollover) keep an accepted suggested code's
        # binding; it is re-checked against both stored messages when the draft is created.
        earlier = conversation.proposals.filter(kind="create", value=identity).order_by("-pk").first()
        carried = ((earlier.source or {}).get("boundary") or {}).get("identity") if earlier else None
        if carried and carried.get("kind") == "accepted_suggestion" and carried.get("value") == identity:
            identity_binding = carried
    if identity_binding is None:
        return Result("create", "Please type the new product code so I can record it exactly as you wrote it.",
                      {"questions": ["material_id"]})
    route = _bind(conversation, "family", family, message.pk)
    if route is None and reference is not None:
        route = {"kind": "reference", "product": str(reference.item_id), "revision": reference.number,
                 "family": family}
    if route is None and row is not None and row.get("family") == family and family in FAMILY_NAMES:
        # Session 25 (D-140): the family is established by the confirmed supplier row the plan uses (a stated type,
        # a document named for the family, or the full size set); the apply re-check re-reads that row.
        route = {"kind": "source-family", "document": row["document"], "row": row["row"], "family": family}
    if route is None:
        return Result("create", _family_question(ctx),
                      {"planned": {"family": "", "material_id": identity, "start": start, "reference": None}})
    evidence = {"identity": identity_binding, "route": route}
    source = {}
    if reference is not None:
        evidence["reference"] = {"kind": "approved", "product": str(reference.item_id), "revision": reference.number,
                                 "family": family, "facts": copied_values(ctx, reference),
                                 "material_id": reference.item.material_id, "result": uuid4().hex}
        claim = _bind(conversation, "reference", reference.item.material_id, message.pk)
        if claim:
            evidence["reference_claim"] = claim
        else:
            evidence["reference_basis"] = "selected by employee"
            evidence["reference_choice"] = message.pk
        source = {"material_id": reference.item.material_id, "revision": reference.number}
    values = _claims_since(conversation, message, start, reference.facts if reference is not None else None)
    only, overridden = _row_fields((state.planned or {}).get("source"), values)
    values = {k: v for k, v in values.items() if k not in overridden}
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        if locked.item_id:
            return Result("create", "A draft was created in this conversation meanwhile. Reload the page.", {})
        older = conversation.proposals.filter(kind="create", status="pending")
        carried = list(conversation.proposals.filter(kind="field", status="pending", draft_proposal__in=older))
        conversation.proposals.filter(kind="field", status="pending", draft_proposal__in=older).update(status="stale")
        older.update(status="stale")
        parent = proposals.store(conversation, "create", value=identity, family=family, reference=reference,
                                 origin="reused" if reference else "supplied",
                                 source={"boundary": evidence, "plan_start": start, **source})
        imported = _store_source(ctx, conversation, family, parent, row, exclude=set(values) | (
            set(SOURCE_FIELDS) - set(only) if only else set())) if row else {}
        stored, skipped = _store_fields(ctx, conversation, family, None, parent, values)
        derived = {}
        if reference is not None or imported:
            # S18-F22: "1 mm narrower than the supplier says" starts from the suggested supplier value.
            from . import configured as configured_families
            from .schema import for_family
            schema_view = for_family(family)
            changes = _planned_relative(conversation, message, start, schema_view, values)
            derived, more = configured_families._store_relative(ctx, conversation, schema_view, None, parent, changes,
                                                                dict(stored), {}, reference)
            skipped += more
        # Changing the reference keeps the employee's other facts (re-checked against the new family).
        carried_rows = {}
        for old_field in carried:
            if (old_field.field in stored or old_field.field in imported or old_field.field in derived
                    or old_field.family != family):
                continue
            checked = proposals.check_update(ctx, family, None, {"field": old_field.field, "value": old_field.value,
                                                                 "origin": old_field.origin})
            if checked["ok"]:
                proposals.store(conversation, "field", field=old_field.field, value=old_field.value, family=family,
                                origin=old_field.origin, draft_proposal=parent, base_number=None,
                                source=old_field.source)
                stored[old_field.field] = old_field.value
                if old_field.origin == "imported":
                    carried_rows[old_field.field] = (old_field.value, old_field.source.get("document", ""),
                                                     old_field.source.get("row"))
    copied = copied_values(ctx, reference) if reference else {}
    text = f"I've prepared a new {FAMILY_NAMES[family]}, {identity}"
    if reference:
        bits = ", ".join(f"{LABELS[k]} {v}" for k, v in copied.items() if k not in stored)      # a value the employee replaced isn't copied
        text += f", based on {reference.item.material_id} (approved revision {services.revision_no(reference.item_id, reference.number)})"
        text += f". I'll copy its {bits}" if bits else ""
    text += "."
    # Continuation: values carried from a supplier row and values replaced by a calculation are not "from your messages".
    said = {k: v for k, v in stored.items() if k not in derived and k not in carried_rows}
    if said:
        text += " From your messages: " + ", ".join(_value_text(k, v) for k, v in said.items()) + "."
    for key, (value, document, row_number) in carried_rows.items():
        text += f" {_value_text(key, value)[0].upper()}{_value_text(key, value)[1:]} (from supplier document {document}, row {row_number})."
    same = [f"{LABELS[k]} ({v}{' mm' if k.endswith('_mm') else ''})" for k, (v, base) in derived.items() if base.startswith("the same as")]
    if same:
        text += f" It keeps the {_join_plain(same)}."
    for key, (value, base) in derived.items():
        if not base.startswith("the same as"):
            text += f" {LABELS[key].capitalize()} {value} mm (calculated from {base})."
        stored[key] = value
    imported = {k: v for k, v in imported.items() if k not in derived}
    if imported:
        text += (f" From {row['name']} row {row['row']}: " + ", ".join(_value_text(k, v) for k, v in imported.items())
                 + ". Supplier values still need your verification.")
    text += " Review the suggestions under Suggested changes and apply them to create the draft."
    remaining = [f for f in required_fields(family) if f not in stored and f not in copied and f not in imported]
    if remaining:
        text += f" I still need the {_terms(remaining)}."
    offers = _inline_terms(ctx, conversation, message, start, family, remaining)
    if offers:
        text += " " + " ".join(f"You described it as “{v}”: tap below to record that as the {_label(k)}."
                               for k, v in offers.items())
    material, taps = supplier_material(ctx.workspace, family, row["values"], {**stored, **copied}) if row and imported else ("", [])
    text += material
    notes += skipped
    from .. import knowledge
    hint = knowledge.code_hint(ctx.workspace, family, identity)
    if hint:
        notes.append(hint)
    return Result("create", text, {"planned": None, "proposed": [parent.pk], "results": state.results,
                                   "suggestions": [*[f"{_label(k).capitalize()} {v}" for k, v in offers.items()], *taps],
                                   "private": _private(stored) + ([imported["supplier"]] if "supplier" in imported else []),
                                   "notes": notes, "missing": remaining, "local_only": bool(derived or imported),
                                   "focus": ({"id": str(reference.item_id), "material_id": reference.item.material_id,
                                              "number": reference.number, "family": family} if reference else None)})


def _source_row(conversation, message, state, planned, family):
    """The supplier row the employee chose: by ordinal or supplier code among shown rows, or the planned one."""
    from .. import sources
    from .intent import _picked
    if getattr(state, "chosen_row", None):
        return state.chosen_row          # Session 27: the row the model named by its handle
    shown = [r for r in state.sources if not family or r.get("family") in (None, "", family)]
    picked = _picked(message.text, state.sources)
    if picked:
        return picked[0] if len(picked) == 1 and picked[0] in shown else None
    from .requests import shown_row_by_number
    numbered = shown_row_by_number(replace(state, sources=shown), message.text)
    if numbered is not None:
        return numbered
    if planned and planned.get("source"):
        plan = planned["source"]
        return next((r for r in sources.find_rows(conversation.workspace_id, limit=None)
                     if r["document"] == plan["document"] and r["row"] == plan["row"]
                     and r["family"] in ("", family)), None)
    from .requests import named_row
    direct = named_row(conversation.workspace_id, message.text, family)     # Session 26: a typed part number names its row
    if direct is not None:
        return direct
    claims = extract(message.text)["claims"]
    code = claims.get("supplier", {}).get("value")
    if not code and re.search(r"\bsupplier", message.text, re.I):
        # S18-F22: "take the supplier's RX-2028 row" names the part without the word "part".
        code = next((c["value"] for k, c in claims.items() if field_of(k) in ("mention", "reference")
                     and sources.find_rows(conversation.workspace_id, supplier=c["value"])), None)
    if code:
        rows = [r for r in sources.find_rows(conversation.workspace_id, supplier=code, limit=None)
                if r["family"] in ("", family)]
        if rows and len(sources.distinct_values(rows, SOURCE_FIELDS)) == 1:
            return rows[0]
    if re.search(r"\bsupplier", message.text, re.I):
        # Session 25 (D-140): "take the supplier's 18 mm seal as the starting point": the one current row whose
        # recorded values the employee's words name, read by the same resolver as product descriptions. Rows already
        # shown in this conversation are the pool when there are any (cycle 2, D25-05).
        rows = _described_supplier_rows(conversation.workspace_id, message.text, family or claims.get(
            "family", {}).get("value", ""))
        if shown:
            keys = {(r["document"], r["row"]) for r in shown}
            rows = [r for r in rows if (r["document"], r["row"]) in keys] or rows
        if len(rows) == 1:
            return rows[0]
    if len(shown) == 1 and THE_ROW.search(message.text):
        return shown[0]          # Session 25: "from that supplier row" with exactly one row shown
    if len(shown) > 1 and THE_ROW.search(message.text):
        # Session 20: "use the supplier row for the sizes" after two rows were listed: the one row with the same
        # nominal size as the approved reference is meant. Session 22 (C22-04): without a reference, the size the
        # employee asked the supplier about ("what does our supplier have for a 24 mm rod seal") decides.
        # Otherwise the employee is still asked to choose.
        from ..models import Revision
        size = ""
        if state.reference and state.reference.get("id"):
            release = Revision.objects.filter(item_id=state.reference["id"], number=state.reference.get("number")).first()
            size = (release.facts.get("nominal_mm") if release else None) or ""
        if not size:
            size = _asked_size(conversation, message)
        same = [r for r in shown if size and sources.same_value("nominal_mm", r["values"].get("nominal_mm", ""), size)]
        if len(same) == 1:
            return same[0]
    return None


ISSUE_QUESTION = re.compile(r"\b(?:anything|something|what(?:'s|\s+is)?)\s+(?:(?:known|recorded|reported)\s+)?(?:to\s+be\s+)?"
                            r"wrong\s+with\b|\b(?:any|open|known)\s+"
                            r"(?:issues?|problems?|data\s+issues?)\b|\b(?:issues?|problems?)\s+(?:with|on)\b|"
                            # Session 25: "anything flagged against X", "concerns logged for X", "outstanding issues",
                            # "data problems recorded for X".
                            r"\b(?:flag\w*|raised|logged|recorded|reported|known|outstanding|open)\s+(?:\w+\s+){0,2}"
                            r"(?:issues?|problems?|concerns?|errors?|faults?)\b|\b(?:issues?|problems?|concerns?|errors?)\b"
                            r".{0,25}\b(?:flagged|raised|logged|recorded|reported)\b|\b(?:anything|something)\s+"
                            r"(?:been\s+)?(?:flagged|raised|logged|reported)\b|\bflagged\s+(?:on|against|for)\b|"
                            # Session 26: "anyone reported trouble with X?", "anything I should watch out for on X?"
                            r"\b(?:trouble|complaints?|complained|faults?|defects?|grief)\b.{0,20}\b(?:with|on|about|against|for)\b|"
                            r"\b(?:worr(?:y|ied)|careful|aware|watch\s+out|look\s+out|concerned)\b.{0,30}\b(?:with|on|about|of|for)\b|"
                            r"\b(?:concerns?|worries)\b.{0,20}\b(?:recorded|raised|about|with|on|against)\b", re.I)
DEICTIC_CHANGE = re.compile(r"\b(?:change|set|make|update|correct|alter|bump|increase|decrease)\b.{0,40}\b(?:on|of|for|to)?\s*"
                            r"(?:it|this|that|this\s+one|that\s+one)\b|^\W*(?:and\s+|so\s+|but\s+)?(?:it|this|that)\s+(?:one\s+)?(?:needs?|has|should|must|wants?)\s+"
                            r"(?:to\s+)?(?:be|have)\b|\b(?:its|it'?s)\s+(?:bore|width|length|outer|"
                            r"od|nominal|thread|grade|finish|material)\b", re.I)


def _described_supplier_rows(workspace, text, family=""):
    """Current confirmed supplier rows (seals and gaskets) whose values the employee's description names."""
    from .. import sources
    from .interpretation import described, description_part
    rows = [r for r in sources.find_rows(workspace, limit=None) if not family or r["family"] in ("", family)]
    pool = [{"material_id": f"{r['document']}#{r['row']}", "facts": r["values"], "row": r} for r in rows]
    picked = described(description_part(text), pool) if pool else []
    return [p["row"] for p in picked]


def _one_size(text):
    """The one size a supplier question names: "20 mm", "for a 22 rod" or "a 47.5 rod seal" (Session 23, F23-06), or
    "one at 20" (Session 25). Empty when none or several are named."""
    sizes = {m[1] for m in re.finditer(r"(?<![\w.])(\d+(?:\.\d+)?)\s*mm\b", text, re.I)}
    if not sizes:
        sizes = {m[1] for m in re.finditer(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:rod|shaft|bore|nominal|gasket|seal)\b",
                                           text, re.I)}
    if not sizes:
        sizes = {m[1] for m in re.finditer(r"\b(?:at|around|about|for|of|size)\s+(\d+(?:\.\d+)?)\b"
                                           r"(?!\s*(?:per|pack|pcs|pieces|%))", text, re.I)}
    return next(iter(sizes)) if len(sizes) == 1 else ""


def _asked_size(conversation, message):
    """The one size the employee named in the message that asked for the supplier rows now shown."""
    for earlier in conversation.messages.filter(author="employee", pk__lt=message.pk).order_by("-pk")[:3]:
        if re.search(r"\bsupplier", earlier.text, re.I):
            return _one_size(earlier.text)
    return ""


THE_ROW = re.compile(r"\b(?:the|that|this)\s+(?:supplier(?:'s)?\s+)?(?:row|line|part|item)\b|\bthe\s+supplier(?:'s)?\s+(?:one|values|"
                     r"sizes|figures|numbers|dimensions|data|details|specs?)\b",
                     re.I)


def supplier_material(workspace, family, values, known=()):
    """Session 26 (S25-56): (sentence, [tap suggestion]) naming the material a supplier row lists for a seal or gasket.

    A supplier's material name is never imported as DataDesk's grade (the same label does not prove the same compound).
    When it is also a grade this business uses, the employee can state it with one tap; otherwise it is only named."""
    from ..catalogue import released_revisions
    value = values.get("grade", "")
    if not value or family not in FAMILY_NAMES or "grade" in known:
        return "", []
    used = released_revisions(workspace).filter(item__family=family, facts__grade=value).exists()
    if used:
        return f" The supplier lists the material as {value}; say “grade {value}” if that is the grade you want.", [f"Grade {value}"]
    return f" The supplier lists the material as {value}, which isn't a grade used in your approved {FAMILY_PLURAL[family]}.", []


def _store_source(ctx, conversation, family, parent, row, exclude=()):
    """Field proposals from one supplier row (origin: imported). Employee-typed values win."""
    stored = {}
    for key in SOURCE_FIELDS:
        value = row["values"].get(key)
        if not value or key in exclude:
            continue
        checked = proposals.check_update(ctx, family, None, {"field": key, "value": value, "origin": "imported"})
        if not checked["ok"]:
            continue
        binding = {"kind": "source", "document": row["document"], "row": row["row"], "field": key, "value": value}
        proposals.store(conversation, "field", field=key, value=value, family=family, origin="imported",
                        draft_proposal=parent, base_number=None,
                        source={"boundary": binding, "document": row["name"], "row": row["row"],
                                **({"local": True} if key in LOCAL_FIELDS else {})})
        stored[key] = value
    return stored


def _value_text(key, value):
    if key.endswith("_mm"):
        return f"{LABELS[key]} {value} mm"
    return f"{LABELS[key]} {value}"


def _private(stored):
    """Drawing and supplier values typed by the employee: shown locally, never sent for AI wording."""
    return [v for k, v in stored.items() if k in LOCAL_FIELDS]


def _store_fields(ctx, conversation, family, item, parent, values):
    """Store field proposals for claims. Returns ({field: value}, [notes])."""
    stored, notes = {}, []
    base = item.number if item else None
    for key, (source_message, claim) in values.items():
        value = claim["value"]
        if key in ("grade", "classification") and parent is not None and parent.reference_id:
            notes.append(f"The {LABELS[key]} you gave will replace the one copied from the reference once you apply it.")
        if key in LOCAL_FIELDS and key not in MANUAL[family]:
            notes.append(f"A {LABELS[key]} doesn't apply to a {FAMILY_NAMES[family]}, so I left it out.")
            continue
        checked = proposals.check_update(ctx, family, item, {"field": key, "value": value, "origin": "supplied"})
        if not checked["ok"]:
            if "already holds" not in checked["problem"]:
                notes.append(f"I couldn't suggest the {LABELS[key]}: {checked['problem']}")
            continue
        binding = {"kind": "employee", "message": source_message.pk, "field": key, "span": claim["span"],
                   "value": value}
        conversation.proposals.filter(kind="field", status="pending", field=key, draft_proposal=parent,
                                      base_number=base).update(status="stale")
        extra = {"local": True} if key in LOCAL_FIELDS else {}
        if claim.get("interpreted"):
            extra["interpreted"] = True     # Session 22: the AI matched the employee's words to this field
        proposals.store(conversation, "field", field=key, value=value, family=family, origin="supplied",
                        draft_proposal=parent, base_number=base, source={"boundary": binding, **extra})
        stored[key] = value
    return stored, notes


def update(ctx, conversation, message, state, u):
    values = {k: (message, c) for k, c in u.extraction["claims"].items() if k in FIELD_KEYS}
    notes = [n[0].upper() + n[1:] + "." for n in u.extraction["notes"]]
    unnamed = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*mm\b", message.text, re.I)
    if unnamed and u.reason == "unnamed value in a correction":
        order = ["nominal_mm", "outer_mm", "width_mm"]
        last = (state.last or {}).get("field_focus")
        if last in order:
            order.remove(last)
            order.insert(0, last)
        names = {"nominal_mm": "Nominal diameter", "outer_mm": "Outer diameter", "width_mm": "Width"}
        lead = (f"Is {unnamed[1]} mm the {names[last].lower()}? " if last in names else
                f"Which detail is {unnamed[1]} mm: nominal diameter, outer diameter or width? ")
        return Result("update", lead + "Tap the right one below, or say it with the name.",
                      {"suggestions": [f"{names[k]} {unnamed[1]} mm" for k in order], "field_focus": last})
    if state.planned and not state.pending_create and not state.draft:
        # Still planning: remember the values; they are proposed once the code is known.
        return _create(ctx, conversation, message, state, u)
    if not values:
        assisted = _builtin_assist(ctx, conversation, message, state)
        if assisted is not None:
            return assisted

        return Result("update", "I didn't find a value I could use. Name the dimension and give it in millimetres, "
                                "for example “width 4.5 mm”." + (" " + " ".join(notes) if notes else ""), {})
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        item = services._lock(ctx.workspace, locked.item_id) if locked.item_id else None
        if state.draft and (item is None or item.number != state.draft["number"]):
            return Result("update", "The draft changed while I was working. Reload the page and try again.", {})
        parent = None if item else state.pending_create
        if item is None and parent is None:
            return Result("update", "There's no product in progress. Start a new product first.", {})
        family = item.family if item else parent.family
        if family not in FAMILY_NAMES:
            # Session 26 (S26-06): a product of a configured family is only ever changed by its own step (configured.update).
            return Result("update", f"I couldn't use that for the {_family_name(family)}. Say the detail with its name, or ask what is still needed.",
                          {"local_only": True})
        replaced = set(conversation.proposals.filter(kind="field", status="pending", draft_proposal=parent,
                                                     base_number=item.number if item else None,
                                                     field__in=list(values)).values_list("field", flat=True))
        stored, skipped = _store_fields(ctx, conversation, family, item, parent, values)
    if not stored:
        return Result("update", " ".join(skipped + notes) or "Those values are already in the draft.", {"notes": []})
    changes = ", ".join(_value_text(k, v) for k, v in stored.items())
    text = f"Updated suggestion: {changes}." if replaced & stored.keys() else f"Suggested: {changes}."
    if replaced & stored.keys():
        text += " It replaces the earlier value, which won't be applied."
    text += " Apply it under Suggested changes when you're ready."
    info = outstanding(ctx, conversation, load_state(conversation))
    if info and info["needed"]:
        text += f" Still needed: {_terms(info['needed'])}."
    return Result("update", text, {"notes": skipped + notes, "missing": info["needed"] if info else [],
                                   "private": _private(stored), "field_focus": list(stored)[-1]})


def _builtin_assist(ctx, conversation, message, state):
    """Seals and gaskets: relative changes ("2 mm wider") computed from a known current value, and
    exact unit conversions offered (not applied) for values given in cm, m or inches."""
    from . import configured as configured_families
    from .schema import for_family, understand as read
    family = state.draft["family"] if state.draft else (state.pending_create.family if state.pending_create else "")
    if family not in FAMILY_NAMES:
        return None
    s = for_family(family)
    from .interpretation import ops_for
    understood = read(message.text, s, ops_for(message, s, ctx.workspace))
    offers = [f"{s.field(k).name} {c['converted']['raw']} {c['converted']['unit']} is exactly {c['value']} mm"
              for k, c in understood.claims.items() if c.get("converted")]
    if offers and not understood.relative:
        first = next(k for k, c in understood.claims.items() if c.get("converted"))
        return Result("update", "I didn't use it yet: " + "; ".join(offers) + ". If that's right, tap the "
                      "suggestion below. Check that the product isn't an imperial-size part before converting.",
                      {"field_focus": first, "local_only": True,
                       "suggestions": [f"{LABELS[first].capitalize()} {understood.claims[first]['value']} mm"]})
    if not understood.relative:
        return None
    asks = configured_families._questions(s, understood)
    with transaction.atomic():
        locked = Conversation.objects.select_for_update().get(pk=conversation.pk)
        item = services._lock(ctx.workspace, locked.item_id) if locked.item_id else None
        parent = None if item else state.pending_create
        if item is None and parent is None:
            return None
        reference = item.reference if item is not None else (parent.reference if parent.reference_id else None)
        derived, problems = configured_families._store_relative(
            ctx, conversation, s, item, parent, [(message, r) for r in understood.relative], {}, {}, reference,
            correction=bool(re.search(r"\b(?:meant|instead|actually)\b", message.text, re.I)))
    parts = [f"Suggested: {LABELS[k]} {v} mm ({base})." if base.startswith("the same as") else
             f"Suggested: {LABELS[k]} {v} mm (calculated from {base})." for k, (v, base) in derived.items()]
    if derived:
        parts.append("Apply it under Suggested changes when you're ready.")
    return Result("update", " ".join(parts + problems + asks) or "I couldn't work out that change. Give the exact value.",
                  {"local_only": True})


# --------------------------------------------------------------------------------------------
# Session 09: restricted questions, provenance, conflicts, duplicates, unit retraction, batches


def restricted(ctx, conversation, message, state, u):
    text = ("Costs, supplier prices and margins are restricted information. I don't show, search or compare them in "
            "the assistant, and they are never sent to AI.")
    if "view_restricted" in services.caps_of(ctx.role):
        text += " You have permission to see internal cost on the product record page."
    else:
        text += " Ask someone with permission to view restricted information."
    return Result("restricted", text, {})


def _sources_of(ctx, conversation, state):
    """Plain-language provenance for every value in the product in progress."""
    lines = []
    if state.draft:
        view = services.detail(ctx.user, ctx.workspace, state.draft["id"])
        for key, label in view["evidence"].items():
            value = view["facts"].get(key, "")
            restricted = key in ("notes", "cost") or (state.draft["family"] not in FAMILY_NAMES and key in
                                                      _restricted_keys(state.draft["family"]))
            if value and not restricted and (key in LABELS or state.draft["family"] not in FAMILY_NAMES):
                lines.append(f"{_label(key).capitalize()} {value}: {label}")
    create = state.pending_create
    if create and create.reference_id:
        ref = create.reference
        # Continuation (long fastener conversation): a reference value the employee replaced (length 75 instead of
        # the reference's 35), or a dependent value that is not copied because of a change (D-75), is not "copied".
        replaced = set(conversation.proposals.filter(kind="field", status="pending", draft_proposal=create)
                       .values_list("field", flat=True))
        withheld = families.dependents(create.family, replaced) if create.family not in FAMILY_NAMES else set()
        for key, value in copied_values(ctx, ref).items():
            if key in replaced or key in withheld:
                continue
            lines.append(f"{_label(key).capitalize()} {value}: copied from {ref.item.material_id} "
                         f"(approved revision {services.revision_no(ref.item_id, ref.number)})")
    query = conversation.proposals.filter(kind="field", status="pending")
    for p in query.order_by("pk"):
        if p.field in {"notes", "cost"} or p.field in _restricted_keys(p.family):
            continue
        if p.origin == "imported":
            origin = f"supplier document {p.source.get('document', '')}, row {p.source.get('row')}"
        elif p.origin == "reused":
            origin = (f"{p.source.get('material_id')} (approved revision "
                      f"{services.revision_no_for_code(ctx.workspace, p.source.get('material_id'), p.source.get('revision'))})")
        elif p.source.get("boundary", {}).get("kind") == "interpreted":
            origin = "your message (the field was identified by AI; check it)"
        elif p.source.get("kept_from"):
            origin = f"{p.source['kept_from']}, kept from the reference at your request"
        elif p.source.get("relative"):
            origin = f"your message, calculated as {p.source['relative']}"
        elif p.source.get("converted"):
            origin = f"your message, converted from {p.source['converted']}"
        else:
            origin = "your message"
        lines.append(f"{_label(p.field).capitalize()} {p.value}: suggested from {origin}")
    return lines


PRIVATE_COMPARE = ("notes", "cost", "drawing", "drawing_rev", "supplier", "supplier_code", "alt_names")   # drawing_rev: Session 28


def plain_differences(comparison):
    """Plain-English sentences for the recorded differences between two compared products (Session 16)."""
    names = comparison.get("products", [])
    if len(names) < 2:
        return []
    a, b = names[0], names[1]
    sentences = []
    for row in comparison.get("rows", []):
        if row["verdict"] != "differs" or row["field"] in PRIVATE_COMPARE or len(row["values"]) < 2:
            continue
        va, vb = row["values"][0], row["values"][1]
        label = row["label"].lower()
        if row["field"].endswith("_mm") and va.endswith(" mm") and vb.endswith(" mm"):
            try:
                x, y = Decimal(va[:-3]), Decimal(vb[:-3])
            except InvalidOperation:
                x = y = None
            if x is not None and y is not None and x != y:
                gap = format(abs(x - y).normalize(), "f")
                word = {"width_mm": ("wider", "narrower"), "nominal_mm": ("larger", "smaller"),
                        "outer_mm": ("larger", "smaller")}.get(row["field"], ("bigger", "smaller"))
                bigger, smaller = (a, b) if x > y else (b, a)
                sentences.append(f"{bigger} is {gap} mm {word[0]} in {label} ({max(x, y).normalize():f} mm vs "
                                 f"{min(x, y).normalize():f} mm)")
                continue
        sentences.append(f"{a} has {label} {va}, while {b} has {vb}")
    return sentences


def _record_provenance(ctx, target):
    """Where an approved product's displayed information comes from: its released record and evidence labels."""
    records = services.eligible_revisions().filter(item_id=target["id"], item__workspace_id=ctx.workspace)
    if target.get("number") is not None:
        records = records.filter(number=target["number"])
    release = records.select_related("item__reference__item", "approval__reviewer").order_by("-number").first()
    if release is None:
        return f"I couldn't verify an approved source for {target['material_id']} in this workspace."
    approval = release.approval
    family = release.item.family
    reference = release.item.reference
    names = {str(reference.item_id): reference.item.material_id} if reference else {}
    groups = {}
    allowed = set(services._fields(ctx.role, family)) - _restricted_keys(family) - {
        *LOCAL_FIELDS, "cost", "notes", "supplier_code"}
    for key, evidence in release.evidence.items():
        if key in allowed:
            groups.setdefault(services._source_label(evidence, names, {}), []).append(_label(key))
    how = "; ".join(f"{', '.join(fields)}: {label.lower()}" for label, fields in groups.items())
    text = (f"The details I showed for {release.item.material_id} come from its approved record in this workspace, "
            f"revision {services.revision_no(release.item_id, release.number)}, approved by {approval.reviewer.get_username()} on {approval.created:%d %B %Y}.")
    if how:
        text += f" How each value was recorded: {how}."
    text += " Search results and comparisons only ever use approved records like this one."
    return text


def provenance(ctx, conversation, message, state, u):
    lines = _sources_of(ctx, conversation, state)
    named = [t for t in u.targets if t.get("material_id")] or [
        {"material_id": c["value"]} for k, c in u.extraction["claims"].items()
        if field_of(k) in ("mention", "reference", "material_id")]
    viewed = (state.last or {}).get("intent") in ("lookup", "search", "closest", "compare", "resume") and \
        u.reason != "changes in progress"      # "what changed in the plan?" is about the product in progress
    target = None
    compared = [r for r in state.compared if r.get("id")]
    # Continuation (canary sweep): "where did those values come from?" while a product is in progress asks about that
    # product's values; a comparison made several turns earlier no longer claims "those". Straight after a comparison,
    # or when nothing is in progress, the comparison is still meant.
    after_compare = (state.last or {}).get("intent") in ("compare", "which_field") or (re.search(
        r"\b(?:those|these|both|each|them|the\s+two|comparison|compared)\b", message.text, re.I) and (
        not lines or re.search(r"\b(?:both|the\s+two|comparison|compared)\b", message.text, re.I)))
    if len(named) <= 1 and len(compared) >= 2 and after_compare and (
            not named or any(n.get("material_id") == r.get("material_id") for n in named for r in compared)):
        # Session 19.2 (X191-02): "where did those figures come from" after a comparison traces every compared
        # product to its own approved revision; a list-level answer left the employee without the revisions.
        tail = " Search results and comparisons only ever use approved records like this one."
        lines = [_record_provenance(ctx, row).replace(tail, "") for row in compared[:4]]
        return Result("provenance", " ".join(lines) + " The comparison used only these approved records.",
                      {"local_only": True})
    if named:
        found, _ = _resolve(ctx, named[:1])
        target = {**found[0], "number": named[0].get("number")} if found else None
    elif viewed and len(state.results) > 1 and not state.focus:
        return Result("provenance", "These results come from approved catalogue revisions in this workspace. "
                      "Each product card shows its revision. Name a product or its position and I can trace "
                      "its individual values.", {"local_only": True})
    elif (viewed or (not lines and not (state.planned and state.planned.get("family")))) and (
            state.focus or len(state.results) == 1):
        # Continuation: while a product is planned, "where did the length come from?" is about the plan, not about a
        # product looked at several turns earlier.
        target = state.focus or state.results[0]
    if target and target.get("id") and (not lines or named or viewed):
        return Result("provenance", _record_provenance(ctx, target), {"focus": _ref(target), "local_only": True})
    if not lines and state.planned:
        # Session 25 (cycle 4, E25-06): a plan without a code still has sources: what it copies from the approved
        # reference (that exact revision) and what the employee said. They are stated, not deferred.
        planned = state.planned
        family = planned.get("family", "")
        parts = []
        reference = planned.get("reference") or {}
        copied, release = {}, None
        preview, workings = {}, {}
        if family:
            preview, workings, _problem = _plan_preview(ctx, conversation, message, state, family)
        if reference.get("id") and family:
            release, _problem = _approved_reference(ctx, reference, family)
            if release is not None:
                # Session 25 (long conversation): a value the employee changed ("C3 clearance") is the employee's,
                # never attributed to the reference's own value (CN).
                copied = {k: v for k, v in copied_values(ctx, release).items()
                          if str(preview.get(k, v)) == str(v)}
                if family not in FAMILY_NAMES:
                    left_out = [k for k in copied if k not in preview]
                    copied = {k: v for k, v in copied.items() if k in preview}
                    named = [k for k in left_out if any(re.search(rf"\b{re.escape(w)}\b", message.text, re.I) for w in _label(k).lower().split() if len(w) > 4)]
                    if named:
                        # Session 27.1: "why's the strength empty?" was answered as if the steel strength had been copied.
                        from .. import families
                        basis = [_label(b) for b in families.dependencies(family).get(named[0], ()) if str(preview.get(b)) != str(release.facts.get(b))]
                        return Result("provenance", f"The {_label(named[0])} isn't copied from {release.item.material_id}: it depends on the {_join_plain(basis) if basis else 'values'} "
                                                    "you changed, so the old value may be wrong. Give the new one and it joins the plan.", {"local_only": True, "aside": True})
        spec_of = None
        if family and family not in FAMILY_NAMES:
            from .configured import _value_text as configured_value_text
            from .schema import for_family
            spec_of = for_family(family)
        text_of = lambda k, v: (_value_text(k, v) if k in LABELS else configured_value_text(spec_of, k, v)
                                if spec_of is not None else f"{_label(k)} {v}")
        said = {k: v for k, v in preview.items() if k not in copied}
        # Continuation (long conversation): a calculated value or one from the chosen supplier row is not "from your
        # messages"; each is attributed to its real source.
        typed_claims = _claims_since(conversation, message, planned.get("start") or message.pk,
                                     release.facts if release is not None else None) if family in FAMILY_NAMES else {}
        typed = (set(typed_claims) - _row_fields(planned.get("source"), typed_claims)[1]) if family in FAMILY_NAMES \
            else set(said)
        calculated = {k: said[k] for k in workings if k in said and str(workings[k][2]) != "0"}
        kept_ref = {k: said[k] for k in workings if k in said and str(workings[k][2]) == "0"}
        from_row = {k: v for k, v in said.items() if k not in typed and k not in calculated and planned.get("source")}
        said = {k: v for k, v in said.items() if k not in calculated and k not in from_row and k not in kept_ref}
        vague = {"class", "type", "size", "diameter", "bearing", "seal", "product", "number", "code", "grade"}
        asked = [k for k in [*copied, *said, *calculated, *from_row, *kept_ref] if any(
            re.search(rf"\b{re.escape(w)}\b", message.text, re.I)
            for w in _label(k).lower().split() if len(w) >= 3 and w not in vague)]
        if not asked and u.reason == "field of the plan":
            # The asked field is not in the plan yet: say so plainly (and what it would come from).
            names = ([(f.key, f.name) for f in spec_of.fields] if spec_of is not None else
                     [(k, LABELS[k]) for k in LABELS])
            wanted = next((name for key, name in names if any(
                re.search(rf"\b{re.escape(w)}\b", message.text, re.I)
                for w in name.lower().split() if len(w) >= 3 and w not in vague)), None)
            if wanted:
                parts.append(f"The plan has no {wanted} yet: it isn't on the reference and you haven't given it"
                             if reference.get("id") else f"The plan has no {wanted} yet: there is no reference and "
                             "you haven't given it")
                parts[-1] += ". Tell me the value, or name a reference product or supplier row that has it."
        everything = {**copied, **said, **calculated, **from_row, **kept_ref}
        if asked:
            k = asked[0]
            row_name = (planned.get("source") or {}).get("name", "")
            source_text = (f"copied from {release.item.material_id} (approved revision {services.revision_no(release.item_id, release.number)})"
                           if k in copied else f"from supplier document {row_name}, row "
                           f"{planned['source'].get('row')}" if k in from_row else "from your message")
            if k in workings and str(workings[k][2]) == "0":
                source_text = f"the same as {workings[k][1]}'s value (kept from the reference at your request)"
            elif k in workings:
                base, origin, delta, unit = workings[k]
                unit = " mm" if unit == "mm" else ""
                sign = "-" if str(delta).startswith("-") else "+"
                source_text = (f"calculated from {origin}'s {base}{unit} {sign} {str(delta).lstrip('-+')}{unit} "
                               "(your change)" if origin not in ("your message", "the supplier row") else
                               f"calculated from {base}{unit} ({origin}) {sign} {str(delta).lstrip('-+')}{unit}")
            parts.append(f"{text_of(k, everything[k])[0].upper()}{text_of(k, everything[k])[1:]}: {source_text}.")
        if parts and u.reason == "field of the plan":
            return Result("provenance", parts[0] + " Nothing is saved yet; every value is verified before review.",
                          {"local_only": True})
        if copied:
            parts.append(f"From {release.item.material_id} (approved revision {services.revision_no(release.item_id, release.number)}): "
                         + ", ".join(text_of(k, v) for k, v in copied.items()) + ".")
        if said:
            parts.append("From your messages: " + ", ".join(text_of(k, v) for k, v in said.items()) + ".")
        if calculated:
            parts.append("Calculated from your changes: " + ", ".join(text_of(k, v) for k, v in calculated.items()) + ".")
        if kept_ref and release is not None:
            parts.append(f"Kept from {release.item.material_id} at your request: "
                         + ", ".join(text_of(k, v) for k, v in kept_ref.items()) + ".")
        if from_row:
            parts.append(f"From supplier document {planned['source'].get('name', '')}, row {planned['source'].get('row')}: "
                         + ", ".join(text_of(k, v) for k, v in from_row.items()) + ".")
        if re.search(r"\b(?:is|are|has|have)\b.*\bverified\b|\bverified\s*(?:yet)?\s*\?", message.text, re.I):
            # Continuation: "is the width verified yet?" while planning gets the direct answer first.
            parts.insert(0, "Not yet: nothing is verified while the product is only planned. Once the draft exists, you "
                            "verify each value on the product page before submitting it.")
        if parts:
            return Result("provenance", " ".join(parts) + " Nothing is saved yet; once you give the product code, each "
                          "prepared suggestion keeps its source, and every value is verified before review.",
                          {"local_only": True})
        return Result("provenance", "Nothing has been suggested yet. Values you've given are noted from your own "
                                    "messages; once you give the product code, each suggestion shows exactly which "
                                    "message or approved record it came from.", {})
    if not lines:
        return Result("provenance", "There's no product in progress, so there are no values to trace yet. Search "
                                    "results come from approved records; each card shows its approved revision.", {})
    vocabulary = {"grade", "classification", "width", "outer", "nominal", "pack", "supplier", "drawing"}
    family = (state.draft or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    if family and family not in FAMILY_NAMES:
        from .schema import for_family
        found = for_family(family)
        vocabulary |= {f.name.split()[0] for f in found.fields} if found else set()
    words = [w for w in vocabulary if w in message.text.lower()]
    focused = [line for line in lines if any(w in line.lower() for w in words)] or lines
    lead = ""
    if re.search(r"\b(?:is|are|has|have)\b.*\bverified\b|\bverified\s*\?", message.text, re.I):
        # Session 25 (long conversation): "is the width verified?" gets a direct answer first.
        if state.draft:
            item = Item.objects.get(pk=state.draft["id"], workspace_id=ctx.workspace)
            head = item.revisions.get(number=item.number)
            lead = ("Yes: the draft's technical values were verified by an employee. " if head.verified else
                    "Not yet: the draft's technical values are verified on the product page (the verification tick) "
                    "before it is submitted. ")
        else:
            lead = ("Not yet: these are suggestions. Nothing is verified until the draft exists and you verify its "
                    "values on the product page. ")
    # Continuation review: the sources name supplier documents and rows, drawing and supplier values and evidence
    # labels, which never leave DataDesk whatever the sharing policy (D-62 boundary). The answer is shown in
    # DataDesk's own words; the model is told only that DataDesk answered.
    return Result("provenance", lead + "Where the values come from: " + "; ".join(focused) + ".",
                  {"provenance": lines, "local_only": True})


def _listed_rows_disagree(ctx, message, state):
    """Continuation (long seals conversation): "the two rows disagree on the outer - which one matches our reference?"
    compares the supplier rows DataDesk listed, on the field named, with the reference's recorded value. Supplier
    values are evidence to check; matching the reference never makes a row correct for the new product."""
    rows = [r for r in (state.sources or [])[:5] if r.get("values")]
    if len(rows) < 2:
        return None
    named = _named_row_fields(message.text) or [k for k in ("outer_mm", "width_mm", "nominal_mm", "pack")
                                                  if len({r["values"].get(k) for r in rows} - {None, ""}) > 1]
    if not named:
        return None
    key = named[0]
    reference = (state.planned or {}).get("reference") or state.reference or {}
    recorded = None
    if reference.get("id"):
        release = services.latest_release(Item.objects.get(pk=reference["id"], workspace_id=ctx.workspace))
        recorded = release.facts.get(key) if release else None
    unit = " mm" if key.endswith("_mm") else ""
    said = "; ".join(f"{r['values'].get('supplier') or 'row ' + str(r['row'])} ({r['name']} row {r['row']}) says "
                     f"{r['values'].get(key) or 'nothing'}{unit if r['values'].get(key) else ''}" for r in rows)
    text = f"The listed supplier rows give the {LABELS.get(key, key)} as: {said}."
    if recorded:
        same = [r['values'].get('supplier') or f"row {r['row']}" for r in rows
                if r["values"].get(key) and sources_same(key, r["values"][key], recorded)]
        text += (f" {reference.get('material_id')} (the reference) records {recorded}{unit}"
                 + (f", which {_join_codes(same)} {'matches' if len(same) == 1 else 'match'}." if same else
                    "; none of the rows matches it."))
    text += (" Matching the reference doesn't make a row right for the new product: confirm the value from the drawing "
             "or the supplier, then choose the row (say “use the first supplier row for the outer diameter”).")
    return Result("conflict", text, {"sources": rows, "local_only": True,
                                     "private": [r["values"].get("supplier", "") for r in rows]})


def conflict(ctx, conversation, message, state, u):
    """Compare employee-typed values, supplier rows and the approved reference, field by field."""
    listed = _listed_rows_disagree(ctx, message, state) if re.search(
        r"\b(?:rows?|lines?|supplier|sheet)\b", message.text, re.I) else None
    if listed is not None:
        return listed
    sources_by_field = {}
    for p in conversation.proposals.filter(kind="field").exclude(status="rejected").order_by("pk"):
        if p.origin == "imported":
            who = f"supplier document {p.source.get('document', '')} row {p.source.get('row')}"
        else:
            who = "your message"
        sources_by_field.setdefault(p.field, {})[who] = p.value
    reference = state.pending_create.reference if state.pending_create and state.pending_create.reference_id else None
    if state.draft and not reference:
        item = Item.objects.get(pk=state.draft["id"])
        reference = item.reference
    if reference:
        for key, value in reference.facts.items():
            if key in SOURCE_FIELDS and key != "supplier" and value:
                sources_by_field.setdefault(key, {})[
                    f"approved record {reference.item.material_id} (revision {services.revision_no(reference.item_id, reference.number)})"] = value
    differing = {k: v for k, v in sources_by_field.items() if len(set(v.values())) > 1}
    if not differing:
        return Result("conflict", "I don't see conflicting values between your messages, supplier documents and the "
                                  "approved reference for this product.", {})
    parts = [f"{LABELS.get(k, k)}: " + ", ".join(f"{who} says {v}" for who, v in values.items())
             for k, values in differing.items()]
    text = ("These sources disagree. " + "; ".join(parts) + ". The approved record describes a different, existing "
            "product, so its dimensions are never copied. Use the value you can confirm for the new product (usually "
            "the current supplier document or the drawing), apply only that suggestion, and verify it.")
    return Result("conflict", text, {"conflicts": {k: v for k, v in differing.items()}})


def _described_values(ctx, text, u):
    """(family, {field: value}) the employee states for a product in words, or ("", {})."""
    from . import schema
    specs = schema.configured(ctx.workspace)
    family, _span = schema.detect_family(text, specs)
    if family:
        spec = next(b for b in specs if b.key == family)
        claims = schema.understand(text, spec).claims
        return family, {k: c["value"] for k, c in claims.items() if not c.get("conflict")
                        and (spec.field(k) is not None and spec.field(k).access == "public")}
    claims = (u.extraction or {}).get("claims", {}) if u else {}
    family = (claims.get("family") or {}).get("value", "")
    if family not in FAMILY_NAMES:
        return "", {}
    return family, {k: c["value"] for k, c in claims.items()
                    if k in ("nominal_mm", "outer_mm", "width_mm", "pack", "grade", "classification")}


def duplicates(ctx, conversation, message, state, u):
    from ..catalogue import similar
    facts, family, exclude = {}, None, None
    if state.draft:
        view = services.detail(ctx.user, ctx.workspace, state.draft["id"])
        facts, family, exclude = dict(view["facts"]), state.draft["family"], state.draft["id"]
    elif state.pending_create:
        create = state.pending_create
        family = create.family
        facts = copied_values(ctx, create.reference) if create.reference_id else {}
        facts.update(_pending_fields(conversation, state))
    elif u.targets:
        found, _missing = _resolve(ctx, u.targets)
        if found:
            item = Item.objects.get(pk=found[0]["id"])
            facts, family, exclude = dict(item.revisions.get(number=item.number).facts), item.family, item.pk
    elif state.planned and state.planned.get("family"):
        # Session 21: a plan without a code is checked with its reference's recorded technical values plus the
        # employee's own values and changes; the reference itself is not reported as a duplicate.
        family = state.planned["family"]
        reference = state.reference or {}
        if reference.get("id"):
            release, _problem = _approved_reference(ctx, reference, family)
            if release:
                facts = {k: v for k, v in release.facts.items() if k not in PRIVATE_COMPARE}
                exclude = reference["id"]
        facts.update(_plan_preview(ctx, conversation, message, state, family)[0])
    if not family:
        # Session 25 (F24-20): "we're making an M8 x 20 black oxide 4.6 steel bolt - do we already stock that?" names
        # the product by its values. DataDesk reads them exactly (the family's own schema, or the seal and gasket
        # extraction) and checks the approved catalogue; nothing is planned.
        family, facts = _described_values(ctx, message.text, u)
    if not family:
        return Result("duplicates", "Which product should I check? Start a new product or name a product code.", {})
    rows = similar(ctx.user, ctx.workspace, family, facts, exclude=exclude, limit=5)
    exact = [r for r in rows if r["duplicate"]]
    exact += [r for r in rows if not r["duplicate"] and not r["differences"] and len(r["matches"]) >= 3]
    close = [r for r in rows if r not in exact and len(r["differences"]) == 1 and r["matches"]]
    # Session 25 (long conversation): sizes that identify a product must be known before anything is called a duplicate.
    from ..catalogue import TECHNICAL
    key_sizes = [k for k in (TECHNICAL.get(family) or ()) if k.endswith("_mm")] if family in FAMILY_NAMES else []
    unknown = [k for k in key_sizes if facts.get(k) in (None, "", "?")]
    if exact and unknown:
        known = [LABELS.get(k, k) for k, v in facts.items() if v not in (None, "", "?") and k in LABELS]
        return Result("duplicates", f"I can't check for a duplicate yet: the {_terms(unknown)} "
                      f"{'is' if len(unknown) == 1 else 'are'} still unknown. {len(exact)} approved products share "
                      f"what is known so far ({', '.join(known) or 'nothing yet'}), which says little on its own. Give "
                      "the missing sizes and ask again.", {"local_only": True})
    if exact:
        text = ("Possibly already in the catalogue: " + ", ".join(f"{r['material_id']} (approved revision {services.revision_no(r.get('id'), r['number'])})"
                                                                   for r in exact)
                + (" match" if len(exact) > 1 else " matches") + " every technical value known so far. Check "
                + ("them" if len(exact) > 1 else "it") + " before creating a new code.")
    elif close:
        text = ("No exact duplicate. Close, each differing in one value: " + ", ".join(
            f"{r['material_id']} ({_differences_text(family, r) or 'no recorded difference'})" for r in close[:3]) + ".")
    else:
        text = "I didn't find an approved product with the same recorded values."
    if state.planned and not (state.draft or state.pending_create) and (state.reference or {}).get("material_id"):
        text = f"Checked the plan ({state.reference['material_id']}'s recorded values with your changes). " + text
    known = [k for k in facts if re.search(r"_mm$|^pack$|^teeth$|^thread$", k) and facts.get(k)]
    if len(known) < 2:
        text += " Only a few values are known so far, so this check is not conclusive."
    data = {"duplicates": [r["material_id"] for r in exact]}
    if close and not exact:
        data.update(_difference_disclosure(ctx, family, close[:3]))
    return Result("duplicates", text, data)


def _difference_disclosure(ctx, family, rows):
    """Session 25 (review C): the close-duplicate wording names each candidate's differing value for the employee.
    Those values must not widen what an AI provider receives: a configured family's reply stays in DataDesk's words
    (D-76), and a grade or classification the owner does not share is redacted from any model-facing summary."""
    named = [(key, (r.get("different_values") or {}).get(key)) for r in rows for key in r.get("differences") or ()]
    named = [(key, str(value)) for key, value in named if value not in (None, "", "?")]
    if not named:
        return {}
    if family not in FAMILY_NAMES:
        return {"local_only": True, "private": sorted({value for _key, value in named})}
    from .. import policy
    share = policy.ai_share(ctx.workspace)
    private = sorted({value for key, value in named if key in ("grade", "classification") and key not in share})
    return {"private": private} if private else {}


def retract(ctx, conversation, message, state, u):
    """The employee says a value was not in millimetres: withdraw it, never convert it."""
    previous = conversation.messages.filter(author="employee", pk__lt=message.pk).order_by("-pk").first()
    fields = []
    if previous:
        claimed = extract(previous.text)["claims"]
        fields = [k for k in claimed if k in DIMENSIONS]
    query = conversation.proposals.filter(kind="field", status="pending", field__in=fields or list(DIMENSIONS))
    if not fields:
        query = query.none()
    withdrawn = list(query.values_list("field", flat=True))
    query.update(status="stale")
    if withdrawn:
        text = (f"Understood. I've withdrawn the {_terms(withdrawn)} suggestion. I don't convert units, so please give "
                f"the {_terms(withdrawn)} in millimetres, exactly as it appears on the drawing or datasheet.")
    else:
        text = ("I don't convert units. Tell me which value it was and give it in millimetres, exactly as it appears on "
                "the drawing or datasheet.")
    return Result("retract", text, {"missing": withdrawn})


def batch(ctx, conversation, message, state, u):
    from .. import sources
    rows = state.sources or sources.find_rows(ctx.workspace, limit=5)
    rows = rows[:5]
    if not rows:
        return Result("batch", "There are no confirmed supplier rows yet. Import a supplier document first.", {})
    sold = {}
    for row in rows:
        code = row["values"].get("supplier", "")
        hit = Item.objects.filter(workspace_id=ctx.workspace, revisions__facts__supplier=code).values_list(
            "material_id", flat=True).first() if code else None
        if hit:
            sold[code] = hit
    lines = [f"{r['values'].get('supplier', 'row ' + str(r['row']))}"
             + (f" (already used by {sold[r['values']['supplier']]})" if r["values"].get("supplier") in sold else "")
             for r in rows]
    text = ("I prepare one new product at a time, so each one gets its own new code and is checked separately; nothing "
            "existing is changed. The rows: " + "; ".join(lines) + ". Say for example “create a new gasket from the first "
            "supplier row, call it …” for each one.")
    return Result("batch", text, {"sources": rows, "private": [r["values"].get("supplier", "") for r in rows]})


def choose_reference(ctx, conversation, message, state, u):
    """Session 21: several shown products fit the employee's description; ask which one, with tap choices."""
    codes = [t["material_id"] for t in u.targets]
    text = (f"{len(codes)} products fit that description: {', '.join(codes[:-1])} and {codes[-1]}. Which one should be "
            "the reference? Their recorded values are on the cards below.")
    from .interpretation import EXTREME, EXTREME_WORDS, _row_values, description_part
    extreme = EXTREME.search(description_part(message.text))
    if extreme and (extreme[1].lower().endswith("est") or len(codes) == 2) and not re.search(r"\d\s*(?:mm)?\s*" + extreme[1], message.text, re.I):
        # Session 25 (D-139): a genuine tie on "the narrowest/longest one" says what they share, then asks.
        keys = EXTREME_WORDS[extreme[1].lower()][0]
        for key in keys:
            values = {_row_values(t).get(key) for t in u.targets}
            if len(values) == 1 and None not in values:
                name = LABELS.get(key) or _label(key)
                text = (f"{_join_codes(codes)} are equally {extreme[1].lower()} ({name} {values.pop()} mm). Which one "
                        "should be the reference?")
                break
    from .followup import record
    family = next((t.get("family") for t in u.targets if t.get("family")), "")
    kept_plan = {}
    if family and not (state.planned or state.pending_create or state.draft):
        # Continuation (long bearings conversation): no plan is started while DataDesk asks which product is the
        # reference (never a guess, Session 21), but where the request began is remembered, so the change in it ("but
        # with C3 clearance") survives when the very next message names a reference ("actually use the open one").
        kept_plan = {"kept_plan": {"family": family, "start": message.pk}}
    return Result("clarify", text, {"results": u.targets, "suggestions": [f"Use {c} as the reference" for c in codes[:3]],
                                    "local_only": True, **kept_plan,
                                    # Session 23 (D-118): the answer continues this request with the chosen product.
                                    "clarification": record("reference", message, u.targets, "create",
                                                            "several products fit the description")})


def _differences_text(family, row):
    """Session 25: "length (40 mm)" for a close duplicate candidate, in the family's own field names. A value is
    shown only for a technical (built-in) or public (configured) field; restricted and internal fields never are."""
    from .schema import for_family
    spec = None if family in FAMILY_NAMES else for_family(family)
    parts = []
    for key in row.get("differences") or ():
        value = (row.get("different_values") or {}).get(key)
        if spec is not None:
            field = spec.field(key)
            name = field.name if field else key.replace("_", " ")
            public = field is not None and field.access == "public"
            unit = " mm" if field is not None and field.unit == "mm" else ""
        else:
            name, public = LABELS.get(key, key.replace("_", " ")), key in DIMENSIONS or key in ("grade", "classification")
            unit = " mm" if key.endswith("_mm") else ""
        parts.append(f"{name} {value}{unit}" if public and value not in (None, "", "?") else name)
    return ", ".join(parts)


def _join_plain(names):
    names = list(names)
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _join_codes(codes):
    return codes[0] if len(codes) == 1 else f"{', '.join(codes[:-1])} and {codes[-1]}"


def _continue_clarified(ctx, conversation, employee, state, original, chosen, clarification):
    """Session 23 (D-118): continue the request DataDesk asked about, with the product the employee chose.

    The original message remains the evidence for every value it carried ("1 mm wider", a new code); only the
    ambiguous or missing reference is replaced by the employee's answer. Performed by DataDesk itself (exact,
    no model request); the reply says which product was used and why."""
    from dataclasses import replace as _replace
    from . import configured as configured_families
    base = understand(original.text, state)
    if clarification.get("operation") == "compare":
        # Session 25 (F24-02): a comparison asked about one ambiguous side. The other side is resolved from the
        # original words (exactly one fit among the products shown then), the chosen product is the asked side.
        from .interpretation import described_parts
        shown = state.results or []
        other = None
        if clarification.get("other"):
            # The unique side was recorded with the question (it may not be among the products asked about).
            found, _missing = _resolve(ctx, [{"material_id": clarification["other"]}])
            other = found[0] if found else None
        other = other or next((fits[0] for fits in described_parts(original.text, shown)
                               if len(fits) == 1 and fits[0]["material_id"] != chosen["material_id"]), None)
        if other is None:
            return ("I have that one; which product should I compare it with?",
                    {"intent": "clarify", "worded_by": "local", "local_only": True, "focus": chosen})
        result = compare(ctx, conversation, original, state, _replace(base, intent="compare", targets=[chosen, other]))
        data = {"intent": result.intent, **result.data, "worded_by": "local", "clarified": {
            "kind": clarification["kind"], "chosen": chosen["material_id"], "request": original.pk}}
        lead = (f"Using {chosen['material_id']}, as you said. " if result.text.startswith("Comparing") else
                f"Comparing {chosen['material_id']} with {other['material_id']}, as you said. ")
        return (lead + result.text)[:2000], data
    u = _replace(base, intent="create", targets=[chosen], reason="clarification answered")
    family = chosen.get("family") or _resolve(ctx, [chosen])[0][0].get("family")
    if family not in FAMILY_NAMES:
        result = configured_families.route(ctx, conversation, original, state, chosen=chosen)
        if result is None:
            result = create(ctx, conversation, original, state, u)
    else:
        result = create(ctx, conversation, original, state, u)
    lead = f"Using {chosen['material_id']} as the reference, as you said. "
    data = {"intent": result.intent, **result.data, "worded_by": "local", "clarified": {
        "kind": clarification["kind"], "chosen": chosen["material_id"], "request": original.pk}}
    data.pop("clarification", None)
    return (lead + result.text)[:2000], data


HANDLERS = {"availability": availability, "casual": casual, "off_topic": off_topic, "general": general, "changes": changes,
            "terminology": terminology,"supplier_fill": supplier_fill, "propose_term": propose_term, "suitability": suitability, "help": help_, "explain": explain, "search": search, "closest": closest, "compare": compare,
            "lookup": lookup, "source": source, "missing": missing, "status": status, "describe": describe, "conventions": conventions,
            "fields": family_fields,
            "action": action, "restart": restart, "resume": resume, "unclear": unclear, "create": create, "update": update,
            "correct_pair": correct_pair, "which_field": which_field, "previous_results": previous_results,
            "list_extreme": list_extreme,
            "restricted": restricted, "provenance": provenance, "conflict": conflict, "duplicates": duplicates,
            "retract": retract, "batch": batch, "choose_reference": choose_reference}


# --------------------------------------------------------------------------------------------
# AI wording (live mode). The model sees the canonical request and a minimal projection.


WORDING_FACTS = ("material_id", "family", "classification", "grade", "nominal_mm", "outer_mm", "width_mm", "pack")


def _touches_configured(ctx, result, u):
    """True when the turn involved a configured-family product or a supplier document in any way
    (comparison columns, typed codes, draft): such turns are never sent for AI wording, because
    their values may include fields the disclosure policy does not share (review C1, H8)."""
    names = list((result.data.get("comparison") or {}).get("products", []))
    names += [c["value"] for k, c in u.extraction["claims"].items() if field_of(k) in ("reference", "mention",
                                                                                      "compare", "material_id")]
    if names and Item.objects.filter(workspace_id=ctx.workspace, material_id__in=names).exclude(
            family__in=("rod", "gasket")).exists():
        return True
    text = result.text.lower()
    return " row " in text and ("supplier" in text or ".csv" in text or ".xlsx" in text or ".pdf" in text)


def wording_request(message, result, mask):
    """Masked projection of the local result. Returns (request, mask)."""
    data = result.data
    extraction = extract(message.text)
    for key, claim in extraction["claims"].items():
        # Every code the employee typed leaves only as a handle, including all-digit or all-letter codes (H5).
        if field_of(key) in ("reference", "mention", "compare", "material_id"):
            mask.handle(claim["value"])
        elif key in ("grade", "classification"):
            mask.withhold(key, claim["value"])
    for code in [r["material_id"] for r in data.get("results", [])] + list((data.get("comparison") or {}).get(
            "products", [])):
        mask.handle(code)
    products = []
    for row in data.get("results", [])[:5]:
        products.append({"code": mask.handle(row["material_id"]), "family": row["family"],
                         "classification": mask.withhold("classification", row.get("classification", "")),
                         "grade": mask.withhold("grade", row.get("grade", "")),
                         **{k: v for k, v in row.get("dimensions", {}).items() if k in WORDING_FACTS},
                         "why": [mask.text(w) for w in row.get("reasons", []) + row.get("cautions", [])]})
    comparison = None
    if data.get("comparison"):
        rows = []
        for r in data["comparison"]["rows"]:
            if r["field"] not in WORDING_FACTS:
                continue
            values = [mask.withhold(r["field"], v) if r["field"] in ("grade", "classification") else v
                      for v in r["values"]]
            rows.append({"field": r["label"], "values": values, "verdict": r["verdict"]})
        comparison = {"products": [mask.handle(p) for p in data["comparison"]["products"]], "rows": rows}
    summary = mask.text(_redact(result.text, data.get("private", [])))
    request = {"intent": result.intent, "request": mask.text(canonical(extraction)),
               "products": products, "comparison": comparison,
               "missing": [LABELS.get(f, f) for f in data.get("missing", [])], "summary": summary}
    return request, mask


def _redact(text, private):
    for value in sorted(private, key=len, reverse=True):
        text = re.sub(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", "[kept in DataDesk]", text)
    return text


IDENTIFIER = re.compile(r"(?<![\w-])(?=[A-Za-z0-9Δ._/-]*\d)(?=[A-Za-z0-9Δ._/-]*[A-Za-z-])[A-Za-z0-9Δ][A-Za-z0-9Δ._/-]{2,}")
NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


NUMBER_WORDS = re.compile(r"\b(?:six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
                          r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
                          r"hundred|thousand|million|dozen|half|quarter)\b", re.I)
CLAIM_WORDS = re.compile(r"\b(?:suitab\w*|equivalent\w*|interchangeab\w*|replac\w*|compatib\w*|rated|rating|"
                         r"certif\w*|food|safe|safety|guarantee\w*|recommend\w*|ideal|perfect|resist\w*|"
                         r"pressure|temperature|bar|psi|inch\w*|cm|metres?|meters?|viton|nitrile|epdm|ptfe|fkm|nbr|"
                         r"polyurethane|rubber|steel|stainless|brass|zinc|oil|hydraulic\w*|pneumatic\w*|water)\b", re.I)


def _claims_known(reply, known):
    """Technical or judgement words in a reply must already be in DataDesk's own text."""
    lowered = known.lower()
    for word in CLAIM_WORDS.findall(reply):
        if not re.search(r"(?<![a-z])" + re.escape(word.lower()) + r"(?![a-z])", lowered):
            return False
    for word in re.findall(r"(?<=[a-z,;] )[A-Z][A-Za-z]{2,}", reply):
        if word.lower() not in lowered:
            return False
    return True


def grounded(reply, request):
    """Every number, code-like token and technical or judgement word in the AI reply must appear in
    the masked request; spelled-out numbers, fractions and unit changes are never accepted."""
    if not _valid_text(reply) or not 0 < len(reply) <= 900:
        return False
    known = json.dumps(request, ensure_ascii=False, default=str)
    if re.search(r"[½¼¾⅓⅔⅛]|\d\s*/\s*\d|\d\s*(?:\"|”|in\b)", reply) or NUMBER_WORDS.search(reply):
        return False
    if not _claims_known(reply, known):
        return False
    known_numbers = {n.rstrip("0").rstrip(".") if "." in n else n for n in NUMBER.findall(known)}
    for token in IDENTIFIER.findall(reply):
        if not re.search(r"(?<![\w-])" + re.escape(token.rstrip(".")) + r"(?![\w-])", known):
            return False
    for number in NUMBER.findall(reply):
        normal = number.rstrip("0").rstrip(".") if "." in number else number
        if normal not in known_numbers and number not in ("1", "2", "3", "4", "5"):
            return False
    return True
