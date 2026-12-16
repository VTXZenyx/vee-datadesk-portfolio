"""Data retention with preview, dependencies and an audit record (Session 17, D-69).

The policy below is **provisional, for fictional testing only**. A customer's retention periods
need that customer's decision and are set through the DATADESK_RETENTION environment variable
(JSON with any of the keys in DEFAULTS; null keeps a category forever).

What happens per category
- conversations: messages in conversations idle longer than the period are redacted (text
  replaced, structured data cleared). Messages that an approved or draft revision cites as
  evidence are kept, so a revision's provenance stays reproducible. Pending suggestions in a
  redacted conversation become stale. Conversation rows, provider-ledger rows and proposals stay.
- staged imports / staged supplier documents: uploads never confirmed are deleted. They never
  became evidence for any record (the database still refuses to delete confirmed imports).
- superseded supplier documents (off by default): deleted only when no revision or suggestion
  cites them.
- sessions, sign-in throttle rows, temporary files and log files: expired entries removed.
- backups: files older than the period are removed, always keeping the newest `backups_keep`.

Always retained (release evidence or accounting): items, revisions, approvals, audit events,
exports and their files, confirmed import evidence, knowledge and family versions, AI ledger
amounts. These tables are append-only in the database.

`plan()` changes nothing. `apply()` re-plans inside one transaction, applies and writes an
append-only RetentionRun with counts only. Deleting rows needs the schema-owner role; the web
application's role cannot delete them.
"""
import json
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone

from .models import (Conversation, ImportBatch, Message, Proposal, Revision, RetentionRun, SignInThrottle,
                     SourceDocument)

DEFAULTS = {
    "conversations_days": 180,
    "staged_imports_days": 30,
    "staged_sources_days": 30,
    "superseded_sources_days": None,
    "throttle_days": 1,
    "temp_files_hours": 24,
    "logs_days": 30,
    "backups_days": 35,
    "backups_keep": 7,
}
REDACTED = "[Removed under the data retention policy]"
RETAINED = ("items, revisions, approvals and audit events", "exports and their files",
            "confirmed import evidence", "knowledge and family versions", "AI spending ledger (amounts, no content)")


def policy(overrides=None):
    found = dict(DEFAULTS)
    configured = settings.DATADESK_RETENTION if overrides is None else overrides
    unknown = set(configured) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown retention keys: {', '.join(sorted(unknown))}")
    for key, value in configured.items():
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ValueError(f"{key} must be a whole number or null")
        found[key] = value
    if found["backups_keep"] is None or found["backups_keep"] < 1:
        raise ValueError("backups_keep must keep at least one backup")
    return found


def _cutoff(now, days=None, hours=None):
    if days is None and hours is None:
        return None
    return now - timedelta(days=days or 0, hours=hours or 0)


def _message_ids(value, found):
    if isinstance(value, dict):
        for key, inner in value.items():
            if key == "message" and isinstance(inner, int):
                found.add(inner)
            else:
                _message_ids(inner, found)
    elif isinstance(value, list):
        for inner in value:
            _message_ids(inner, found)


def cited_messages():
    """Employee messages that any revision cites as evidence."""
    found = set()
    for evidence in Revision.objects.values_list("evidence", flat=True).iterator(chunk_size=500):
        _message_ids(evidence, found)
    return found


def _cited_documents(ids):
    if not ids:
        return set()
    cited = set()
    texts = [*Revision.objects.values_list("evidence", flat=True).iterator(chunk_size=500),
             *Proposal.objects.values_list("source", flat=True).iterator(chunk_size=500)]
    for text in texts:
        blob = json.dumps(text)
        cited.update(i for i in ids if i in blob)
    return cited


def _files(folder, cutoff, pattern="*"):
    if cutoff is None or not folder.exists():
        return []
    limit = cutoff.timestamp()
    return sorted(p for p in folder.glob(pattern) if p.is_file() and p.stat().st_mtime < limit)


def _backups(folder, days, keep):
    if days is None or not folder.exists():
        return []
    limit = time.time() - days * 86400
    old = []
    groups = {}
    for path in folder.glob("*.dump*"):
        groups.setdefault(path.name.rsplit("-", 2)[0], []).append(path)
    for paths in groups.values():
        newest = sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)
        old.extend(p for p in newest[keep:] if p.stat().st_mtime < limit)
    return sorted(old)


