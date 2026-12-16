"""Sanitized structured logging (Session 17, D-67).

Log records carry an event name and a small set of operational fields. They never carry employee
message text, request bodies, query strings, product facts or credentials. Two controls apply:

- `Sanitize` drops the request object Django attaches to error records, strips query strings from
  any logged path and masks credential-shaped strings (API keys, bearer tokens, passwords in URLs).
- `JsonFormatter` writes one JSON object per line with an allowlist of extra fields.

These controls reduce what reaches logs; they are not a guarantee against a developer logging
private data explicitly. Code review and the `LogSanitizerTests` canaries are the other controls.
"""
import json
import logging
import re
from datetime import datetime, timezone

SECRET = re.compile(
    r"(sk-(?:proj-)?[A-Za-z0-9_-]{12,})|(Bearer\s+[A-Za-z0-9._~+/=-]{8,})|"
    r"((?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*)\S+|(://[^/\s:@]+:)[^@\s]+@",
    re.IGNORECASE,
)
QUERY = re.compile(r"(/[^\s?\"']*)\?[^\s\"']*")
FIELDS = ("event", "status", "method", "path", "duration_ms", "code", "state", "provider", "attempt",
          "workspace", "count", "category", "check", "detail")


def clean(text):
    text = SECRET.sub(lambda m: (m.group(3) or m.group(4) or "") + "[redacted]", str(text))
    return QUERY.sub(r"\1?[query removed]", text)


class Sanitize(logging.Filter):
    def filter(self, record):
        if hasattr(record, "request"):
            path = getattr(record.request, "path", "")
            record.request = None
            if getattr(record, "path", None) is None:
                record.path = path
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record must never break logging
            message = str(record.msg)
        record.msg, record.args = clean(message), None
        for name in FIELDS:
            if isinstance(getattr(record, name, None), str):
                setattr(record, name, clean(getattr(record, name))[:300])
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {"time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
                 "level": record.levelname, "logger": record.name, "message": record.getMessage()[:500]}
        for name in FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                entry[name] = value
        if record.exc_info:
            # Exception type and location only; the message may quote data.
            kind, _, trace = record.exc_info
            frame = trace
            while frame and frame.tb_next:
                frame = frame.tb_next
            entry["exception"] = kind.__name__ if kind else "Exception"
            if frame:
                entry["where"] = f"{frame.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:{frame.tb_lineno}"
        return json.dumps(entry, ensure_ascii=False)
