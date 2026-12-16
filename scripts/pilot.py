"""Synthetic browser pilot: isolated database, combined spending ledger and a loopback server.

  .venv/bin/python scripts/pilot.py setup              create, migrate, check and seed the pilot database
  .venv/bin/python scripts/pilot.py status             database identity, migrations and combined ledger
  .venv/bin/python scripts/pilot.py start --live       prompt (hidden) for the OpenAI key, then serve real AI
  .venv/bin/python scripts/pilot.py start              serve the assistant with DataDesk's own replies (no AI model, no cost)
  .venv/bin/python scripts/pilot.py start --manual     serve with the assistant switched off (forms only)

Default database: datadesk_synthetic_s08 (5,000 fictional items, owner + employee accounts).
The Session 07 database stays available with --db datadesk_synthetic_s07.

The key is read with getpass (no echo, never in shell history) and passed only in the environment of
the server process this script replaces itself with. It is not written to disk or logged. Stopping the
server (Ctrl-C) ends the process and the key with it. Other processes run by the same macOS user can
read a process environment; use this on a single-user Mac.

The combined application ceiling (config/live_budget.py, DATADESK_AI_CEILING_NZD, default NZ$2.00) covers every AI ledger
on this cluster. The pilot's budget is that ceiling minus what the other ledgers have settled or still hold, so allowances
are never duplicated. Nothing is spent unless you start a server with --live and type your own OpenAI key.
"""
import argparse
import fcntl
import getpass
import json
import os
import re
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from config.live_budget import CEILING, LOCK_ENV, LOCK_NAME

STATE = ROOT / ".local"
SOCKET = STATE / "socket"
PORT = "55439"
PGBIN = Path(os.environ.get("DATADESK_PGBIN", "/opt/homebrew/opt/postgresql@17/bin"))
DEFAULT_DB = "datadesk_synthetic_s08"
MINI = "gpt-5.4-mini-2026-03-17"
# Session 27 (D-166): chosen by comparison on DataDesk's own tasks (Session 27 comparison). Served with the
# provider's fast processing unless --standard is given.
MODEL = "gpt-6.1-sol"
PRICING = {"model": MINI, "version": "openai-2026-11-27-nzd-v1", "input_usd": "0.75", "cached_usd": "0.075",
           "output_usd": "4.50", "nzd_per_usd": "2.0"}
# Session 16: a stronger model for controlled comparison. Prices checked on the OpenAI model page
# (developers.openai.com/api/docs/models/gpt-5.4) on 29 November 2026; NZD/USD stays illustrative and conservative.
MODELS = {MINI: PRICING,
          "gpt-5.4": {"model": "gpt-5.4", "version": "openai-2026-11-29-nzd-v1", "input_usd": "2.50",
                      "cached_usd": "0.25", "output_usd": "15.00", "nzd_per_usd": "2.0"},
          # Session 27: enabled by the owner; prices checked on the OpenAI model pages on 10 December 2026.
          "gpt-5.5": {"model": "gpt-5.5", "version": "openai-2026-12-10-gpt55", "input_usd": "5.00",
                      "cached_usd": "0.50", "output_usd": "30.00", "nzd_per_usd": "2.0"},
          "gpt-6.1-sol": {"model": "gpt-6.1-sol", "version": "openai-2026-12-10-gpt61sol", "input_usd": "2.00",
                          "cached_usd": "0.10", "output_usd": "10.00", "nzd_per_usd": "2.0",
                          "cache_write_usd": "2.50"}}
FAST = {name: {**rates, "version": rates["version"] + "-fast", **{k: str(Decimal(v) * 2) for k, v in rates.items() if k.endswith("_usd")
                                                                 and k != "nzd_per_usd"}} for name, rates in MODELS.items()}
REASONING = {MINI: "none", "gpt-5.4": "none", "gpt-5.5": "low", "gpt-6.1-sol": "low"}      # each model's tested default
PROTECTED = ("datadesk", "datadesk_checks")


def psql(database, sql, *extra):
    result = subprocess.run([PGBIN / "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-h", SOCKET, "-p", PORT,
                             "-d", database, *extra, "-c", sql], capture_output=True, text=True)
    if result.returncode:
        sys.exit(f"PostgreSQL error: {result.stderr.strip()}")
    return result.stdout.strip()


def databases():
    return psql("postgres", "SELECT datname FROM pg_database ORDER BY 1").splitlines()