def plan(overrides=None, now=None):
    """What a run would do now. Read-only."""
    rules = policy(overrides)
    now = now or timezone.now()
    result = {"policy": rules, "categories": {}, "retained": list(RETAINED)}
    cat = result["categories"]

    cutoff = _cutoff(now, rules["conversations_days"])
    if cutoff is None:
        cat["conversations"] = {"action": "keep", "count": 0}
    else:
        conversations = list(Conversation.objects.filter(updated__lt=cutoff, redacted_at__isnull=True)
                             .values_list("pk", flat=True))
        cited = cited_messages()
        messages = Message.objects.filter(conversation_id__in=conversations).exclude(pk__in=cited)
        kept = Message.objects.filter(conversation_id__in=conversations, pk__in=cited).count()
        cat["conversations"] = {"action": "redact", "count": len(conversations), "messages": messages.count(),
                                "kept_as_evidence": kept, "ids": [str(c) for c in conversations]}

    cutoff = _cutoff(now, rules["staged_imports_days"])
    batches = [] if cutoff is None else list(ImportBatch.objects.filter(status="staged", created__lt=cutoff)
                                             .values_list("pk", flat=True))
    cat["staged_imports"] = {"action": "delete", "count": len(batches), "ids": [str(b) for b in batches]}

    cutoff = _cutoff(now, rules["staged_sources_days"])
    staged = [] if cutoff is None else list(SourceDocument.objects.filter(status="staged", created__lt=cutoff)
                                            .values_list("pk", flat=True))
    cat["staged_sources"] = {"action": "delete", "count": len(staged), "ids": [str(d) for d in staged]}

    cutoff = _cutoff(now, rules["superseded_sources_days"])
    if cutoff is None:
        cat["superseded_sources"] = {"action": "keep", "count": 0}
    else:
        old = {str(d) for d in SourceDocument.objects.filter(superseded_by__isnull=False, superseded_at__lt=cutoff,
                                                              replaces__isnull=True).values_list("pk", flat=True)}
        cited = _cited_documents(old)
        cat["superseded_sources"] = {"action": "delete", "count": len(old - cited),
                                     "kept_as_evidence": len(cited), "ids": sorted(old - cited)}

    cat["sessions"] = {"action": "delete", "count": Session.objects.filter(expire_date__lt=now).count()}
    cutoff = _cutoff(now, rules["throttle_days"])
    cat["sign_in_throttle"] = {"action": "delete", "count": 0 if cutoff is None else SignInThrottle.objects.filter(
        window_start__lt=cutoff).exclude(locked_until__gt=now).count()}

    state = Path(settings.STATE)
    temp = _files(state / "tmp", _cutoff(now, hours=rules["temp_files_hours"]))
    logs = _files(state / "logs", _cutoff(now, rules["logs_days"]), "*.log*")
    backups = _backups(Path(settings.DATADESK_BACKUP_DIR), rules["backups_days"], rules["backups_keep"])
    cat["temp_files"] = {"action": "delete", "count": len(temp), "paths": [str(p) for p in temp]}
    cat["log_files"] = {"action": "delete", "count": len(logs), "paths": [str(p) for p in logs]}
    cat["backups"] = {"action": "delete", "count": len(backups), "paths": [str(p) for p in backups]}
    return result


def apply(operator, overrides=None, now=None):
    """Apply the policy and record the run. Returns the RetentionRun."""
    now = now or timezone.now()
    with transaction.atomic():
        found = plan(overrides, now)
        cat = found["categories"]
        conversations = cat["conversations"]
        if conversations["action"] == "redact" and conversations["count"]:
            ids = conversations["ids"]
            cited = cited_messages()
            Message.objects.filter(conversation_id__in=ids).exclude(pk__in=cited).update(text=REDACTED, data={})
            Proposal.objects.filter(conversation_id__in=ids, status="pending").update(
                status="stale", problem="The conversation was removed under the data retention policy.")
            Conversation.objects.filter(pk__in=ids).update(redacted_at=now)
        if cat["staged_imports"]["count"]:
            ImportBatch.objects.filter(pk__in=cat["staged_imports"]["ids"], status="staged").delete()
        if cat["staged_sources"]["count"]:
            SourceDocument.objects.filter(pk__in=cat["staged_sources"]["ids"], status="staged").delete()
        if cat["superseded_sources"].get("ids"):
            SourceDocument.objects.filter(pk__in=cat["superseded_sources"]["ids"], replaces__isnull=True).delete()
        Session.objects.filter(expire_date__lt=now).delete()
        cutoff = _cutoff(now, found["policy"]["throttle_days"])
        if cutoff is not None:
            SignInThrottle.objects.filter(window_start__lt=cutoff).exclude(locked_until__gt=now).delete()
        counts = {name: {k: v for k, v in entry.items() if k not in ("ids", "paths")} for name, entry in cat.items()}
        run = RetentionRun.objects.create(operator=operator[:60], policy=found["policy"], counts=counts)
    # Files go after the database commit: a failed file removal never undoes recorded database work.
    for name in ("temp_files", "log_files", "backups"):
        for path in cat[name]["paths"]:
            Path(path).unlink(missing_ok=True)
    return run
