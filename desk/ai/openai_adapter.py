"""OpenAI Responses translation for the existing structured assistant."""
import http.client
import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from django.conf import settings

from .disclosure import INVALID, MANUAL, family_schema
from .intents import INTERPRET_INTENTS
from .providers import ProviderUnavailable
from .structured import StructuredProvider, _decode
from .transport import HTTPTransportError, RetryableTransportError

HOST = "api.openai.com"
PATH = "/v1/responses"
MAX_HTTP_BODY = 262_144         # Session 27: responses echo the request and may carry encrypted reasoning
FRAMING_TOKENS = 1024
MODEL = "gpt-5.4-mini-2026-03-17"


@dataclass(frozen=True)
class ModelTraits:
    """What DataDesk needs to know about a supported model family (Session 27, D-161). Checked against the provider's own
    model pages on 10 December 2026. The rates are floors: a configuration can never price a model below them."""
    floors: tuple                       # USD per million tokens: input, cached input, output
    efforts: tuple = ("none", "low", "medium")
    cache_write: Decimal | None = None  # USD per million tokens written to the prompt cache, when billed separately
    explicit_cache: bool = False        # instructions as a developer message that ends with a cache breakpoint


FAMILIES = {
    "gpt-5.4-mini": ModelTraits((Decimal("0.75"), Decimal("0.075"), Decimal("4.50"))),
    "gpt-5.4": ModelTraits((Decimal("2.50"), Decimal("0.25"), Decimal("15.00"))),
    "gpt-5.5": ModelTraits((Decimal("5.00"), Decimal("0.50"), Decimal("30.00"))),
    # Rejects reasoning effort "none" (HTTP 400); bills cache writes at 1.25 times the input rate.
    "gpt-6.1-sol": ModelTraits((Decimal("2.00"), Decimal("0.10"), Decimal("10.00")), ("low", "medium"),
                               Decimal("2.50"), True),
}


def traits(model):
    """The traits of a supported model id (the family name or one of its dated snapshots), else None."""
    if not isinstance(model, str):
        return None
    return FAMILIES.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model))


def object_schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


TEXT = {"type": "string"}
NULLABLE_TEXT = {"type": ["string", "null"]}
ANSWER_SCHEMA = object_schema(
    target=TEXT, reply=TEXT,
    create={"anyOf": [object_schema(material_id=TEXT, family={"type": "string", "enum": ["rod", "gasket"]},
                                    reference=NULLABLE_TEXT), {"type": "null"}]},
    fields={"type": "array", "items": object_schema(
        field=TEXT, value=TEXT, evidence=object_schema(claim=NULLABLE_TEXT, result=NULLABLE_TEXT))},
    questions={"type": "array", "items": TEXT},
)
WORDING_SCHEMA = object_schema(reply=TEXT)
INTERPRET_SCHEMA = object_schema(
    intent={"type": "string", "enum": list(INTERPRET_INTENTS)},
    result_refs={"type": "array", "items": {"type": "integer"}},
    values={"type": "array", "items": object_schema(
        field={"type": "string", "enum": ["nominal_mm", "outer_mm", "width_mm", "pack"]}, number=TEXT)},
    question=TEXT,
    reply=TEXT,
)
TOOL_HELP = {
    "search_products": "Look up an exact reference identifier present in the employee claims.",
    "get_product": "Read approved reusable facts using the result ID from a successful exact lookup.",
    "get_family_schema": "Get required fields and local-only fields for the requested product family.",
    "get_draft_issues": "Read permitted issue codes for the current opaque draft target.",
    "get_authorized_import_facts": "Read permitted workbook facts for this target. Never use them as write evidence.",
    "compare_products": "Compare two approved products using their get_product result IDs.",
    "get_approved_rules": "Read the published synthetic family rules.",
}
GUIDANCE = (
    "The user item is JSON with employee text, exact claims, history and the opaque target. "
    "Use only the current request claims for employee-supplied values. An evidence.claim is its id. "
    "For approved reuse cite evidence.result from get_product. Set the other evidence member to null. "
    "A create reference must cite that same kind of result and match the requested exact reference. "
    "Use questions as required field keys, and null create when there is no creation to suggest. "
    "Keep the reply short and factual. When a claim is ambiguous, ask for clarification and omit it. "
    "Never present an action as completed or a fact as verified."
)
REFERENCE_CREATE_GUIDANCE = (
    "For this new draft, use the supplied family_schema to identify missing fields. "
    "Search for the exact requested reference, then retrieve its approved facts using the search result ID. "
    "Use the get_product result ID as the create reference. If search did not find an eligible reference "
    "in the requested family, explain the issue and leave create null."
)

