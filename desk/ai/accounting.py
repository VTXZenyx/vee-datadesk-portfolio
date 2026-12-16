"""PostgreSQL-backed admission and per-attempt accounting for the structured provider."""
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from math import ceil
from time import monotonic

from django.db import OperationalError, connection, transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..models import AIProviderAttempt, AIProviderBudget, AIProviderTurn
from .providers import ProviderUnavailable

log = logging.getLogger("datadesk.ai")
MICRO_NZD = 1_000_000
TIMEOUT = "The assistant ran out of time."
INVALID_USAGE = "The assistant returned invalid usage information."


@dataclass(frozen=True)
class Pricing:
    version: str
    input_micro_nzd: int
    output_micro_nzd: int

    def cost(self, input_tokens, output_tokens):
        return input_tokens * self.input_micro_nzd + output_tokens * self.output_micro_nzd


SYNTHETIC_PRICING = Pricing("synthetic-nzd-v1", input_micro_nzd=10, output_micro_nzd=40)


def budget_limit(config):
    amount = config.budget_nzd
    if not isinstance(amount, Decimal) or not amount.is_finite() or not 0 <= amount <= 1_000_000:
        raise ProviderUnavailable("The assistant budget is misconfigured.")
    units = amount * MICRO_NZD
    if units != units.to_integral_value():
        raise ProviderUnavailable("The assistant budget is misconfigured.")
    return int(units)


def remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise ProviderUnavailable(TIMEOUT)
    return seconds


@contextmanager
def database_window(deadline, *, durable=False):
    """Bound PostgreSQL waits. Reservations must commit before dispatch."""
    try:
        with transaction.atomic(durable=durable):
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
                previous = cursor.fetchone()
                timeout_ms = str(ceil(remaining(deadline) * 1000))
                cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                               [timeout_ms, timeout_ms])
            yield
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                               previous)
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) in ("55P03", "57014"):
            raise ProviderUnavailable(TIMEOUT) from None
        raise
    except RuntimeError:
        if durable and connection.in_atomic_block:
            raise ProviderUnavailable("The assistant cannot start inside a database transaction.") from None
        raise


def _admit(message, config, deadline):
    with database_window(deadline, durable=True):
        _lock_budget()
        now = timezone.now()
        seconds = remaining(deadline)
        active = AIProviderTurn.objects.filter(finished_at__isnull=True, expires_at__gt=now)
        if (active.count() >= config.max_concurrent
                or active.filter(message__conversation__user_id=message.conversation.user_id).exists()):
            raise ProviderUnavailable("The assistant is busy. Try again after the current request finishes.")
        return AIProviderTurn.objects.create(message=message, expires_at=now + timedelta(seconds=seconds))


@contextmanager
def turn_slot(message, config, deadline):
    turn = _admit(message, config, deadline)
    try:
        yield turn
    finally:
        AIProviderTurn.objects.filter(pk=turn.pk).update(finished_at=timezone.now())


def _lock_budget():
    budget = AIProviderBudget.objects.select_for_update().filter(pk=1).first()
    if not budget:
        raise ProviderUnavailable("The assistant budget is unavailable.")
    return budget


def reserve(turn, request_id, cap, pricing, input_limit, output_limit, deadline):
    with database_window(deadline, durable=True):
        if _lock_budget().blocked:
            raise ProviderUnavailable("The assistant is paused pending a usage review.")
        remaining(deadline)
        amount = getattr(pricing, "ceiling", pricing.cost)(input_limit, output_limit)
        committed = AIProviderAttempt.objects.aggregate(total=Sum(Coalesce("settled", "reserved")))["total"] or 0
        if committed + amount > cap:
            raise ProviderUnavailable("The assistant has reached its configured spending limit.")
        return AIProviderAttempt.objects.create(
            turn=turn, request_id=request_id, pricing_version=pricing.version, reserved=amount,
            input_limit=input_limit, output_limit=output_limit,
        )


def settle(attempt, pricing, usage):
    base = {"input_tokens", "output_tokens"}
    details = {"cached_input_tokens", "reasoning_tokens"}
    written_key = {"cache_write_tokens"}      # Session 27: only models that bill prompt-cache writes separately
    if not isinstance(usage, dict) or set(usage) not in (base, base | details, base | details | written_key):
        raise ProviderUnavailable(INVALID_USAGE)
    input_tokens, output_tokens = usage["input_tokens"], usage["output_tokens"]
    cached, reasoning = usage.get("cached_input_tokens", 0), usage.get("reasoning_tokens", 0)
    written = usage.get("cache_write_tokens", 0)
    if (type(input_tokens) is not int or not 0 <= input_tokens <= attempt.input_limit
            or type(output_tokens) is not int or not 0 <= output_tokens <= attempt.output_limit
            or type(cached) is not int or not 0 <= cached <= input_tokens
            or type(written) is not int or not 0 <= written <= input_tokens - cached
            or type(reasoning) is not int or not 0 <= reasoning <= output_tokens):
        raise ProviderUnavailable(INVALID_USAGE)
    cost = (pricing.cost(input_tokens, output_tokens, cached, written) if written
            else pricing.cost(input_tokens, output_tokens, cached) if details <= usage.keys()
            else pricing.cost(input_tokens, output_tokens))
    AIProviderAttempt.objects.filter(pk=attempt.pk, state="reserved").update(
        state="settled", input_tokens=input_tokens, output_tokens=output_tokens,
        cached_input_tokens=cached, reasoning_tokens=reasoning, settled=cost,
    )


def reject(attempt):
    """A request the provider refused before processing (HTTP 400/401/403/404) costs nothing (D-62)."""
    AIProviderAttempt.objects.filter(pk=attempt.pk, state="reserved").update(
        state="rejected", settled=0, input_tokens=0, output_tokens=0)
    log.warning("provider refused a request", extra={"event": "ai.rejected", "attempt": attempt.pk, "state": "rejected"})


def hold(attempt):
    AIProviderAttempt.objects.filter(pk=attempt.pk, state="reserved").update(state="uncertain")
    # Operator action: manage.py diagnose flags it; manage.py resolve_attempts settles it after checking usage.
    log.error("provider attempt outcome uncertain", extra={"event": "ai.uncertain", "attempt": attempt.pk,
                                                            "state": "uncertain"})


@transaction.atomic(durable=True)
def pause_for_usage_review(attempt):
    budget = _lock_budget()
    budget.blocked = True
    budget.save(update_fields=["blocked"])
    hold(attempt)
