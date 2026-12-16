"""Create a reproducible fictional catalogue workspace for demonstrations.

    python manage.py generate_catalogue --records 5000 --seed 42

Creates (or reuses, if empty) the workspace "Synthetic catalogue", gives the four demo accounts
the same roles there, and inserts the records. Refuses to add to a non-empty workspace so runs
stay reproducible.
"""
import time

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from desk import synthetic
from desk.models import Item, Membership, Workspace


class Command(BaseCommand):
    help = "Generate a deterministic fictional catalogue in its own workspace."

    def add_arguments(self, parser):
        parser.add_argument("--records", type=int, default=5000)
        parser.add_argument("--seed", type=int, default=42)
        parser.add_argument("--workspace", default="Synthetic catalogue")

    def handle(self, *args, records, seed, workspace, **options):
        if not 1 <= records <= 20000:
            raise CommandError("Choose between 1 and 20000 records.")
        users = {role: get_user_model().objects.filter(username=f"demo_{role}").first()
                 for role in ("operator", "reviewer", "publisher", "steward")}
        if not all(users.values()):
            raise CommandError("Run `manage.py seed_demo` first; the demo accounts author the records.")
        with transaction.atomic():
            ws, _ = Workspace.objects.get_or_create(name=workspace)
            if Item.objects.filter(workspace=ws).exists():
                raise CommandError(f"Workspace '{workspace}' already has records. Use another --workspace name.")
            for role, user in users.items():
                Membership.objects.get_or_create(workspace=ws, user=user, defaults={"role": role})
            started = time.perf_counter()
            manifest = synthetic.generate(ws, users["operator"], users["reviewer"], records, seed)
        self.stdout.write(f"Created {len(manifest.records)} fictional records ({len(manifest.duplicates)} labelled "
                          f"duplicate pairs) in '{workspace}' with seed {seed} in {time.perf_counter() - started:.1f} s.")