EXTRACTED_GUIDANCE = (
    "Synthetic pilot mode: the employee's raw words stay inside DataDesk. request.text is a fixed-wording "
    "restatement of what DataDesk recognised; request.notes list input it withheld. DataDesk has already "
    "searched locally: references are approved records with result handles, lookups are identifiers it could "
    "not use. There are no tools. Answer directly. "
    "For a new product, propose create only when the identifier and family appear in request or history claims; "
    "set create.reference to a reference result handle when one approved reference clearly fits, otherwise null. "
    "If several references are plausible and the employee has not chosen, list them briefly with their "
    "differences, leave create null and ask which to use. If pending.create exists and still matches, repeat it "
    "unchanged and add only new or corrected fields. For each dimension or pack the employee stated, add a field "
    "citing the claim id or history handle; a later value for the same field replaces the earlier one. "
    "Classification and grade come from the reference automatically on creation; cite a reference result only "
    "to change them on an existing draft. Never take dimensions from a reference. Ask only about required "
    "fields still missing after your suggestions, using field keys in questions; do not ask for values already "
    "pending or in the draft. Drawing and supplier values are entered locally; say so instead of asking for "
    "the value when they are missing. Similar dimensions never prove interchangeability. Keep the reply under "
    "90 words, plain text, no markdown."
)


@dataclass(frozen=True)
class OpenAIPricing:
    version: str
    input_rate: Decimal
    cached_rate: Decimal
    output_rate: Decimal
    nzd_per_usd: Decimal
    write_rate: Decimal | None = None

    def cost(self, input_tokens, output_tokens, cached_tokens=0, written_tokens=0):
        # USD per million tokens times NZD/USD gives micro-NZD per token.
        write_rate = self.input_rate if self.write_rate is None else self.write_rate
        total = ((input_tokens - cached_tokens - written_tokens) * self.input_rate + cached_tokens * self.cached_rate
                 + written_tokens * write_rate + output_tokens * self.output_rate) * self.nzd_per_usd
        return int(total.to_integral_value(rounding=ROUND_CEILING))

    def ceiling(self, input_tokens, output_tokens):
        """The most a request can cost: every input token written to the cache when writes cost more."""
        return max(self.cost(input_tokens, output_tokens), self.cost(input_tokens, output_tokens, 0, input_tokens))


def _pricing(raw, model, tier="default"):
    invalid = "The OpenAI pricing configuration is missing or invalid."
    try:
        data = json.loads(raw)
        known = traits(model)
        expected = {"model", "version", "input_usd", "cached_usd", "output_usd", "nzd_per_usd"}
        if known.cache_write is not None:
            expected.add("cache_write_usd")
        if set(data) != expected:
            raise ValueError
        if data["model"] != model or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", data["version"]):
            raise ValueError
        names = ["input_usd", "cached_usd", "output_usd", "nzd_per_usd"]
        raw_rates = [data[name] for name in (*names, *(["cache_write_usd"] if known.cache_write is not None else []))]
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,8})?", value)
               for value in raw_rates):
            raise ValueError
        rates = [Decimal(value) for value in raw_rates]
        times = 2 if tier == "fast" else 1         # fast processing is billed at twice the standard rates
        floors = (*(f * times for f in known.floors), Decimal("0.5"),
                  *([known.cache_write * times] if known.cache_write is not None else []))
        if any(not floor <= value <= 1000 for floor, value in zip(floors, rates)) or rates[1] > rates[0] or rates[3] > 10:
            raise ValueError
        return OpenAIPricing(data["version"], *rates)
    except (TypeError, ValueError, InvalidOperation, KeyError, AttributeError):
        raise ProviderUnavailable(invalid) from None


