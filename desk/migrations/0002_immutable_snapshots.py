from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("desk", "0001_initial")]
    operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION desk_prevent_snapshot_change() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Historical revisions and approvals are append-only';
            END;
            $$;
            CREATE TRIGGER desk_revision_immutable BEFORE UPDATE OR DELETE ON desk_revision
                FOR EACH ROW EXECUTE FUNCTION desk_prevent_snapshot_change();
            CREATE TRIGGER desk_approval_immutable BEFORE UPDATE OR DELETE ON desk_approval
                FOR EACH ROW EXECUTE FUNCTION desk_prevent_snapshot_change();
            """,
            """
            DROP TRIGGER desk_approval_immutable ON desk_approval;
            DROP TRIGGER desk_revision_immutable ON desk_revision;
            DROP FUNCTION desk_prevent_snapshot_change();
            """,
        )
    ]