def ledger(database):
    """Settled plus held/uncertain amounts in micro-NZD, read directly from that database."""
    if psql(database, "SELECT to_regclass('desk_aiproviderattempt') IS NOT NULL") != "t":
        return 0, 0
    # Offline test fixtures (pricing version "fixture-…", patched transport, no network) are not spend.
    row = psql(database, "SELECT coalesce(sum(settled),0), coalesce(sum(reserved) FILTER (WHERE state NOT IN ('settled','rejected')),0) "
                         "FROM desk_aiproviderattempt WHERE pricing_version NOT LIKE 'fixture-%'").split("|")
    return int(row[0]), int(row[1])


CARRIED = STATE / "carried-ledgers.json"


def _read(path, what):
    """A ledger file, or [] / {} when absent. An unreadable file stops everything: spend must never be guessed."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        sys.exit(f"The {what} file {path} is unreadable. Restore it (or remove it only after reconciling the spend "
                 "it recorded) before using live AI.")


def _write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=1))
    temporary.chmod(0o600)
    temporary.replace(path)


def identity(database):
    """The database's PostgreSQL oid: a recreated database with the same name is a different ledger."""
    try:
        return psql("postgres", f"SELECT oid FROM pg_database WHERE datname = '{database}'") or ""
    except (SystemExit, OSError, subprocess.SubprocessError):
        return ""      # no reachable cluster (for example CI): the ledger falls back to the name alone


def carried():
    """Spend from databases that were dropped (for example a demonstration reset). Session 17: dropping a
    database must never remove its spend from the combined ceiling."""
    return _read(CARRIED, "carried ledger") or []


def carry(database, note):
    """Record a database's settled and held amounts before it is dropped. Returns the entry or None."""
    settled, held = ledger(database)
    if not settled and not held:
        return None
    entries = carried()
    entry = {"database": database, "settled": settled, "held": held, "note": note, "oid": identity(database),
             "when": __import__("time").strftime("%Y-%m-%dT%H:%M:%S%z")}
    entries.append(entry)
    _write(CARRIED, entries)
    return entry


def highwater_path():
    return STATE / "ledger-highwater.json"


def ledgers():
    """Every ledger that counts against the combined ceiling, as {name: (settled, held)} in micro-NZD.

    Session 18 (S18-F19): a high-water file keyed by database name and oid remembers the largest settled amount
    and the last held amount ever seen for each database, so spend survives however a database disappears
    (reset, manual DROP, failed restore). A carried entry for a database that still exists, or that the
    high-water file already remembers, is not counted twice."""
    names = [n for n in databases() if n.startswith(("test_datadesk_openai_", "datadesk_synthetic_"))]
    # Session 27.1: read side by side; one after another took 15 seconds with a few hundred local test databases.
    with ThreadPoolExecutor(8) as pool:
        found = dict(zip(names, pool.map(ledger, names)))
        oids = dict(zip(names, pool.map(identity, names)))
    marks = _read(highwater_path(), "ledger high-water") or {}
    live = set()
    for name in names:
        key = f"{name}@{oids[name]}"
        live.add(key)
        settled, held = found[name]
        before = marks.get(key, {})
        if settled or held or before:
            marks[key] = {"database": name, "settled": max(int(before.get("settled", 0)), settled), "held": held}
    if marks:
        _write(highwater_path(), marks)
    for key, mark in marks.items():
        if key not in live:
            found[f"dropped:{key}"] = (int(mark["settled"]), int(mark["held"]))
    for index, entry in enumerate(carried()):
        key = f"{entry['database']}@{entry.get('oid', '')}"
        if entry.get("oid") and (key in live or key in marks):
            continue          # still present, or already remembered by the high-water file
        found[f"carried:{entry['database']}#{index + 1}"] = (int(entry["settled"]), int(entry["held"]))
    return found


def environment(db, **extra):
    return {**os.environ, "DATADESK_SYNTHETIC_DB": db, **extra}


def manage(db, *args, **extra):
    result = subprocess.run([sys.executable, "manage.py", *args], cwd=ROOT, env=environment(db, **extra))
    if result.returncode:
        sys.exit(f"manage.py {' '.join(args)} failed.")


def check_name(db):
    if not re.fullmatch(r"datadesk_synthetic_[a-z0-9_]{1,24}", db) or db in PROTECTED:
        sys.exit("Use a dedicated datadesk_synthetic_ database name.")


