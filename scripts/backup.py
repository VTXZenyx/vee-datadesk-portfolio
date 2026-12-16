"""Encrypted backup, verified restore and timed recovery drills for one DataDesk database.

  .venv/bin/python scripts/backup.py new-key PATH          create a random backup key file (0600); keep it
                                                           OUTSIDE the repository and outside the backup folder
  .venv/bin/python scripts/backup.py backup DB             write <backups>/<DB>-<time>.dump.enc + .json manifest
  .venv/bin/python scripts/backup.py verify FILE           check the manifest and authentication tag, no restore
  .venv/bin/python scripts/backup.py restore FILE TARGET   restore into a NEW database (never over an existing one)
  .venv/bin/python scripts/backup.py drill DB              timed exercise: backup -> decrypt -> restore into a scratch
                                                           database -> compare content and behaviour -> drop scratch

The key comes from DATADESK_BACKUP_KEY_FILE. Session 18 (D-79), format 2: AES-256-GCM from the maintained
`cryptography` library (PyCA), one authenticated cipher instead of a hand-assembled construction. The key is
derived from the key file with HKDF-SHA256; each backup has a random 96-bit nonce; the manifest's identifying
fields are bound as associated data, so changing the file, the manifest or the key is detected before any
restore. pg_dump streams straight into the cipher: no unencrypted copy is written to disk while backing up.
Format 1 backups (OpenSSL AES-256-CBC + HMAC-SHA256, Session 17) can still be verified and restored.
Without a key, `backup` writes an unencrypted .dump and says so (local development only).

A database dump contains every stored file (imports, exports, supplier documents are database
rows), approvals, audit history and knowledge. Secrets are not in the database and must be
backed up through the secret store. These backups stay on this machine: this is NOT an off-site
backup until copies are shipped to separate storage and a restore from there is exercised.
"""
import argparse
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = Path(os.environ.get("DATADESK_STATE", ROOT / ".local")).resolve()
SOCKET = os.environ.get("DATADESK_DB_HOST", str(STATE / "socket"))
PORT = os.environ.get("DATADESK_DB_PORT", "55439")
PGBIN = Path(os.environ.get("DATADESK_PGBIN", "/opt/homebrew/opt/postgresql@17/bin"))
OPENSSL = os.environ.get("DATADESK_OPENSSL", "openssl")
FOLDER = Path(os.environ.get("DATADESK_BACKUP_DIR", STATE / "backups"))
ITERATIONS = 600_000
CIPHER = f"aes-256-cbc/pbkdf2-sha256-{ITERATIONS}+hmac-sha256"      # format 1 (read only)
CIPHER_V2 = "aes-256-gcm/hkdf-sha256"
MAGIC = b"DDBK2\n"
CHUNK = 1 << 20
PROTECTED = ("postgres", "template0", "template1")


def run(*args, **kw):
    return subprocess.run([str(a) for a in args], check=True, capture_output=True, text=True, **kw).stdout


def pg(tool, *args, **kw):
    return run(PGBIN / tool, "-h", SOCKET, "-p", PORT, *args, **kw)


def databases():
    return set(pg("psql", "-X", "-At", "-d", "postgres", "-c", "SELECT datname FROM pg_database").split())


def key_material():
    path = os.environ.get("DATADESK_BACKUP_KEY_FILE", "")
    if not path:
        return None
    key = Path(path)
    if key.resolve().is_relative_to(ROOT) or key.resolve().is_relative_to(FOLDER.resolve()):
        sys.exit("Keep the backup key outside the repository and outside the backup folder.")
    if key.stat().st_mode & 0o077:
        sys.exit("The backup key file must be readable only by its owner (chmod 600).")
    secret = key.read_bytes().strip()
    if len(secret) < 32:
        sys.exit("The backup key file is too short.")
    return key, secret


def gcm_key(secret):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"datadesk-backup-v2").derive(secret)


def bound(manifest):
    """The manifest fields the authentication tag covers (associated data)."""
    return json.dumps({k: manifest.get(k) for k in ("database", "created", "migration", "format", "cipher", "nonce")},
                      sort_keys=True).encode()


