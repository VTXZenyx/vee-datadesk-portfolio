"""Unauthenticated health probes for a process supervisor or reverse proxy (Session 17, D-67).

/health/live   the process answers (no database access).
/health/ready  the database answers as the runtime role and no migration is pending.

Responses contain only status words; never counts, names, versions or business data.
"""
import logging

from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

log = logging.getLogger("datadesk.health")


def _reply(status, checks, code):
    response = JsonResponse({"status": status, "checks": checks}, status=code)
    response["Cache-Control"] = "no-store"
    return response


@never_cache
@require_GET
def live(request):
    return _reply("ok", {}, 200)


def readiness():
    checks = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = "ok"
    except DatabaseError:
        checks["database"] = "unavailable"
        return checks
    try:
        executor = MigrationExecutor(connection)
        pending = executor.migration_plan(executor.loader.graph.leaf_nodes())
        checks["migrations"] = "pending" if pending else "ok"
    except DatabaseError:
        checks["migrations"] = "unknown"
    return checks


@never_cache
@require_GET
def ready(request):
    checks = readiness()
    good = all(value == "ok" for value in checks.values())
    if not good:
        log.warning("readiness failed", extra={"event": "health.not_ready", "detail": ",".join(
            f"{k}={v}" for k, v in checks.items())})
    return _reply("ok" if good else "unavailable", checks, 200 if good else 503)
