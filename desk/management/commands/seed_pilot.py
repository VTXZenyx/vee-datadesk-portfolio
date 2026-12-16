"""Provision a synthetic browser pilot workspace. Refuses to run outside a datadesk_synthetic_ database.

Session 07 databases (`datadesk_synthetic_s07`) keep their four single-role accounts and ten records.
Newer pilot databases get a small-business setup: one owner and one employee account, and the
deterministic fictional catalogue from `desk.datasets` (about 5,000 items by default).
Passwords are generated once and kept in .local/<database>-accounts.json (mode 0600), never printed.
"""
import json
import os
import re
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from desk import datasets, pilot
from desk.access import EMPLOYEE_DEFAULT, PRESETS
from desk.models import Item, Membership, Workspace

COMPANY = "Fictional Seals & Gaskets Ltd"
ACCOUNTS = {"pilot_owner": ("owner", []), "pilot_employee": ("employee", list(EMPLOYEE_DEFAULT))}


def _credentials(path, names):
    if not path.exists():
        fresh = {name: secrets.token_urlsafe(15) for name in names}
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            json.dump(fresh, out, indent=2)
    return json.loads(path.read_text())


def _user(username, password):
    user, created = get_user_model().objects.get_or_create(username=username)
    if created:
        user.set_password(password)
        user.save(update_fields=["password"])
    elif not user.check_password(password):
        raise CommandError(f"{username} exists with different credentials.")
    return user