def setup(args):
    check_name(args.db)
    if args.db not in databases():
        psql("postgres", f'CREATE DATABASE "{args.db}" OWNER desk_owner')
        print(f"Created {args.db} owned by desk_owner.")
    psql(args.db, f'REVOKE ALL ON DATABASE "{args.db}" FROM PUBLIC; GRANT CONNECT ON DATABASE "{args.db}" TO desk_app; '
                  "REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO desk_app; "
                  "ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO desk_app; "
                  "ALTER DEFAULT PRIVILEGES FOR ROLE desk_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO desk_app")
    manage(args.db, "migrate", "--noinput")
    psql(args.db, "GRANT DELETE ON django_session TO desk_app; REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM desk_app")
    manage(args.db, "check_runtime_role")
    manage(args.db, "seed_pilot", *(["--catalogue", str(args.catalogue)] if args.catalogue is not None else []))
    psql(args.db, "ANALYZE")  # planner statistics for freshly loaded tables (Session 17)
    status(args)


def accounts_file(db):
    return STATE / ("pilot-accounts.json" if db == "datadesk_synthetic_s07" else f"{db}-accounts.json")


def latest_migration():
    return max(p.stem for p in (ROOT / "desk" / "migrations").glob("0*.py"))


def remaining(db):
    others = {name: amounts for name, amounts in ledgers().items() if name != db}
    used = sum(settled + held for settled, held in others.values())
    return others, (CEILING - Decimal(used) / 1_000_000)


def status(args):
    check_name(args.db)
    if args.db not in databases():
        sys.exit(f"{args.db} does not exist. Run: .venv/bin/python scripts/pilot.py setup")
    print(f"Database: {args.db} (owner {psql(args.db, 'SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()')})")
    print(f"Latest migration: {psql(args.db, "SELECT max(name) FROM django_migrations WHERE app='desk'")}")
    print(f"Records: {psql(args.db, 'SELECT count(*) FROM desk_item')}")
    all_ledgers = ledgers()
    for name, (settled, held) in all_ledgers.items():
        print(f"Ledger {name}: settled NZ${Decimal(settled) / 1_000_000}, held or uncertain NZ${Decimal(held) / 1_000_000}")
    settled = Decimal(sum(s for s, _ in all_ledgers.values())) / 1_000_000
    held = Decimal(sum(h for _, h in all_ledgers.values())) / 1_000_000
    print(f"Combined ceiling NZ${CEILING}. Settled NZ${settled}, held or uncertain NZ${held}. "
          f"Remaining NZ${CEILING - settled - held}.")


def start(args):
    check_name(args.db)
    if args.db not in databases():
        sys.exit(f"{args.db} does not exist. Run: .venv/bin/python scripts/pilot.py setup")
    applied = psql(args.db, "SELECT max(name) FROM django_migrations WHERE app='desk'")
    if applied != latest_migration():
        sys.exit(f"{args.db} is at migration {applied}, the code needs {latest_migration()}. "
                 f"Run: .venv/bin/python scripts/pilot.py setup --db {args.db}")
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", args.port)) == 0:
            sys.exit(f"Port {args.port} is already in use. Choose another with --port.")
    env = environment(args.db, DATADESK_AI_PROVIDER="simulated")
    for key in ("DATADESK_OPENAI_KEY", "DATADESK_OPENAI_ENABLED", "DATADESK_OPENAI_EVAL_DB"):
        env.pop(key, None)
    if args.manual:
        env["DATADESK_AI_PROVIDER"] = "disabled"
    elif args.live:
        env = live_environment(args, evaluation=False)
    mode = "live AI" if args.live else "assistant off" if args.manual else "DataDesk replies, no AI model"
    print(f"DataDesk pilot ({mode}): http://127.0.0.1:{args.port}/")
    print(f"Sign-in details: {accounts_file(args.db)}   Stop: press Ctrl-C in this window.")
    os.chdir(ROOT)
    os.execve(sys.executable, [sys.executable, "manage.py", "runserver", f"127.0.0.1:{args.port}", "--noreload",
                               "--insecure"], env)



