"""Preview or apply the data retention policy (Session 17, D-69).

  manage.py apply_retention                         preview only (the default): counts per category
  DATADESK_DB_ROLE=owner manage.py apply_retention --apply --operator "name"
                                                    apply and record an append-only RetentionRun

Deleting rows needs the schema-owner role; the web application's role cannot. Output lists counts
and identifiers, never removed content.
"""
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from desk import retention


class Command(BaseCommand):
    help = "Preview (default) or apply the configured data retention policy."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Apply the policy. Without it nothing changes.")
        parser.add_argument("--operator", default="", help="Who is applying the policy (recorded).")
        parser.add_argument("--policy", default="", help="JSON overrides for this run (otherwise DATADESK_RETENTION).")

    def handle(self, *args, **options):
        try:
            overrides = json.loads(options["policy"]) if options["policy"] else None
            preview = retention.plan(overrides)
        except (ValueError, json.JSONDecodeError) as exc:
            raise CommandError(f"Retention policy is invalid: {exc}") from exc
        self.stdout.write("Policy (provisional unless a customer policy is configured):")
        for key, value in preview["policy"].items():
            self.stdout.write(f"  {key}: {'keep' if value is None else value}")
        self.stdout.write("Categories:")
        for name, entry in preview["categories"].items():
            extra = ", ".join(f"{k} {v}" for k, v in entry.items() if k not in ("action", "count", "ids", "paths"))
            self.stdout.write(f"  {name}: {entry['action']} {entry['count']}" + (f" ({extra})" if extra else ""))
        self.stdout.write("Always retained: " + "; ".join(preview["retained"]))
        if not options["apply"]:
            self.stdout.write("Preview only. Nothing was changed. Add --apply to apply.")
            return
        if not options["operator"].strip():
            raise CommandError("Name the operator with --operator when applying.")
        try:
            run = retention.apply(options["operator"].strip(), overrides)
        except DatabaseError as exc:
            raise CommandError("The database refused the change. Run with DATADESK_DB_ROLE=owner "
                               "(the web application's role cannot delete records).") from exc
        self.stdout.write(f"Applied. Retention run {run.pk} recorded at {run.created:%Y-%m-%d %H:%M}.")