class Command(BaseCommand):
    help = "Create fictional pilot accounts and records. Passwords stay in .local/, never on screen."

    def add_arguments(self, parser):
        parser.add_argument("--catalogue", type=int, default=5000, help="number of fictional catalogue items")
        parser.add_argument("--demo", action="store_true",
                            help="business demonstration accounts (owner, employee, reviewer, sales) and documents")
        parser.add_argument("--presentation", action="store_true",
                            help="Session 20: a demonstration without test artifacts (datadesk_synthetic_show* only)")

    def handle(self, *args, **options):
        name = connection.settings_dict["NAME"]
        if not re.fullmatch(r"datadesk_synthetic_[a-z0-9_]{1,24}", name) or not settings.DATADESK_AI_SYNTHETIC:
            raise CommandError("The pilot seed only runs against a designated datadesk_synthetic_ database.")
        if name == "datadesk_synthetic_s07":
            return self.session07(name)
        if options["presentation"]:
            if not name.startswith("datadesk_synthetic_show"):
                raise CommandError("Presentation data is only seeded into datadesk_synthetic_show* databases.")
            datasets.INTERNAL_NOTE = "Internal: confirm mould availability with production before reordering."
            self.demo(name, options)
            return self.presentation_knowledge(name)
        if options["demo"]:
            return self.demo(name, options)
        if name.endswith("_transmission"):
            return self.transmission(name, options)
        if "fasteners" in name:
            return self.fasteners(name, options)
        path = settings.STATE / f"{name}-accounts.json"
        credentials = _credentials(path, ACCOUNTS)
        with transaction.atomic():
            workspace, _ = Workspace.objects.get_or_create(name=COMPANY)
            if "ai_share" not in workspace.policy:
                # Fictional pilot data: the owner allows dimensions, grades and classifications for AI help.
                workspace.policy = {**workspace.policy, "ai_share": ["classification", "dimensions", "grade"],
                                    "version": 1}
                workspace.save(update_fields=["policy"])
            users = {}
            for username, (role, caps) in ACCOUNTS.items():
                users[role] = _user(username, credentials[username])
                Membership.objects.get_or_create(workspace=workspace, user=users[role],
                                                 defaults={"role": role, "capabilities": caps})
            created = 0
            if not Item.objects.filter(workspace=workspace).exists() and options["catalogue"]:
                manifest = datasets.build_catalogue(workspace, users["employee"], users["owner"],
                                                    count=options["catalogue"])
                created = len(manifest.records)
        self.stdout.write(f"Pilot workspace “{COMPANY}” ready in {name}: {created} new fictional records. "
                          f"Sign-in details: {path}")

    DEMO_ACCOUNTS = {"demo_owner": ("owner", []), "demo_employee": ("employee", list(EMPLOYEE_DEFAULT)),
                     "demo_reviewer": ("employee", list(PRESETS["Reviewer"])), "demo_sales": ("employee", ["export"])}

    def presentation_knowledge(self, name):
        """Session 20: approved conventions to show, and observed patterns still waiting as learning examples.
        Seals only: the rod seal code pattern and the U-cup wording are approved by the reviewer; everything
        else the analysis finds stays proposed for the owner to demonstrate."""
        from desk import knowledge
        from desk.models import KnowledgeItem
        if "fasteners" in name or name.endswith("_transmission"):
            return
        owner = get_user_model().objects.get(username="demo_owner")
        reviewer = get_user_model().objects.get(username="demo_reviewer")
        workspace = Membership.objects.get(user=owner).workspace_id
        if KnowledgeItem.objects.filter(workspace_id=workspace).exists():
            return
        knowledge.analyse(owner, workspace)
        for item in KnowledgeItem.objects.filter(workspace_id=workspace, status="proposed"):
            if (item.kind == "code" and item.family == "rod") or (
                    item.kind == "term" and "u-cup" in str(item.payload).casefold()):
                knowledge.approve(reviewer, workspace, item.pk)
        self.stdout.write("Presentation conventions approved: rod seal code pattern, U-cup rod seal wording.")

    def demo(self, name, options):
        """Session 17: one fictional business per database with clearly named demonstration accounts."""
        from desk import families, sources, transmission
        business = "transmission" if name.endswith("_transmission") else "fasteners" if "fasteners" in name else "seals"
        path = settings.STATE / f"{name}-accounts.json"
        credentials = _credentials(path, self.DEMO_ACCOUNTS)
        company = {"seals": COMPANY, "fasteners": datasets.FASTENER_COMPANY, "transmission": transmission.COMPANY}[business]
        documents = {"seals": ["supplier-rodseals.csv", "supplier-gaskets.csv"],
                     "fasteners": ["fasteners-supplier-spec.csv"], "transmission": ["transmission-supplier.csv"]}[business]
        with transaction.atomic():
            workspace, _ = Workspace.objects.get_or_create(name=company)
            users = {}
            for username, (role, caps) in self.DEMO_ACCOUNTS.items():
                users[username] = _user(username, credentials[username])
                Membership.objects.get_or_create(workspace=workspace, user=users[username],
                                                 defaults={"role": role, "capabilities": caps})
            created = 0
            if not Item.objects.filter(workspace=workspace).exists():
                employee, owner = users["demo_employee"], users["demo_owner"]
                if business == "seals":
                    workspace.policy = {**workspace.policy, "ai_share": ["classification", "dimensions", "grade"],
                                        "version": 1}
                    workspace.save(update_fields=["policy"])
                    created = len(datasets.build_catalogue(workspace, employee, owner,
                                                           count=options["catalogue"]).records)
                elif business == "fasteners":
                    families.install(workspace.pk, families.TEMPLATES["fasteners"])
                    workspace.refresh_from_db()
                    # Session 18 (D-76): the demonstration owner shares customer-visible fastener fields with the AI.
                    workspace.policy = {**workspace.policy, "ai_share": ["configured", "dimensions"], "version": 1}
                    workspace.save(update_fields=["policy"])
                    created = len(datasets.build_fasteners(workspace, employee, owner,
                                                           count=min(options["catalogue"], 800)).records)
                else:
                    created = transmission.seed(workspace.pk, employee, owner, min(options["catalogue"], 400))
                    workspace.refresh_from_db()
                    # Like the fastener business: only dimensions may be used for AI help (Session 17 fix:
                    # without a policy the demonstration never used AI).
                    workspace.policy = {**workspace.policy, "ai_share": ["configured", "dimensions"],
                                        "version": workspace.policy.get("version", 1)}
                    workspace.save(update_fields=["policy"])
                for document in documents:
                    clean = settings.BASE_DIR / "fixtures" / "presentation" / document
                    data = (clean if options.get("presentation") and clean.exists()
                            else settings.BASE_DIR / "fixtures" / document).read_bytes()
                    staged = sources.stage(users["demo_employee"], workspace.pk, document, data)
                    sources.confirm(users["demo_employee"], workspace.pk, staged.pk)
        self.stdout.write(f"Demonstration business “{company}” ready in {name}: {created} new fictional records. "
                          f"Accounts: {', '.join(self.DEMO_ACCOUNTS)}. Passwords: {path}")

    def session07(self, name):
        accounts = settings.STATE / "pilot-accounts.json"
        credentials = _credentials(accounts, [f"pilot_{role}" for role in pilot.ROLES])
        users = {}
        with transaction.atomic():
            workspace, _ = Workspace.objects.get_or_create(name=pilot.WORKSPACE)
            for role in pilot.ROLES:
                username = f"pilot_{role}"
                users[role] = _user(username, credentials[username])
                member, _ = Membership.objects.get_or_create(workspace=workspace, user=users[role],
                                                             defaults={"role": role})
                if member.role != role:
                    raise CommandError(f"{username} has an unexpected role.")
            created = pilot.seed(workspace, users)
        self.stdout.write(f"Pilot workspace ready in {name}: {created} new fictional records. Sign-in details: {accounts}")

    def fasteners(self, name, options):
        """Fictional Business B: a fasteners wholesaler with its own families, policy and accounts."""
        from desk import families
        accounts = {"fast_owner": ("owner", []),
                    "fast_employee": ("employee", ["create", "edit", "verify", "submit", "import",
                                                    "propose_knowledge"]),
                    "fast_sales": ("employee", ["export"])}
        path = settings.STATE / f"{name}-accounts.json"
        credentials = _credentials(path, accounts)
        with transaction.atomic():
            workspace, _ = Workspace.objects.get_or_create(name=datasets.FASTENER_COMPANY)
            if not workspace.policy.get("families"):
                families.install(workspace.pk, families.TEMPLATES["fasteners"])
                workspace.refresh_from_db()
                # A stricter owner: only dimensions may be used for AI help; grades and materials stay local.
                workspace.policy = {**workspace.policy, "ai_share": ["dimensions"], "version": 1}
                workspace.save(update_fields=["policy"])
            users = {}
            for username, (role, caps) in accounts.items():
                users[username] = _user(username, credentials[username])
                Membership.objects.get_or_create(workspace=workspace, user=users[username],
                                                 defaults={"role": role, "capabilities": caps})
            created = 0
            if not Item.objects.filter(workspace=workspace).exists():
                created = len(datasets.build_fasteners(workspace, users["fast_employee"], users["fast_owner"],
                                                       count=min(options["catalogue"], 800)).records)
        self.stdout.write(f"“{datasets.FASTENER_COMPANY}” ready in {name}: {created} new fictional records. "
                          f"Sign-in details: {path}")


    def transmission(self, name, options):
        from desk import sources, transmission

        accounts = {"drive_owner": ("owner", []), "drive_employee": ("employee", list(EMPLOYEE_DEFAULT)),
                    "drive_sales": ("employee", ["export"])}
        path = settings.STATE / f"{name}-accounts.json"
        credentials = _credentials(path, accounts)
        with transaction.atomic():
            workspace, _ = Workspace.objects.get_or_create(name=transmission.COMPANY)
            users = {}
            for username, (role, caps) in accounts.items():
                users[username] = _user(username, credentials[username])
                Membership.objects.get_or_create(workspace=workspace, user=users[username],
                                                 defaults={"role": role, "capabilities": caps})
            created = 0
            if not workspace.policy.get("families"):
                created = transmission.seed(workspace.pk, users["drive_employee"], users["drive_owner"],
                                            options["catalogue"])
                path_to_source = settings.BASE_DIR / "fixtures" / "transmission-supplier.csv"
                source = sources.stage(users["drive_employee"], workspace.pk, path_to_source.name,
                                       path_to_source.read_bytes())
                sources.confirm(users["drive_employee"], workspace.pk, source.pk)
        self.stdout.write(f"“{transmission.COMPANY}” ready in {name}: {created} new fictional records. "
                          f"Sign-in details: {path}")
