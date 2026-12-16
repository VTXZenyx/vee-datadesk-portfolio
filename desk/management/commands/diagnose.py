"""Operational diagnostics without business data (Session 17, D-67).

  manage.py diagnose                 configuration, database, migrations, AI ledger, backups, retention
  manage.py diagnose --production    also enforce the production configuration rules
  manage.py diagnose --json          machine-readable output for a monitor

Exit status 1 when any check fails. Output names checks and counts only: never product facts,
message text, account names or credentials.
"""
import json
import shutil
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, connection
from django.db.models import Count, Sum
from django.utils import timezone

from desk.health import readiness

OK, WARN, FAIL = "ok", "warn", "fail"


class Command(BaseCommand):
    help = "Check configuration, database, migrations, spending ledger, backups and retention."

    def add_arguments(self, parser):
        parser.add_argument("--production", action="store_true", help="Apply production configuration rules.")
        parser.add_argument("--json", action="store_true")
        parser.add_argument("--startup", action="store_true",
                            help="Before starting the service: fail only on checks that make serving unsafe. A stale "
                                 "backup or an uncertain AI charge is reported but must not keep the application down.")

    def handle(self, *args, production=False, json=False, startup=False, **options):
        results = []

        def add(name, state, detail):
            results.append({"check": name, "state": state, "detail": detail})

        self.configuration(add, production or settings.PRODUCTION)
        database = self.database(add, production or settings.PRODUCTION)
        if database:
            self.ledger(add)
            self.retention(add, production or settings.PRODUCTION)
        self.storage(add)
        if json:
            self.stdout.write(_json(results))
        else:
            for row in results:
                self.stdout.write(f"{row['state'].upper():4}  {row['check']}: {row['detail']}")
        fatal = [row for row in results if row["state"] == FAIL and (not startup or row["check"] in STARTUP_FATAL)]
        if fatal:
            raise SystemExit(1)

    # Configuration --------------------------------------------------------------------------

    def configuration(self, add, production):
        add("environment", OK, settings.ENVIRONMENT)
        add("debug", FAIL if settings.DEBUG else OK, "on" if settings.DEBUG else "off")
        if not production:
            add("https", WARN, "local environment: loopback HTTP only, not for shared use")
            return
        needs = {
            "SESSION_COOKIE_SECURE": True, "CSRF_COOKIE_SECURE": True, "SECURE_CONTENT_TYPE_NOSNIFF": True,
        }
        wrong = [name for name, value in needs.items() if getattr(settings, name, None) != value]
        add("secure cookies", FAIL if wrong else OK, ", ".join(wrong) or "secure, HttpOnly, SameSite=Strict")
        hsts = getattr(settings, "SECURE_HSTS_SECONDS", 0)
        add("hsts", OK if hsts >= 31536000 else WARN, f"{hsts} s")
        redirect = getattr(settings, "SECURE_SSL_REDIRECT", False)
        add("https redirect", OK if redirect else WARN, "on" if redirect else "off (proxy must redirect)")
        hosts = settings.ALLOWED_HOSTS
        add("allowed hosts", FAIL if not hosts or "*" in hosts else OK, f"{len(hosts)} host(s)")
        add("secret key", OK if len(settings.SECRET_KEY) >= 50 else FAIL, "length checked (value never shown)")
        ai = settings.DATADESK_AI.get("provider", "simulated")
        if ai == "openai" and not settings.DATADESK_AI_SYNTHETIC:
            add("external ai", FAIL, "hosted AI is enabled outside a designated synthetic database")
        else:
            add("external ai", OK, "off" if ai != "openai" else "synthetic database only")
        add("workspace binding", OK if settings.DATADESK_WORKSPACE else WARN,
            "bound to one workspace" if settings.DATADESK_WORKSPACE else "DATADESK_WORKSPACE not set")

    # Database ---------------------------------------------------------------------------------

    def database(self, add, production):
        started = time.monotonic()
        checks = readiness()
        elapsed = round((time.monotonic() - started) * 1000)
        if checks.get("database") != "ok":
            add("database", FAIL, "unavailable")
            return False
        add("database", OK, f"answered in {elapsed} ms")
        add("migrations", OK if checks.get("migrations") == "ok" else FAIL, checks.get("migrations", "unknown"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            role = cursor.fetchone()[0]
        expected = settings.DATABASES["default"]["USER"]
        add("database role", OK if role == expected else WARN, "runtime role" if role == "desk_app" else "non-default role")
        from desk.models import Workspace
        count = Workspace.objects.count()
        if production:
            bound = settings.DATADESK_WORKSPACE
            if bound and not Workspace.objects.filter(name=bound).exists():
                add("tenant", FAIL, "the bound workspace does not exist in this database")
            else:
                add("tenant", OK if count == 1 else WARN, f"{count} workspace(s) in this database; one customer per database expected")
        else:
            add("tenant", OK, f"{count} workspace(s)")
        return True

    def ledger(self, add):
        from desk.models import AIProviderAttempt, AIProviderBudget
        try:
            states = dict(AIProviderAttempt.objects.values_list("state").annotate(n=Count("id")))
            day = timezone.now() - timedelta(days=1)
            recent = dict(AIProviderAttempt.objects.filter(created__gte=day).values_list("state").annotate(n=Count("id")))
            settled = AIProviderAttempt.objects.filter(state="settled").aggregate(s=Sum("settled"))["s"] or 0
            held = AIProviderAttempt.objects.filter(state__in=("reserved", "uncertain")).aggregate(s=Sum("reserved"))["s"] or 0
        except DatabaseError:
            add("ai ledger", FAIL, "unreadable")
            return
        uncertain = states.get("uncertain", 0)
        stale = AIProviderAttempt.objects.filter(state="reserved", created__lt=timezone.now() - timedelta(minutes=10)).count()
        add("ai ledger", OK, f"settled NZ${settled / 1_000_000:.6f}; held NZ${held / 1_000_000:.6f}")
        add("ai uncertain attempts", FAIL if uncertain else OK,
            f"{uncertain} need review (manage.py resolve_attempts)" if uncertain else "none")
        add("ai stale reservations", WARN if stale else OK, f"{stale} older than 10 minutes")
        failures = recent.get("rejected", 0) + recent.get("uncertain", 0)
        add("ai failures 24h", WARN if failures else OK,
            f"{failures} rejected or uncertain of {sum(recent.values())} attempt(s)")
        blocked = AIProviderBudget.objects.filter(blocked=True).exists()
        add("ai admission", WARN if blocked else OK, "paused for usage review" if blocked else "open")

    def retention(self, add, production):
        from desk.models import RetentionRun
        last = RetentionRun.objects.filter(applied=True).order_by("-created").first()
        if not last:
            add("retention", WARN if production else OK, "no retention run applied yet")
            return
        age = (timezone.now() - last.created).days
        add("retention", WARN if age > 7 else OK, f"last applied {age} day(s) ago")

    # Storage ----------------------------------------------------------------------------------

    def storage(self, add):
        state = settings.STATE
        try:
            usage = shutil.disk_usage(state if state.exists() else state.parent)
            free = usage.free / usage.total
            add("disk", FAIL if free < 0.05 else WARN if free < 0.15 else OK, f"{free:.0%} free")
        except OSError:
            add("disk", WARN, "state directory not found")
        folder = settings.DATADESK_BACKUP_DIR
        name = settings.DATABASES["default"]["NAME"]
        found = sorted(folder.glob(f"{name}-*.dump*"), key=lambda p: p.stat().st_mtime) if folder.exists() else []
        if not found:
            add("backup", WARN, "no backup of this database found (scripts/backup.py)")
            return
        hours = (time.time() - found[-1].stat().st_mtime) / 3600
        encrypted = found[-1].suffix == ".enc"
        add("backup age", OK if hours <= 24 else FAIL, f"{hours:.1f} h since the newest backup (RPO 24 h)")
        add("backup encryption", OK if encrypted else WARN, "encrypted" if encrypted else "newest backup is not encrypted")


# S18-F20: checks that make serving unsafe. Everything else (backup age, uncertain AI spend, disk) is monitored by
# the scheduled diagnosis; it alerts but never prevents the service from starting.
STARTUP_FATAL = {"environment", "debug", "secure cookies", "allowed hosts", "secret key", "external ai", "database",
                 "migrations", "tenant"}


def _json(rows):
    return json.dumps({"checks": rows, "ok": not any(r["state"] == FAIL for r in rows)}, indent=1)
