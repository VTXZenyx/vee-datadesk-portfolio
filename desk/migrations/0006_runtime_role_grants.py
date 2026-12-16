"""Session-table cleanup needs DELETE; the runtime role must not record migrations.

Applied by the schema owner. Skipped when the runtime role does not exist (other installations)
or when migrations are (wrongly) run as the runtime role itself.
"""
from django.db import migrations

SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'desk_app') AND current_user <> 'desk_app' THEN
        GRANT DELETE ON django_session TO desk_app;
        REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM desk_app;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("desk", "0005_assistant_and_throttle"), ("sessions", "0001_initial")]
    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
