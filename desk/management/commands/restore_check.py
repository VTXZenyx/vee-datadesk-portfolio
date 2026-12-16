"""Fingerprint a DataDesk database's content and behaviour for restore verification (Session 17).

  manage.py restore_check            JSON: table fingerprints, export-file integrity, behaviour probes

Run it against the source and the restored copy; the outputs must be identical. Fingerprints are
MD5 digests over ordered rows (content comparison, not a security control). Output contains
digests and counts only, never business values.
"""
import hashlib
import json

from django.core.management.base import BaseCommand
from django.db import connection

from desk.health import readiness

TABLES = {
    "auth_user": "id::text || username || password || is_active::text",
    "desk_workspace": "id::text || name || policy::text",
    "desk_membership": "id::text || user_id::text || workspace_id::text || role || capabilities::text",
    "desk_item": "id::text || workspace_id::text || material_id || family || number::text || status",
    "desk_revision": "id::text || item_id::text || number::text || facts::text || evidence::text || verified::text",
    "desk_approval": "id::text || revision_id::text || reviewer_id::text",
    "desk_export": "id::text || approval_id::text || audience || sha256 || reconciled::text",
    "desk_audit": "id::text || item_id::text || kind || number::text",
    "desk_importbatch": "id::text || sha256 || status",
    "desk_knowledgeitem": "id::text || kind || key || status || version::text || payload::text",
    "desk_knowledgeversion": "id::text || number::text || snapshot::text",
    "desk_familyversion": "id::text || key || version::text || definition::text",
    "desk_sourcedocument": "id::text || sha256 || status || rows::text || coalesce(superseded_by_id::text, '')",
    "desk_conversation": "id::text || coalesce(redacted_at::text, '')",
    "desk_message": "id::text || conversation_id::text || author || text",
    "desk_proposal": "id::text || field || value || status",
    "desk_aiproviderattempt": "id::text || state || coalesce(settled::text, '') || reserved::text",
    # Session 25 (T09): the Session 22-23 governance records are part of the restore comparison.
    "desk_retirement": "id::text || item_id::text || action || reason || status || coalesce(replacement_id::text, '') "
                       "|| coalesce(decided_by_id::text, '')",
    "desk_productissue": "id::text || item_id::text || category || severity || status || fingerprint || "
                         "coalesce(resolution, '')",
    "desk_issueevent": "id::text || issue_id::text || from_status || to_status || actor_id::text",
    "desk_productrelation": "id::text || item_id::text || other_id::text || kind || status",
    "desk_duplicatedecision": "id::text || item_id::text || other_id::text || decision || fingerprint",
    "desk_exportprofile": "id::text || key || version::text || audience || family || columns::text || status",
}


class Command(BaseCommand):
    help = "Print a content and behaviour fingerprint for comparing a database with its restored copy."

    def handle(self, *args, **options):
        result = {"readiness": readiness(), "tables": {}, "exports": {}, "behaviour": {}}
        with connection.cursor() as cursor:
            for table, expression in TABLES.items():
                cursor.execute(f"SELECT count(*), coalesce(md5(string_agg({expression}, ',' ORDER BY id)), '') "
                               f"FROM {table}")
                count, digest = cursor.fetchone()
                result["tables"][table] = {"rows": count, "md5": digest}
            cursor.execute("SELECT sha256, payload FROM desk_export ORDER BY id")
            good = bad = 0
            for stored, payload in cursor.fetchall():
                if hashlib.sha256(bytes(payload)).hexdigest() == stored:
                    good += 1
                else:
                    bad += 1
            result["exports"] = {"verified": good, "mismatched": bad}
        result["behaviour"] = self.behaviour()
        self.stdout.write(json.dumps(result, sort_keys=True, indent=1))

    def behaviour(self):
        """Run real services as each workspace's owner: catalogue, released records, descriptions,
        permissions and export retrieval must work after a restore."""
        from django.core.exceptions import PermissionDenied

        from desk import access, catalogue, knowledge, services
        from desk.models import Export, Membership
        found = {}
        for member in Membership.objects.filter(role="owner").select_related("user", "workspace").order_by("id"):
            user, ws = member.user, member.workspace_id
            rows = catalogue.search(user, ws, catalogue.CatalogueQuery())
            released = catalogue.released_revisions(ws)
            sample = released.order_by("item__material_id").first()
            description = ""
            if sample is not None and sample.item.family in knowledge.FAMILY_WORDS:
                description = knowledge.describe(ws, sample.item.family, sample.facts)[0]["short"]
            export = Export.objects.filter(approval__revision__item__workspace_id=ws).order_by("id").first()
            export_ok = None
            if export is not None:
                # Authorization path of a download without its audit side effect (read-only check).
                try:
                    allowed = services._export(user, ws, export.pk)
                    export_ok = hashlib.sha256(bytes(allowed.payload)).hexdigest() == allowed.sha256
                except (PermissionDenied, Exception):  # noqa: BLE001 - reported, never raised
                    export_ok = "not available to owner"
            outsider = Membership.objects.exclude(workspace_id=ws).select_related("user").first()
            isolated = True
            if outsider is not None and not Membership.objects.filter(user=outsider.user, workspace_id=ws).exists():
                isolated = not access.can(outsider.user, ws, "view")
            found[str(member.pk)] = {
                "catalogue_total": rows["count"],
                "released": released.count(),
                "description_md5": hashlib.md5(description.encode()).hexdigest(),
                "export_file_matches": export_ok,
                "foreign_account_blocked": isolated,
            }
        return found