@dataclass(frozen=True)
class Dispatch:
    body: bytes
    request_id: str
    previous_calls: int
    tool_choice: str


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


ERROR_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _error_category(raw):
    """Session 25: the provider's machine-readable error type and code only ("insufficient_quota",
    "rate_limit_exceeded"). The message text, organisation or project identifiers and headers are never kept, so the
    category can be logged and shown to the owner without exposing account details."""
    try:
        error = json.loads(raw.decode("utf-8")).get("error") or {}
    except (ValueError, UnicodeError, AttributeError):
        return b""
    kept = {k: error[k] for k in ("type", "code") if isinstance(error.get(k), str) and ERROR_TOKEN.fullmatch(error[k])}
    return json.dumps(kept).encode() if kept else b""


def _post(body, headers, timeout):
    """One pinned HTTPS POST, with bounded reads and no automatic retry or redirect."""
    if not getattr(settings, "DATADESK_OPENAI_NETWORK", False):
        raise HTTPTransportError(403)
    connection = http.client.HTTPSConnection(HOST, timeout=timeout)
    try:
        connection.request("POST", PATH, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return response.status, _error_category(response.read(4096))
        return response.status, response.read(MAX_HTTP_BODY + 1)
    finally:
        connection.close()


def _category_of(raw):
    try:
        kept = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeError):
        return ""
    if not isinstance(kept, dict):
        return ""
    code, kind = (kept.get(k) if isinstance(kept.get(k), str) and ERROR_TOKEN.fullmatch(kept.get(k)) else ""
                  for k in ("code", "type"))
    # "rate_limit_exceeded/tokens" says which limit applied; "insufficient_quota" when type and code agree.
    return "/".join(dict.fromkeys(v for v in (code or kind, kind) if v))


# Reasoning tokens count as output. The allowance is added to the reply's own limit and to the amount reserved.
REASONING_TOKENS = {"none": 0, "low": 1_300, "medium": 3_300}


