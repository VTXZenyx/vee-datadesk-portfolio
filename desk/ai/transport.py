"""Byte-oriented transport interface and the only transport enabled in this build."""
import json
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from typing import Protocol

from .accounting import TIMEOUT, remaining
from .providers import ProviderUnavailable

_WORKERS = BoundedSemaphore(4)


class Transport(Protocol):
    def exchange(self, payload: bytes, *, timeout: float) -> bytes:
        """Exchange one envelope. An application timeout does not confirm cancellation."""


class RetryableTransportError(Exception):
    """An exchange failed transiently and may have been charged."""


# Session 25 (D-147): provider codes that mean the account or project cannot spend, observed live as
# "project_spend_limit_exceeded" with type "insufficient_quota". Waiting or retrying does not help; the owner must
# check the provider account. Each is described in the owner's terms.
QUOTA_CODES = {
    "project_spend_limit_exceeded": "the AI project's spending limit has been reached",
    "insufficient_quota": "the AI account's quota or prepaid credit is exhausted",
    "billing_hard_limit_reached": "the AI account's billing limit has been reached",
    "billing_not_active": "billing is not active on the AI account",
}
QUOTA = "The AI provider refused the request: {} (provider code {}); the quota is exhausted until the owner acts."


class HTTPTransportError(Exception):
    """Classified HTTP failure. Never carries provider response text."""

    def __init__(self, status, category=""):
        self.status = status
        self.category = category      # Session 25: the provider's sanitized error code, e.g. "insufficient_quota"


class FakeTransport:
    """In-process scripted transport. Captures the exact bytes delivered to it."""
    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    def exchange(self, payload, *, timeout):
        self.requests.append(payload)
        response = self.handler(json.loads(payload))
        return response if isinstance(response, bytes) else json.dumps(response).encode("utf-8")


def exchange(transport, payload, deadline):
    timeout = remaining(deadline)
    if not _WORKERS.acquire(blocking=False):
        raise ProviderUnavailable("The assistant is busy. Try again shortly.")
    result = Queue(maxsize=1)

    def worker():
        try:
            result.put(transport.exchange(payload, timeout=timeout))
        except BaseException as exc:
            result.put(exc)
        finally:
            _WORKERS.release()

    try:
        Thread(target=worker, daemon=True, name="datadesk-provider").start()
    except RuntimeError:
        _WORKERS.release()
        raise ProviderUnavailable("The assistant is temporarily unavailable.") from None
    try:
        response = result.get(timeout=remaining(deadline))
    except Empty:
        raise ProviderUnavailable(TIMEOUT) from None
    if isinstance(response, RetryableTransportError):
        raise RetryableTransportError() from None
    if isinstance(response, TimeoutError):
        raise ProviderUnavailable(TIMEOUT) from None
    if isinstance(response, HTTPTransportError) and response.status in (400, 401, 403, 404):
        from .providers import ProviderRejected
        message = {401: "The AI credential was rejected.", 403: "This AI project does not have access.",
                   404: "This AI project does not have access to that model.",
                   400: "The AI provider rejected the request format."}[response.status]
        raise ProviderRejected(message) from None
    if isinstance(response, HTTPTransportError):
        import logging
        # Session 25: the status and the provider's sanitized error code only (never message text or identifiers).
        logging.getLogger("datadesk.ai").warning("provider http failure %s %s", response.status,
                                                 response.category or "uncategorised",
                                                 extra={"event": "ai.http_failure", "status": response.status})
        quota = next((part for part in response.category.split("/") if part in QUOTA_CODES), None)
        if response.status == 429 and quota:
            # Session 25 (D-147): an exhausted quota or credit is not a temporary rate limit: retrying cannot succeed
            # until the owner checks the provider account's billing and limits. The provider's own code says the
            # request was refused for lack of quota, so like HTTP 400-404 it is recorded as refused and costless.
            # A 429 without that code (request or token rate limits) stays uncertain until checked (D-62).
            from .providers import ProviderRejected
            raise ProviderRejected(QUOTA.format(QUOTA_CODES[quota], response.category)) from None
        message = {401: "The AI credential was rejected.", 403: "This AI project does not have access.",
                   429: "The AI provider is limiting requests. Try again later."}.get(
            response.status, "The AI provider could not complete the request.")
        if response.category:
            message = message.rstrip(".") + f" (provider code {response.category})."
        raise ProviderUnavailable(message) from None
    if isinstance(response, BaseException):
        raise ProviderUnavailable("The assistant is temporarily unavailable.") from None
    return response