def encrypt_stream(source, target, secret, manifest):
    """Encrypt `source` (a binary stream) into `target` with AES-256-GCM. Returns (plain sha256, tag hex)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    nonce = secrets.token_bytes(12)
    manifest.update(cipher=CIPHER_V2, nonce=nonce.hex())
    encryptor = Cipher(algorithms.AES(gcm_key(secret)), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(bound(manifest))
    plain = hashlib.sha256()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(MAGIC)
        for block in iter(lambda: source.read(CHUNK), b""):
            plain.update(block)
            out.write(encryptor.update(block))
        out.write(encryptor.finalize())
    return plain.hexdigest(), encryptor.tag.hex()


def decrypt_file(source, target, secret, manifest):
    """Decrypt into `target` and check the tag. Raises on any change to the file, the manifest or the key;
    the partial output is deleted, so nothing unauthenticated is ever restored."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decryptor = Cipher(algorithms.AES(gcm_key(secret)),
                       modes.GCM(bytes.fromhex(manifest["nonce"]), bytes.fromhex(manifest["tag"]))).decryptor()
    decryptor.authenticate_additional_data(bound(manifest))
    plain = hashlib.sha256()
    try:
        with open(source, "rb") as stream, open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                                                "wb") as out:
            if stream.read(len(MAGIC)) != MAGIC:
                raise InvalidTag()
            for block in iter(lambda: stream.read(CHUNK), b""):
                data = decryptor.update(block)
                plain.update(data)
                out.write(data)
            decryptor.finalize()
    except InvalidTag:
        Path(target).unlink(missing_ok=True)
        return None
    return plain.hexdigest()


def mac_key(secret):
    return hashlib.pbkdf2_hmac("sha256", secret, b"datadesk-backup-mac-v1", ITERATIONS)


def digest(path, key=None):
    h = hmac.new(key, digestmod=hashlib.sha256) if key else hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def new_key(path):
    target = Path(path)
    if target.resolve().is_relative_to(ROOT):
        sys.exit("Create the key outside the repository.")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(secrets.token_urlsafe(48))
    print(f"Backup key created at {target}. Store a copy in the customer's secret store; "
          "without it the encrypted backups cannot be restored.")


