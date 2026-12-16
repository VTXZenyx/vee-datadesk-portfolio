"""Reproducible business demonstration with three fictional businesses (Session 17, Session 20).

  .venv/bin/python scripts/demo.py setup                 create the presentation databases (if missing)
  .venv/bin/python scripts/demo.py reset --yes           drop and rebuild ONLY the presentation databases
  .venv/bin/python scripts/demo.py start [--business seals|fasteners|transmission] [--port 8077] [--live]
  .venv/bin/python scripts/demo.py status                accounts file locations, record counts

Presentation databases (Session 20, the default; clean, no test artifacts, approved conventions prepared):
  seals         datadesk_synthetic_show                 Fictional Seals & Gaskets Ltd (5,000 records)
  fasteners     datadesk_synthetic_show_fasteners       Fictional Fasteners Wholesale Ltd (800 records)
  transmission  datadesk_synthetic_show_transmission    Fictional Bearings & Power Transmission Ltd


Accounts in each: demo_owner, demo_employee, demo_reviewer, demo_sales. Passwords are generated once and
kept in .local/<database>-accounts.json (mode 0600). They are never printed or committed.
The demonstration runs without any AI cost by default; --live asks for the OpenAI key at a hidden prompt
and uses the existing combined ceiling (D-161) and single-live-server lock (scripts/pilot.py).
See docs/DEMO.md for the five- and fifteen-minute scripts.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pilot  # noqa: E402

PRESENTATION = {"seals": "datadesk_synthetic_show", "fasteners": "datadesk_synthetic_show_fasteners",
                "transmission": "datadesk_synthetic_show_transmission"}
DEMO = PRESENTATION
CATALOGUE = {"seals": 5000, "fasteners": 800, "transmission": 400}


def setup_one(business):
    db = DEMO[business]
    pilot.check_name(db)
    if db not in pilot.databases():
        pilot.psql("postgres", f'CREATE DATABASE "{db}" OWNER desk_owner')
        print(f"Created {db}.")
    pilot.psql(db, f'REVOKE ALL ON DATABASE "{db}" FROM PUBLIC; GRANT CONNECT ON DATABASE "{db}" TO desk_app; '
                   "REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO desk_app; "
                   "ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO desk_app; "
                   "ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO desk_app")
    pilot.manage(db, "migrate", "--noinput", "-v", "0")
    pilot.psql(db, "GRANT DELETE ON django_session TO desk_app; REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM desk_app")
    pilot.manage(db, "check_runtime_role")
    pilot.manage(db, "seed_pilot", "--presentation", "--catalogue", str(CATALOGUE[business]))
    # Fresh bulk-loaded tables have no planner statistics; without them the first catalogue and knowledge
    # pages can take seconds per query until autovacuum runs (found in the Session 17 rehearsal).
    pilot.psql(db, "ANALYZE")


DATABASES = {"presentation": PRESENTATION}


def connections(db):
    return int(pilot.psql("postgres", f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{db}'") or 0)


def reset(args):
    if not args.yes:
        sys.exit("This drops and rebuilds the demonstration databases only:\n  " + "\n  ".join(DEMO.values())
                 + "\nRun again with --yes to confirm. No other database is touched.")
    for business in businesses(args):
        db = DEMO[business]
        if not db.startswith("datadesk_synthetic_show"):
            sys.exit("Refusing to drop a database that is not a presentation database.")
        if db in pilot.databases():
            if connections(db):
                sys.exit(f"{db} has open connections (is a demonstration server running?). Stop it first.")
            entry = pilot.carry(db, "demonstration reset")
            if entry:
                print(f"Carried NZ${entry['settled'] / 1_000_000:.6f} settled spend from {db} into the combined ledger.")
            pilot.psql("postgres", f'DROP DATABASE "{db}"')
            print(f"Dropped {db}.")
        accounts = pilot.STATE / f"{db}-accounts.json"
        # Accounts are kept, so the same sign-in details keep working after a reset.
        setup_one(business)
        print(f"Accounts unchanged: {accounts}")


def businesses(args):
    return list(DEMO) if getattr(args, "business", None) in (None, "all") else [args.business]


def status(args):
    for business, db in DATABASES["presentation"].items():
        exists = db in pilot.databases()
        records = pilot.psql(db, "SELECT count(*) FROM desk_item") if exists else "-"
        accounts = pilot.STATE / f"{db}-accounts.json"
        names = ", ".join(json.loads(accounts.read_text())) if accounts.exists() else "not created"
        print(f"{business:13} {db:40} {'ready' if exists else 'missing':8} records {records:>5}  accounts: {names}")
    print(f"Passwords: {pilot.STATE}/<database>-accounts.json (never printed).")


def start(args):
    db = DATABASES["presentation"][args.business]
    command = [sys.executable, str(ROOT / "scripts" / "pilot.py"), "start", "--db", db, "--port", str(args.port)]
    if args.live:
        command += ["--live", "--allowance", str(args.allowance), *(["--standard"] if args.standard else [])]
    print(f"Starting the {args.business} demonstration at http://127.0.0.1:{args.port}/ (Ctrl-C to stop).")
    child = subprocess.Popen(command, cwd=ROOT)
    try:
        code = child.wait()
    except KeyboardInterrupt:
        # Session 32: Control-C stops the server (it receives the same signal); no traceback from this launcher.
        try:
            code = child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.terminate()
            code = child.wait()
        print("\nDataDesk has stopped.")
        code = 0
    raise SystemExit(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("setup", "reset", "start", "status", "migrate"))
    parser.add_argument("--business", choices=("all", *DEMO), default=None)
    parser.add_argument("--port", type=int, default=8077)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--allowance", type=float, default=1.00, help="most this live server may add, in NZ$")
    parser.add_argument("--standard", action="store_true", help="half-price AI processing, about two seconds slower per reply")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if args.command == "setup":
        for business in businesses(args):
            setup_one(business)
        status(args)
    elif args.command == "reset":
        reset(args)
        status(args)
    elif args.command == "status":
        status(args)
    elif args.command == "migrate":
        # Session 23: schema upgrade only. Applies pending migrations (additive) and re-checks the runtime role;
        # nothing is dropped, reset or reseeded.
        for business in businesses(args):
            db = DATABASES["presentation"][business]
            if db not in pilot.databases():
                print(f"{db} does not exist; skipped.")
                continue
            pilot.manage(db, "migrate", "--noinput", "-v", "0")
            pilot.manage(db, "check_runtime_role")
            level = pilot.psql(db, "SELECT max(name) FROM django_migrations WHERE app='desk'")
            print(f"{db} is at {level}.")
        status(args)
    else:
        args.business = args.business if args.business not in (None, "all") else "seals"
        if args.port == 8075:
            sys.exit("Port 8075 is used by scripts/pilot.py. Choose 8076-8079.")
        start(args)


if __name__ == "__main__":
    main()
