"""Provision isolated, fictional employee accounts and one independently approved reference."""
import json
import os
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from desk import services
from desk.models import Item, Membership, Workspace


class Command(BaseCommand):
    help = "Provision the fictional workshop. Passwords stay in the private local state directory."

    def handle(self, *args, **options):
        credentials_file = settings.STATE / "demo-accounts.json"
        if not credentials_file.exists():
            credentials = {f"demo_{role}": secrets.token_urlsafe(20) for role in Membership.ROLES}
            with os.fdopen(os.open(credentials_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
                json.dump(credentials, out, indent=2)
        credentials = json.loads(credentials_file.read_text())
        users = {}
        with transaction.atomic():
            ws, _ = Workspace.objects.get_or_create(name="Fictional workshop")
            for role in Membership.ROLES:
                name = f"demo_{role}"
                user, created = get_user_model().objects.get_or_create(username=name)
                if created:
                    user.set_password(credentials[name])
                    user.save(update_fields=["password"])
                elif not user.check_password(credentials[name]):
                    raise CommandError("A demonstration username already exists with different credentials.")
                member, _ = Membership.objects.get_or_create(workspace=ws, user=user, defaults={"role": role})
                if member.role != role:
                    raise CommandError("A demonstration account has an unexpected role.")
                users[role] = user
            if not Item.objects.filter(workspace=ws, material_id="DEMO-REF-01").exists():
                item = services.create(users["operator"], ws.pk, "DEMO-REF-01", "rod")
                revision = services.save(users["operator"], ws.pk, item.pk, item.number, {
                    "classification": "Seal", "grade": "P7", "nominal_mm": "16.250",
                    "outer_mm": "24.000", "width_mm": "4.000",
                    "drawing": "FICT-REF", "drawing_rev": "A", "notes": "Fictional reference only",
                }, True)
                services.submit(users["operator"], ws.pk, item.pk, revision.number, _existing_catalogue=True)
                services.review(users["reviewer"], ws.pk, item.pk, revision.number, True)
        self.stdout.write(f"Fictional workspace ready. Local demo credentials: {credentials_file}")