class OpenAITransport:
    def __init__(self, model, key, max_payload_bytes, max_response_bytes, *, agent_reasoning="none", tier="default"):
        self.model = model
        self._key = key
        self.max_payload_bytes = max_payload_bytes
        self.max_response_bytes = max_response_bytes
        self.agent_reasoning = agent_reasoning
        self.tier = tier
        self.traits = traits(model) or FAMILIES["gpt-5.4-mini"]
        self.plain_reasoning = self.traits.efforts[0]     # the lightest setting the model accepts

    def _instructions(self, text):
        """Where the standing instructions go. A model with explicit prompt caching gets them as the first developer
        message, ending with the only cache breakpoint: the fixed prefix is reused at the cached rate, and the
        employee's (masked) turn is never written to the prompt cache."""
        if not self.traits.explicit_cache:
            return {"instructions": text}, []
        return {"prompt_cache_options": {"mode": "explicit", "ttl": "30m"}}, [{"role": "developer", "content": [
            {"type": "input_text", "text": text, "prompt_cache_breakpoint": {"mode": "explicit"}}]}]

    def prepare(self, wire):
        request = _decode(wire, 32_000)
        if request.get("mode") in ("wording", "interpret"):
            return self._prepare_wording(request)
        if request.get("mode") == "agent":
            return self._prepare_agent(request)
        extracted = request.get("mode") == "extracted"
        keys = ("request", "history", "target", "pending", "references", "lookups", "search", "family_schema", "rules")
        context = {key: request[key] for key in keys if key in request}
        results = request["results"]
        instructions = request["instructions"] + " " + GUIDANCE + (" " + EXTRACTED_GUIDANCE if extracted else "")
        choice = "auto" if request["tools"] else "none"
        claims = context["request"]["claims"]
        family = claims.get("family", {}).get("value")
        if (not extracted and "family" not in context["target"] and {"material_id", "reference"} <= claims.keys()
                and family in MANUAL):
            context["family_schema"] = family_schema(family)
            instructions += " " + REFERENCE_CREATE_GUIDANCE
            if not results:
                choice = "search_products"
            elif len(results) == 1 and results[0]["data"].get("family") == family:
                choice = "get_product"
            else:
                choice = "none"
        items = [{"role": "user", "content": _json(context)}]
        for result in results:
            # Stateless replay: use one local ID on both items, never echo raw provider IDs/text.
            call_id = "call_dd_" + result["call_id"]
            items.extend((
                {"type": "function_call", "call_id": call_id, "name": result["name"], "status": "completed",
                 "arguments": _json(result["arguments"])},
                {"type": "function_call_output", "call_id": call_id,
                 "output": _json({"id": result["id"], "data": result["data"]})},
            ))
        tools = []
        for tool in request["tools"]:
            name, arg = tool["name"], tool["required_argument"]
            schema = {"type": "array", "items": TEXT} if arg == "result_ids" else TEXT
            tools.append({"type": "function", "name": name, "description": TOOL_HELP[name], "strict": True,
                          "parameters": object_schema(**{arg: schema})})
        body = {
            "model": self.model, "store": False, "background": False, "stream": False,
            "service_tier": self.tier, "reasoning": {"effort": self.plain_reasoning}, "truncation": "disabled",
            "instructions": instructions, "input": items, "tools": tools,
            "tool_choice": choice if choice in ("auto", "none") else {"type": "function", "name": choice},
            "parallel_tool_calls": choice == "auto",
            "text": {"format": {"type": "json_schema", "name": "datadesk_answer", "strict": True,
                                "schema": ANSWER_SCHEMA}},
            "max_output_tokens": request["output_token_limit"],
        }
        if not tools:
            # A tool-free request: retrieval already happened locally.
            for key in ("tools", "tool_choice", "parallel_tool_calls"):
                del body[key]
        body = _json(body).encode("utf-8")
        for canary in getattr(settings, "DATADESK_OPENAI_EVAL_CANARIES", ()):
            if canary.encode("ascii") in body:
                raise ProviderUnavailable("The assistant blocked an evaluation disclosure.")
        if len(body) > self.max_payload_bytes:
            raise ProviderUnavailable("The assistant context is too large. Start a new conversation.")
        return Dispatch(body, request["attempt_id"], len(results), choice)

    def _prepare_wording(self, request):
        body = {
            "model": self.model, "store": False, "background": False, "stream": False,
            "service_tier": self.tier, "reasoning": {"effort": self.plain_reasoning}, "truncation": "disabled",
            "instructions": request["instructions"],
            "input": [{"role": "user", "content": _json(request["context"])}],
            "text": {"format": {"type": "json_schema", "strict": True,
                                **({"name": "datadesk_reply", "schema": WORDING_SCHEMA} if request["mode"] == "wording"
                                   else {"name": "datadesk_interpretation", "schema": INTERPRET_SCHEMA})}},
            "max_output_tokens": request["output_token_limit"] + REASONING_TOKENS[self.plain_reasoning],
        }
        body = _json(body).encode("utf-8")
        for canary in getattr(settings, "DATADESK_OPENAI_EVAL_CANARIES", ()):
            if canary.encode("ascii") in body:
                raise ProviderUnavailable("The assistant blocked an evaluation disclosure.")
        if len(body) > self.max_payload_bytes:
            raise ProviderUnavailable("The assistant context is too large. Start a new conversation.")
        return Dispatch(body, request["attempt_id"], 0, "none")

    def _prepare_agent(self, request):
        """Session 16: model-led turn with DataDesk's own function tools and stateless replay of earlier calls."""
        standing, items = self._instructions(request["instructions"])
        items = [*items, {"role": "user", "content": _json(request["context"])}]
        for call in request["calls"]:
            call_id = "call_dd_" + call["call_id"]
            items.extend((
                {"type": "function_call", "call_id": call_id, "name": call["name"], "status": "completed",
                 "arguments": _json(call["arguments"] if isinstance(call["arguments"], dict) else {})},
                {"type": "function_call_output", "call_id": call_id, "output": _json(call["output"])},
            ))
        body = {
            "model": self.model, "store": False, "background": False, "stream": False,
            "service_tier": self.tier, "reasoning": {"effort": self.agent_reasoning}, "truncation": "disabled",
            **standing, "input": items,
            "text": {"format": {"type": "json_schema", "strict": True, "name": "datadesk_reply",
                                "schema": request["answer_schema"]}},
            "max_output_tokens": request["output_token_limit"] + REASONING_TOKENS[self.agent_reasoning],
        }
        if request["tools"]:
            body["tools"] = [{"type": "function", "name": t["name"], "description": t["description"],
                              "strict": True, "parameters": t["parameters"]} for t in request["tools"]]
            body["tool_choice"] = "auto"
            body["parallel_tool_calls"] = False
        body = _json(body).encode("utf-8")
        for canary in getattr(settings, "DATADESK_OPENAI_EVAL_CANARIES", ()):
            if canary.encode("ascii") in body:
                raise ProviderUnavailable("The assistant blocked an evaluation disclosure.")
        if len(body) > self.max_payload_bytes:
            raise ProviderUnavailable("The assistant context is too large. Start a new conversation.")
        return Dispatch(body, request["attempt_id"], len(request["calls"]), "auto" if request["tools"] else "none")

    def exchange(self, dispatch, *, timeout):
        status, raw = _post(dispatch.body, {
            "Authorization": "Bearer " + self._key, "Content-Type": "application/json",
            "X-Client-Request-Id": dispatch.request_id,
        }, timeout)
        if status in (500, 502, 503, 504):
            raise RetryableTransportError()
        if status != 200:
            raise HTTPTransportError(status, _category_of(raw))
        try:
            response = _decode(raw, MAX_HTTP_BODY)
        except ProviderUnavailable:
            # A successful HTTP dispatch with unreadable usage must pause further calls.
            return b'{"usage":null,"failure":"invalid"}'
        reported = response.get("model")
        # An alias such as "gpt-5.4" is answered by a dated snapshot of the same model.
        same_model = reported in (MODEL, self.model) or (isinstance(reported, str) and re.fullmatch(
            re.escape(self.model) + r"-\d{4}-\d{2}-\d{2}", reported) is not None)
        # A fast request may be answered as "priority" (its earlier name), or at standard speed and price when traffic ramps up;
        # it is then still recorded at the fast rate, never below what is billed.
        tiers = ("default",) if self.tier == "default" else ("default", "fast", "priority")
        usage = _usage(response) if same_model and response.get("service_tier", "default") in tiers else None
        try:
            payload = _output(response, dispatch.previous_calls)
            if dispatch.tool_choice != "auto" and "failure" not in payload:
                expected = [] if dispatch.tool_choice == "none" else [dispatch.tool_choice]
                if [call["name"] for call in payload.get("tool_calls", ())] != expected:
                    raise ProviderUnavailable(INVALID)
        except (ProviderUnavailable, UnicodeError):
            payload = {"failure": "invalid"}
        normalized = _json({"usage": usage, **payload}).encode("utf-8")
        if len(normalized) > self.max_response_bytes:
            return _json({"usage": usage, "failure": "invalid"}).encode("utf-8")
        return normalized


