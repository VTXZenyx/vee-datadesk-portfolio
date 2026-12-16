"""Report whether the runtime database role is unable to bypass integrity protections.

Read-only: it inspects privileges and ownership; it never attempts a destructive statement.
Exit status 1 if any check fails.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

PROTECTED = ("desk_revision", "desk_approval", "desk_export", "desk_audit", "desk_importbatch", "desk_item",
             "desk_retirement", "desk_productissue", "desk_issueevent", "desk_duplicatedecision",
             "desk_productrelation", "desk_exportprofile")


class Command(BaseCommand):
    help = "Verify the runtime role cannot alter, truncate or drop protected tables or their triggers."

    def handle(self, *args, **options):
        failures = []
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            user = cursor.fetchone()[0]
            self.stdout.write(f"Connected as {user}")
            cursor.execute("SELECT has_schema_privilege('public', 'CREATE')")
            if cursor.fetchone()[0]:
                failures.append("runtime role can create objects in the public schema")
            for table in PROTECTED:
                cursor.execute("SELECT pg_get_userbyid(relowner) = current_user FROM pg_class WHERE relname = %s", [table])
                if cursor.fetchone()[0]:
                    failures.append(f"runtime role owns {table} (could disable or drop its triggers)")
                cursor.execute("SELECT has_table_privilege(%s, 'TRUNCATE'), has_table_privilege(%s, 'DELETE'), "
                               "has_table_privilege(%s, 'TRIGGER'), has_table_privilege(%s, 'SELECT')",
                               [table] * 4)
                truncate, delete, trigger, select = cursor.fetchone()
                for flag, name in ((truncate, "TRUNCATE"), (delete, "DELETE"), (trigger, "TRIGGER")):
                    if flag:
                        failures.append(f"runtime role has {name} on {table}")
                if not select:
                    failures.append(f"runtime role cannot read {table}")
            cursor.execute("SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                           "WHERE NOT t.tgisinternal AND t.tgenabled = 'O' AND c.relname LIKE 'desk_%%'")
            self.stdout.write(f"Enabled integrity triggers: {cursor.fetchone()[0]}")
        for failure in failures:
            self.stderr.write(f"FAIL: {failure}")
        if failures:
            raise CommandError(f"{len(failures)} privilege check(s) failed.")
        self.stdout.write("OK: the runtime role cannot alter, truncate, delete from or drop protected tables.")