def backup(database):
    if database in PROTECTED or database not in databases():
        sys.exit("Choose an existing DataDesk database.")
    FOLDER.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    plain = FOLDER / f"{database}-{stamp}.dump"
    started = time.monotonic()
    migration = pg("psql", "-X", "-At", "-d", database, "-c",
                   "SELECT max(name) FROM django_migrations WHERE app='desk'").strip()
    manifest = {"database": database, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "migration": migration,
                "format": "pg_dump custom"}
    material = key_material()
    if material is None:
        pg("pg_dump", "-Fc", "-f", plain, database)
        os.chmod(plain, 0o600)
        manifest.update(encrypted=False, plain_sha256=digest(plain))
        target = plain
        print("WARNING: no DATADESK_BACKUP_KEY_FILE set; this backup is NOT encrypted (local development only).")
    else:
        _key_path, secret = material
        target = plain.with_suffix(".dump.enc")
        dump = subprocess.Popen([str(PGBIN / "pg_dump"), "-h", SOCKET, "-p", PORT, "-Fc", database],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            plain_sha, tag = encrypt_stream(dump.stdout, target, secret, manifest)
        finally:
            dump.stdout.close()
            error = dump.stderr.read().decode(errors="replace")
            code = dump.wait()
        if code != 0:
            target.unlink(missing_ok=True)
            sys.exit(f"pg_dump failed ({code}): {error.strip()[:300]}")
        manifest.update(encrypted=True, plain_sha256=plain_sha, tag=tag)
    manifest["seconds"] = round(time.monotonic() - started, 2)
    manifest["bytes"] = target.stat().st_size
    side = Path(f"{target}.json")
    side.write_text(json.dumps(manifest, indent=1))
    os.chmod(side, 0o600)
    print(f"Backup written: {target} ({manifest['bytes']} bytes, {manifest['seconds']} s)")
    return target


def verify(path):
    """Check the authentication tag (encrypted) or checksum (plain). Returns the manifest."""
    target = Path(path)
    manifest = json.loads(Path(f"{target}.json").read_text())
    if manifest.get("encrypted"):
        material = key_material()
        if material is None:
            sys.exit("Set DATADESK_BACKUP_KEY_FILE to verify an encrypted backup.")
        if manifest.get("cipher") == CIPHER_V2:
            with tempfile.TemporaryDirectory(prefix="datadesk-verify-") as scratch:
                os.chmod(scratch, 0o700)
                checked = decrypt_file(target, Path(scratch) / "verify.dump", material[1], manifest)
            if checked is None or checked != manifest["plain_sha256"]:
                sys.exit("Backup authentication FAILED: the file, its manifest or the key is wrong. Do not restore it.")
        elif not hmac.compare_digest(digest(target, mac_key(material[1])), manifest["hmac_sha256"]):
            sys.exit("Backup authentication FAILED: the file was changed or the key is wrong. Do not restore it.")
    elif digest(target) != manifest["plain_sha256"]:
        sys.exit("Backup checksum FAILED. Do not restore it.")
    print(f"Backup verified: {target.name} (migration {manifest['migration']})")
    return manifest


def restore(path, target_db):
    """Restore into a new database owned by desk_owner, with the runtime grants from the dump."""
    if target_db in databases():
        sys.exit(f"{target_db} already exists. Restore only into a new database; never over live data.")
    manifest = verify(path)
    source = Path(path)
    with tempfile.TemporaryDirectory(prefix="datadesk-restore-") as scratch:
        os.chmod(scratch, 0o700)
        plain = source
        if manifest.get("encrypted"):
            key_path, secret = key_material()
            plain = Path(scratch) / "restore.dump"
            if manifest.get("cipher") == CIPHER_V2:
                checked = decrypt_file(source, plain, secret, manifest)
                if checked is None:
                    sys.exit("Backup authentication FAILED during decryption. Nothing was restored.")
            else:
                run(OPENSSL, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-md", "sha256", "-iter", ITERATIONS,
                    "-in", source, "-out", plain, "-pass", f"file:{key_path}")
            if digest(plain) != manifest["plain_sha256"]:
                sys.exit("Decrypted content does not match the manifest.")
        pg("psql", "-X", "-q", "-d", "postgres", "-c", f'CREATE DATABASE "{target_db}" OWNER desk_owner')
        pg("psql", "-X", "-q", "-d", target_db, "-c",
           f'REVOKE ALL ON DATABASE "{target_db}" FROM PUBLIC; GRANT CONNECT ON DATABASE "{target_db}" TO desk_app; '
           "REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO desk_app;")
        pg("pg_restore", "--no-owner", "--role=desk_owner", "--exit-on-error", "-d", target_db, plain)
    # pg_restore does not gather planner statistics; without them the first pages are slow (Session 17).
    pg("psql", "-X", "-q", "-d", target_db, "-c", "ANALYZE")
    print(f"Restored into {target_db}.")


def restore_check(database):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DATADESK_OPENAI")}
    env.update(DATADESK_SYNTHETIC_DB=database, DATADESK_AI_PROVIDER="simulated")
    env.pop("DATADESK_ENV", None)
    return json.loads(run(sys.executable, ROOT / "manage.py", "restore_check", cwd=ROOT, env=env))


def drill(database, keep=False):
    """One timed recovery exercise. RTO here = decrypt + restore + verification on this machine."""
    if not database.startswith("datadesk_synthetic_"):
        sys.exit("Drills run on fictional datadesk_synthetic_ databases only.")
    before = restore_check(database)
    started = time.monotonic()
    path = backup(database)
    backed = time.monotonic()
    scratch = f"datadesk_synthetic_restore_{int(time.time())}"[:43]
    try:
        restore(path, scratch)
        restored = time.monotonic()
        after = restore_check(scratch)
        checked = time.monotonic()
        same = before == after
        differences = sorted(k for k in before["tables"] if before["tables"][k] != after["tables"].get(k))
        behaviour = before["behaviour"] == after["behaviour"] and before["exports"] == after["exports"]
        result = {
            "database": database, "when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "backup": Path(path).name,
            "encrypted": str(path).endswith(".enc"), "backup_s": round(backed - started, 2),
            "restore_s": round(restored - backed, 2), "verify_s": round(checked - restored, 2),
            "rto_s": round(checked - backed, 2), "rpo_at_backup_s": 0, "identical": same,
            "tables_compared": len(before["tables"]), "table_differences": differences,
            "behaviour_identical": behaviour, "exports_verified": after["exports"]["verified"],
            "export_mismatches": after["exports"]["mismatched"], "readiness": after["readiness"],
        }
    finally:
        if not keep:
            pg("psql", "-X", "-q", "-d", "postgres", "-c", f'DROP DATABASE IF EXISTS "{scratch}"')
    log = FOLDER / "drills.jsonl"
    with log.open("a") as stream:
        stream.write(json.dumps(result) + "\n")
    os.chmod(log, 0o600)
    print(json.dumps(result, indent=1))
    if not (same and behaviour):
        sys.exit("Drill FAILED: restored content or behaviour differs.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("new-key").add_argument("path")
    sub.add_parser("backup").add_argument("database")
    sub.add_parser("verify").add_argument("file")
    r = sub.add_parser("restore")
    r.add_argument("file")
    r.add_argument("target")
    d = sub.add_parser("drill")
    d.add_argument("database")
    d.add_argument("--keep", action="store_true", help="Keep the scratch database for inspection.")
    args = parser.parse_args()
    if args.command == "new-key":
        new_key(args.path)
    elif args.command == "backup":
        backup(args.database)
    elif args.command == "verify":
        verify(args.file)
    elif args.command == "restore":
        restore(args.file, args.target)
    else:
        drill(args.database, args.keep)


if __name__ == "__main__":
    main()
