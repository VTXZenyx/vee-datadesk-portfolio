"""Provider-neutral assistant boundary.

A provider is driven step by step by the orchestrator. Each step receives the conversation state
(employee request, bounded history, draft summary, tool results so far, tool definitions) and
returns either tool calls to run or a final structured answer. The orchestrator, not the
provider, executes tools, validates proposals and stores state, so a real model and the
simulated provider exercise exactly the same contracts.

Live providers are disabled in this build: no network client is imported and no credentials are
read. Work Package D will add an adapter that implements `next_step` over the provider's API.
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.conf import settings


class ProviderUnavailable(Exception):
    """The configured provider cannot answer. The manual workflow stays available."""


class ProviderRejected(ProviderUnavailable):
    """The provider refused the request before processing it (HTTP 400, 401, 403 or 404). Not billable."""


@dataclass(frozen=True)
class AIConfig:
    provider: str = "simulated"
    model: str = ""                      # Never hardcoded; set from verified provider documentation in WP-D.
    timeout_seconds: int = 30
    max_tool_rounds: int = 4
    max_tool_calls: int = 8
    max_request_chars: int = 1000
    max_history_messages: int = 10
    max_reply_chars: int = 2000
    max_retries: int = 1
    max_concurrent: int = 2
    max_payload_bytes: int = 32000      # Session 16: agent turns carry instructions, tools and results
    max_response_bytes: int = 8000
    max_output_tokens: int = 1024
    budget_nzd: Decimal = Decimal("0")   # Application-side spend cap; NZ$0 unless a live server is started with an allowance.

    @classmethod
    def load(cls):
        raw = getattr(settings, "DATADESK_AI", {})
        options = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        if isinstance(options.get("budget_nzd"), str):
            try:
                options["budget_nzd"] = Decimal(options["budget_nzd"])
            except InvalidOperation:
                options["budget_nzd"] = Decimal("NaN")
        return cls(**options)


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict


@dataclass
class Step:
    """Either tool_calls (continue) or reply (+ optional proposals, questions) to finish."""
    tool_calls: list = field(default_factory=list)
    reply: str = ""
    create: dict | None = None           # {"material_id", "family", "reference_product_id"?}
    updates_from: str = ""               # Name of the propose_draft_updates result to store.
    questions: list = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "cost_nzd": "0"})


@dataclass
class State:
    request: str
    history: list
    draft: dict | None
    tools: list
    results: list = field(default_factory=list)   # [(ToolCall, result dict)] in call order
    round: int = 0


def checked_step(step, config):
    """Check the parts of the provider response that can drive tools or proposals."""
    invalid = "The assistant returned an invalid response."
    if not isinstance(step, Step) or not isinstance(step.tool_calls, list):
        raise ProviderUnavailable(invalid)
    if not _valid_text(step.reply) or step.updates_from not in ("", "propose_draft_updates"):
        raise ProviderUnavailable(invalid)
    if step.tool_calls:
        if step.reply or step.create is not None or step.updates_from:
            raise ProviderUnavailable(invalid)
        if len(step.tool_calls) <= config.max_tool_calls and any(
            not isinstance(call, ToolCall) or not _valid_text(call.name)
            or not isinstance(call.arguments, dict)
            for call in step.tool_calls
        ):
            raise ProviderUnavailable(invalid)
    if step.create is not None:
        limits = {"material_id": 500, "family": 12, "reference_product_id": 36}
        if (
            not isinstance(step.create, dict)
            or not {"material_id", "family"} <= step.create.keys() <= limits.keys()
            or any(not _valid_text(value) or len(value) > limits[key] for key, value in step.create.items())
        ):
            raise ProviderUnavailable(invalid)
    return step


def _valid_text(value):
    return isinstance(value, str) and "\x00" not in value and value.encode(
        "utf-8", errors="replace"
    ).decode("utf-8") == value


class Provider:
    name = "abstract"
    label = ""
    simulated = False

    def next_step(self, state: State) -> Step:
        raise NotImplementedError


class DisabledProvider(Provider):
    name = "disabled"
    label = "Assistant switched off"

    def next_step(self, state):
        raise ProviderUnavailable("The assistant is switched off. Use the product form.")


class LiveProviderPlaceholder(Provider):
    """Reserved seam for a hosted model (e.g. a Responses-style API). Refuses to run until authorized."""
    name = "live"
    label = "Live model (not connected)"

    def next_step(self, state):
        raise ProviderUnavailable(
            "Live AI providers are not connected in this build. Use the product form; the simulated "
            "assistant can be re-enabled by the administrator.")


def get_provider(config: AIConfig | None = None) -> Provider:
    config = config or AIConfig.load()
    if config.provider == "simulated":
        from .simulated import SimulatedProvider
        return SimulatedProvider()
    if config.provider == "disabled":
        return DisabledProvider()
    if config.provider == "structured":
        from .structured import configured_provider
        return configured_provider(config)
    if config.provider == "openai":
        from .openai_adapter import configured_openai
        return configured_openai(config)
    return LiveProviderPlaceholder()