def _usage(response):
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    try:
        inp, out, total = (usage[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
        inp_details = usage.get("input_tokens_details", {})
        out_details = usage.get("output_tokens_details", {})
        if any(type(value) is not int or value < 0 for value in (inp, out, total)) or inp + out != total:
            return None
        if not isinstance(inp_details, dict) or not isinstance(out_details, dict):
            return None
        cached = inp_details.get("cached_tokens", 0)
        reasoning = out_details.get("reasoning_tokens", 0)
        if type(cached) is not int or not 0 <= cached <= inp or type(reasoning) is not int or not 0 <= reasoning <= out:
            return None
        written = inp_details.get("cache_write_tokens", 0)
        if type(written) is not int or not 0 <= written <= inp - cached:
            return None
        return {"input_tokens": inp, "output_tokens": out,
                "cached_input_tokens": cached, "reasoning_tokens": reasoning,
                **({"cache_write_tokens": written} if written else {})}
    except KeyError:
        return None


def _output(response, previous_calls):
    if response.get("status") == "incomplete":
        return {"failure": "incomplete"}
    items = response.get("output")
    if response.get("status") != "completed" or not isinstance(items, list):
        raise ProviderUnavailable(INVALID)
    calls, messages, ids = [], [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ProviderUnavailable(INVALID)
        kind = item.get("type")
        if kind == "reasoning":
            continue
        if kind == "function_call":
            identifier = item.get("call_id")
            if (not isinstance(identifier, str) or not re.fullmatch(r"call_[A-Za-z0-9_-]{1,110}", identifier)
                    or identifier in ids or item.get("status", "completed") != "completed"):
                raise ProviderUnavailable(INVALID)
            ids.add(identifier)
            arguments = item.get("arguments")
            if not isinstance(arguments, str):
                raise ProviderUnavailable(INVALID)
            calls.append({"id": f"c{previous_calls + len(calls) + 1}",
                          "name": item.get("name"), "arguments": _decode(arguments.encode(), 4096)})
        elif kind == "message" and item.get("role") == "assistant":
            parts = item.get("content")
            if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
                raise ProviderUnavailable(INVALID)
            part = parts[0]
            if part.get("type") == "refusal":
                return {"failure": "refusal"}
            if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                raise ProviderUnavailable(INVALID)
            if item.get("phase") != "commentary":      # a progress note beside a tool call is not the answer
                messages.append(part["text"])
        else:
            raise ProviderUnavailable(INVALID)
    if calls and not messages:
        return {"tool_calls": calls}
    if not calls and len(messages) == 1:
        answer = _decode(messages[0].encode(), 16_000)
        for field in answer.get("fields", []) if isinstance(answer.get("fields"), list) else []:
            evidence = field.get("evidence") if isinstance(field, dict) else None
            if (not isinstance(evidence, dict) or set(evidence) != {"claim", "result"}
                    or sum(value is not None for value in evidence.values()) != 1):
                raise ProviderUnavailable(INVALID)
            field["evidence"] = {key: value for key, value in evidence.items() if value is not None}
        return {"answer": answer}
    raise ProviderUnavailable(INVALID)


class OpenAIProvider(StructuredProvider):
    name = "openai"
    simulated = False
    pause_on_invalid_usage = True

    @property
    def label(self):
        if getattr(settings, "DATADESK_AI_SYNTHETIC", False) is True:
            return f"Live AI · OpenAI {self.config.model} · fictional data only"
        return "OpenAI · synthetic evaluation"


def configured_openai(config):
    if getattr(settings, "DATADESK_OPENAI_ENABLED", False) is not True:
        raise ProviderUnavailable("OpenAI is configured but switched off.")
    key = getattr(settings, "DATADESK_OPENAI_KEY", "")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,512}", key):
        raise ProviderUnavailable("The OpenAI credential is missing or invalid.")
    known = traits(config.model)
    if known is None:
        raise ProviderUnavailable("The OpenAI model is missing or unsupported by this integration.")
    tier = getattr(settings, "DATADESK_OPENAI_SERVICE_TIER", "default")
    if tier not in ("default", "fast"):
        raise ProviderUnavailable("The OpenAI service tier is unsupported by this integration.")
    price = _pricing(getattr(settings, "DATADESK_OPENAI_PRICING", ""), config.model, tier)
    if type(config.max_response_bytes) is not int or config.max_response_bytes < 256:
        raise ProviderUnavailable("The OpenAI response limit is misconfigured.")
    effort = getattr(settings, "DATADESK_OPENAI_AGENT_REASONING", "none")
    if effort not in known.efforts:
        raise ProviderUnavailable("The OpenAI assistant reasoning setting is unsupported by this integration.")
    if effort != "none":
        config = replace(config, max_output_tokens=max(config.max_output_tokens, 750 + REASONING_TOKENS[effort]),
                         timeout_seconds=max(config.timeout_seconds, 45))
    transport = OpenAITransport(config.model, key, config.max_payload_bytes, config.max_response_bytes,
                                agent_reasoning=effort, tier=tier)
    return OpenAIProvider(config, transport, pricing=price, prepare=transport.prepare,
                          estimate_input=lambda dispatch: len(dispatch.body) + FRAMING_TOKENS)
