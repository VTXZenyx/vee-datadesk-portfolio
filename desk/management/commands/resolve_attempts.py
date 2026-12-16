"""Release held provider attempts that the provider demonstrably refused before processing (D-62).

Usage (owner or operator, after checking the provider's usage page):

    DATADESK_SYNTHETIC_DB=<db> .venv/bin/python manage.py resolve_attempts --ids 54 55 --reason "HTTP 403 model access"

Only attempts in the `uncertain` state change. They become `rejected` with a zero settlement. The reservation,
request ID, pricing version and creation time stay in place for audit. Anything else is left untouched.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from desk.models import AIProviderAttempt


class Command(BaseCommand):
    help = "Mark explicitly listed uncertain provider attempts as rejected (not billed) after verification."

    def add_arguments(self, parser):
        parser.add_argument("--ids", type=int, nargs="+", required=True)
        parser.add_argument("--reason", required=True)

    def handle(self, *args, ids, reason, **options):
        if len(reason.strip()) < 8:
            raise CommandError("Give the verified reason, for example the HTTP status the provider returned.")
        with transaction.atomic():
            attempts = list(AIProviderAttempt.objects.select_for_update().filter(pk__in=ids))
            missing = set(ids) - {a.pk for a in attempts}
            if missing:
                raise CommandError(f"Unknown attempts: {sorted(missing)}")
            wrong = [a.pk for a in attempts if a.state != "uncertain"]
            if wrong:
                raise CommandError(f"Only uncertain attempts can be resolved; not: {wrong}")
            AIProviderAttempt.objects.filter(pk__in=ids).update(state="rejected", settled=0, input_tokens=0,
                                                                output_tokens=0)
        total = sum(a.reserved for a in attempts) / 1_000_000
        self.stdout.write(f"Released {len(attempts)} attempts (NZ${total:.6f} reserved) as rejected: {reason.strip()}")