def live_environment(args, *, evaluation):
    lock = os.open(STATE / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"Another live DataDesk process holds the combined NZ${CEILING} spending lock.")
    others, left = remaining(args.db)
    own_settled, own_held = ledger(args.db)
    if own_held or any(held for _, held in others.values()):
        sys.exit("A live request charge is still held or uncertain. Resolve the ledger before starting another run.")
    unspent = left - Decimal(own_settled) / 1_000_000
    if unspent <= 0:
        sys.exit(f"The combined NZ${CEILING} ceiling is used up.")
    allowance = args.allowance
    if allowance is not None and (not allowance.is_finite() or not 0 < allowance <= CEILING
                                  or allowance != allowance.quantize(Decimal("0.000001"))):
        sys.exit("Use a positive allowance with at most six decimal places.")
    budget = left if allowance is None else min(left, left - unspent + allowance)
    model = getattr(args, "model", None) or MODEL
    tier = "fast" if getattr(args, "fast", False) else "default"
    reasoning = getattr(args, "reasoning", None) or REASONING[model]
    if model == "gpt-6.1-sol" and reasoning == "none":
        sys.exit("gpt-6.1-sol needs --reasoning low or medium.")
    print(f"Live OpenAI · {model} · {'fast' if tier == 'fast' else 'standard'} processing · reasoning {reasoning} · up to NZ${budget - (left - unspent)} more in this database "
          f"· combined NZ${CEILING} ceiling · zero retries", flush=True)
    if args.key_stdin:
        if sys.stdin.isatty():
            sys.exit("For a private terminal prompt, omit --key-stdin.")
        key = sys.stdin.readline(514).strip()
    else:
        if not sys.stdin.isatty():
            sys.exit("Launch from a terminal for the hidden key prompt.")
        key = getpass.getpass("OpenAI project key: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,512}", key):
        sys.exit("That does not look like an API key. Nothing was started.")

    # The application must connect to the same local cluster and database the launcher just counted.
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("DATADESK_OPENAI_", "DATADESK_DB_"))
           and name not in {"DATADESK_SYNTHETIC_DB", "DJANGO_SETTINGS_MODULE"}}
    os.set_inheritable(lock, True)
    database_key = "DATADESK_OPENAI_EVAL_DB" if evaluation else "DATADESK_SYNTHETIC_DB"
    return {**env, database_key: args.db, LOCK_ENV: str(lock), "DATADESK_STATE": str(STATE),
            "DATADESK_DB_HOST": str(SOCKET), "DATADESK_DB_PORT": PORT, "DATADESK_AI_PROVIDER": "openai",
            "DATADESK_OPENAI_ENABLED": "1", "DATADESK_OPENAI_MODEL": model, "DATADESK_OPENAI_KEY": key,
            "DATADESK_OPENAI_AGENT_REASONING": reasoning,
            "DATADESK_OPENAI_SERVICE_TIER": tier,
            "DATADESK_OPENAI_BUDGET_NZD": str(budget), "DATADESK_OPENAI_PRICING": json.dumps((FAST if tier == "fast" else MODELS)[model]),
            # Session 16: model-led turns carry instructions, tools and earlier tool results.
            "DATADESK_OPENAI_REQUEST_BYTES": "32000", "DATADESK_AI_AGENT": os.environ.get("DATADESK_AI_AGENT", "1")}


def evaluate(args):
    if not re.fullmatch(r"test_datadesk_openai_[a-z0-9_]{1,24}", args.db) or args.db not in databases():
        sys.exit("Use a dedicated, migrated test_datadesk_openai_ database.")
    applied = psql(args.db, "SELECT max(name) FROM django_migrations WHERE app='desk'")
    if applied != latest_migration():
        sys.exit(f"Apply migrations to {args.db} before running live evaluation.")
    if psql(args.db, "SELECT EXISTS (SELECT FROM desk_workspace) OR EXISTS (SELECT FROM desk_aiproviderattempt)") == "t":
        sys.exit("Use a freshly migrated empty synthetic database for each strict evaluation run.")
    env = live_environment(args, evaluation=True)
    command = [sys.executable, "manage.py", "evaluate_openai", "--execute"]
    if args.smoke_only:
        command.append("--smoke-only")
    os.chdir(ROOT)
    os.execve(sys.executable, command, env)

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("setup", "status", "start", "evaluate"))
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--port", type=int, default=8075)
    parser.add_argument("--catalogue", type=int, default=None, help="setup: number of fictional catalogue items")
    parser.add_argument("--allowance", type=Decimal, help="maximum additional NZD for this live process")
    parser.add_argument("--model", choices=sorted(MODELS), default=MODEL, help=f"live model (default: {MODEL})")
    parser.add_argument("--reasoning", choices=("none", "low", "medium"), default=None,
                        help="reasoning effort for the live conversational agent (default: the model's tested setting)")
    parser.add_argument("--standard", action="store_true", help="the provider's standard processing: half the price, about two seconds slower per reply")
    parser.add_argument("--key-stdin", action="store_true", help="accept the key from a protected input stream")
    parser.add_argument("--smoke-only", action="store_true", help="evaluate: run the two synthetic smoke cases")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="real OpenAI (prompts for the key)")
    mode.add_argument("--manual", action="store_true", help="assistant switched off")
    args = parser.parse_args()
    args.fast = args.command == "start" and not args.standard
    {"setup": setup, "status": status, "start": start, "evaluate": evaluate}[args.command](args)


if __name__ == "__main__":
    main()
