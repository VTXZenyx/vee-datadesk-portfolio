"""Set up or restart a dedicated socket-only PostgreSQL development cluster."""
import getpass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ.get("DATADESK_STATE", ROOT / ".local")).resolve()
DATA = STATE / "pgdata"
SOCKET = STATE / "socket"
PORT = "55439"


def pgtool(name, *args, **kwargs):
    bindir = os.environ.get("DATADESK_PGBIN")
    binary = str(Path(bindir) / name) if bindir else shutil.which(name)
    if not binary:
        binary = str(Path("/opt/homebrew/opt/postgresql@17/bin") / name)
    return subprocess.run([binary, *map(str, args)], **kwargs)


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["stop"]:
        if (DATA / "PG_VERSION").exists() and pgtool("pg_ctl", "-D", DATA, "status", capture_output=True).returncode == 0:
            pgtool("pg_ctl", "-D", DATA, "-m", "fast", "stop", check=True)
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: python scripts/localdb.py [stop]")
    # macOS limits Unix socket paths to 103 bytes; fail early with an actionable message.
    if len(str(SOCKET / f".s.PGSQL.{PORT}").encode()) > 103:
        raise SystemExit(
            f"The private socket path under {STATE} is too long for PostgreSQL on this system. "
            "Set DATADESK_STATE to a shorter directory and run this script again."
        )
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    SOCKET.mkdir(mode=0o700, exist_ok=True)
    admin = getpass.getuser()
    if not (DATA / "PG_VERSION").exists():
        pgtool("initdb", "-D", DATA, "-U", admin, "--auth-local=peer", "--auth-host=reject",
               "--encoding=UTF8", "--locale=C", check=True)
        with (DATA / "postgresql.conf").open("a") as config:
            socket_path = str(SOCKET).replace("'", "''")
            config.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{socket_path}'\nport = {PORT}\n")
        (DATA / "pg_hba.conf").write_text(
            f"local all {admin} peer\nlocal all all scram-sha-256\n")
    if pgtool("pg_ctl", "-D", DATA, "status", capture_output=True).returncode:
        pgtool("pg_ctl", "-D", DATA, "-l", STATE / "postgres.log", "-w", "start", check=True)
    path = STATE / "settings.json"
    keys = ("app_password", "test_password", "secret_key", "owner_password")
    if not path.exists():
        with path.open("x") as stream:
            json.dump({key: secrets.token_urlsafe(48) for key in keys}, stream)
    credentials = json.loads(path.read_text())
    if set(keys) - set(credentials):
        # Older installations predate the separate schema-owner role.
        credentials.update({key: secrets.token_urlsafe(48) for key in keys if key not in credentials})
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(credentials))
        temporary.replace(path)
    connect = dict(host=str(SOCKET), port=PORT, user=admin, autocommit=True)
    with psycopg.connect(dbname="postgres", **connect) as db:
        # Django binds parameters client-side, so a failed statement would otherwise be logged
        # with literal values (including restricted facts). Keep only the error and its detail.
        db.execute("ALTER SYSTEM SET log_min_error_statement = 'panic'")
        db.execute("SELECT pg_reload_conf()")
        # desk_owner owns the runtime schema and runs migrations. desk_app only reads and writes rows,
        # so it cannot alter, truncate or drop tables, nor disable the integrity triggers.
        for role, key, create_db in (("desk_owner", "owner_password", False), ("desk_app", "app_password", False),
                                     ("desk_test", "test_password", True)):
            if not db.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                db.execute(sql.SQL("CREATE ROLE {} LOGIN {} PASSWORD {}").format(
                    sql.Identifier(role), sql.SQL("CREATEDB" if create_db else "NOCREATEDB"),
                    sql.Literal(credentials[key])))
        for name, owner in (("datadesk", "desk_owner"), ("datadesk_checks", "desk_test")):
            if not db.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
                db.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(owner)))
            db.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(name), sql.Identifier(owner)))
            db.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
        db.execute("GRANT CONNECT ON DATABASE datadesk TO desk_app")
        # Lets the test suite prove (with SET ROLE) that a non-owner role cannot bypass integrity,
        # without inheriting any runtime privileges.
        db.execute("GRANT desk_app TO desk_test WITH INHERIT FALSE, SET TRUE")
    with psycopg.connect(dbname="datadesk", **connect) as db:
        db.execute("REASSIGN OWNED BY desk_app TO desk_owner")
        db.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        db.execute("GRANT USAGE ON SCHEMA public TO desk_app")
        db.execute("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO desk_app")
        db.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO desk_app")
        db.execute("ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO desk_app")
        db.execute("ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO desk_app")
        if db.execute("SELECT to_regclass('django_session')").fetchone()[0]:
            db.execute("GRANT DELETE ON django_session TO desk_app")
        if db.execute("SELECT to_regclass('django_migrations')").fetchone()[0]:
            db.execute("REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM desk_app")
    print("Local PostgreSQL ready. Schema owner, runtime and test roles are separate.")


if __name__ == "__main__":
    main()

