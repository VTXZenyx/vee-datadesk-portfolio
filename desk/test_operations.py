"""Session 17: production configuration, health probes, sanitized logs, diagnostics and retention."""
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from config.logs import JsonFormatter, Sanitize
from . import retention, services as svc
from .models import (AIProviderAttempt, AIProviderTurn, Conversation, ImportBatch, Membership, Message, Proposal,
                     RetentionRun, SourceDocument, Workspace)

ROOT = Path(__file__).resolve().parent.parent
PROD_KEY = "p" + "rodkey-" * 9 + "x7Q"


def production_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DATADESK_")}
    env.update(DATADESK_ENV="production", DATADESK_SECRET_KEY=PROD_KEY, DATADESK_ALLOWED_HOSTS="datadesk.example.test",
               DATADESK_CSRF_TRUSTED_ORIGINS="https://datadesk.example.test", DATADESK_DB_NAME="datadesk_customer",
               DATADESK_STATE=tempfile.gettempdir())
    env.update(extra)
    return env


def manage(*args, env):
    return subprocess.run([sys.executable, "manage.py", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=60)


class ProductionSettingsTests(TestCase):
    def test_deploy_check_passes_with_production_settings(self):
        result = manage("check", "--deploy", "--fail-level", "WARNING", env=production_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no issues", result.stdout)

    def test_production_refuses_weak_or_missing_configuration(self):
        cases = {
            "short secret": production_env(DATADESK_SECRET_KEY="short"),
            "wildcard host": production_env(DATADESK_ALLOWED_HOSTS="*"),
            "no hosts": production_env(DATADESK_ALLOWED_HOSTS=""),
            "http origin": production_env(DATADESK_CSRF_TRUSTED_ORIGINS="http://datadesk.example.test"),
            "bad database name": production_env(DATADESK_DB_NAME="Customer;drop"),
            "unknown environment": production_env(DATADESK_ENV="staging"),
        }
        for name, env in cases.items():
            with self.subTest(name):
                result = manage("check", env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured", result.stderr)
                self.assertNotIn(PROD_KEY, result.stderr + result.stdout)

    def test_production_never_reads_the_local_credential_file(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "settings.json").write_text(json.dumps({"secret_key": "s" * 60}))
            env = production_env(DATADESK_STATE=folder)
            env.pop("DATADESK_SECRET_KEY")
            result = manage("check", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DATADESK_SECRET_KEY", result.stderr)

    def test_secrets_can_come_from_files(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as stream:
            stream.write(PROD_KEY + "\n")
        try:
            env = production_env(DATADESK_SECRET_KEY_FILE=stream.name)
            env.pop("DATADESK_SECRET_KEY")
            result = manage("check", "--deploy", "--fail-level", "WARNING", env=env)
        finally:
            os.unlink(stream.name)
        self.assertEqual(result.returncode, 0, result.stderr)


class HealthTests(TestCase):
    def test_live_and_ready_need_no_sign_in_and_reveal_no_data(self):
        live = self.client.get("/health/live")
        self.assertEqual(live.status_code, 200)
        self.assertEqual(live.json(), {"status": "ok", "checks": {}})
        ready = self.client.get("/health/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json(), {"status": "ok", "checks": {"database": "ok", "migrations": "ok"}})
        self.assertIn("no-store", ready["Cache-Control"])
        self.assertEqual(self.client.post("/health/ready").status_code, 405)

    def test_ready_reports_database_failure(self):
        from unittest import mock
        with mock.patch("desk.health.connection.cursor", side_effect=DatabaseError("down")):
            ready = self.client.get("/health/ready")
        self.assertEqual(ready.status_code, 503)
        self.assertEqual(ready.json()["checks"], {"database": "unavailable"})


class LogSanitizerTests(TestCase):
    def record(self, message, *args, **extra):
        record = logging.LogRecord("datadesk.test", logging.WARNING, __file__, 1, message, args, None)
        for key, value in extra.items():
            setattr(record, key, value)
        Sanitize().filter(record)
        return json.loads(JsonFormatter().format(record))

    def test_credentials_query_strings_and_requests_are_removed(self):
        key = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0"
        out = self.record("failed for %s at /w/1/catalogue/?q=CANARY-SEARCH-881 password=hunter22x", key,
                          path="/w/1/assistant/?text=CANARY-TEXT", request=type("R", (), {"path": "/w/1/"})())
        text = json.dumps(out)
        for secret in (key, "CANARY-SEARCH-881", "hunter22x", "CANARY-TEXT"):
            self.assertNotIn(secret, text)
        self.assertIn("[redacted]", out["message"])
        self.assertEqual(out["path"], "/w/1/assistant/?[query removed]")
        self.assertNotIn("request", out)

    def test_exception_records_carry_type_and_location_only(self):
        try:
            raise ValueError("CANARY-FACT-2201")
        except ValueError:
            record = logging.LogRecord("datadesk.test", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
        out = json.loads(JsonFormatter().format(record))
        self.assertEqual(out["exception"], "ValueError")
        self.assertNotIn("CANARY-FACT-2201", json.dumps(out))


class Fixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user
        cls.ws = Workspace.objects.create(name="Retention works")
        cls.owner = user("ret_owner")
        cls.other = user("ret_reviewer")
        Membership.objects.create(user=cls.owner, workspace=cls.ws, role="owner")
        Membership.objects.create(user=cls.other, workspace=cls.ws, role="reviewer")


class DiagnoseTests(Fixture):
    def run_diagnose(self, *args):
        out = io.StringIO()
        code = 0
        try:
            call_command("diagnose", "--json", *args, stdout=out)
        except SystemExit as exc:
            code = exc.code
        return code, json.loads(out.getvalue())

    def test_reports_checks_without_business_data(self):
        code, data = self.run_diagnose()
        names = {row["check"]: row["state"] for row in data["checks"]}
        self.assertEqual(names["database"], "ok")
        self.assertEqual(names["migrations"], "ok")
        self.assertEqual(names["ai uncertain attempts"], "ok")
        self.assertNotIn("Retention works", json.dumps(data))
        self.assertNotIn("ret_owner", json.dumps(data))
        self.assertEqual(code, 0)

    def test_uncertain_spending_attempt_fails_the_check(self):
        conv = Conversation.objects.create(workspace=self.ws, user=self.owner, provider="openai")
        message = Message.objects.create(conversation=conv, author="employee", text="hello")
        turn = AIProviderTurn.objects.create(message=message, expires_at=timezone.now())
        AIProviderAttempt.objects.create(turn=turn, request_id=uuid.uuid4(), pricing_version="t", reserved=10,
                                         input_limit=1, output_limit=1, state="uncertain")
        code, data = self.run_diagnose()
        self.assertEqual(code, 1)
        row = next(r for r in data["checks"] if r["check"] == "ai uncertain attempts")
        self.assertEqual(row["state"], "fail")

    @override_settings(DATADESK_WORKSPACE="Missing business")
    def test_production_rules_flag_a_missing_bound_workspace(self):
        code, data = self.run_diagnose("--production")
        tenant = next(r for r in data["checks"] if r["check"] == "tenant")
        self.assertEqual(tenant["state"], "fail")
        self.assertEqual(code, 1)


class RetentionTests(Fixture):
    def old(self, model, pk, days):
        model.objects.filter(pk=pk).update(**{"updated" if model is Conversation else "created":
                                              timezone.now() - timedelta(days=days)})

    def conversation(self, days, text="CANARY-CHAT-5521"):
        conv = Conversation.objects.create(workspace=self.ws, user=self.owner, provider="local")
        message = Message.objects.create(conversation=conv, author="employee", text=text)
        Message.objects.create(conversation=conv, author="assistant", text="reply", data={"intent": "search"})
        self.old(Conversation, conv.pk, days)
        return conv, message

    def test_preview_changes_nothing_and_apply_redacts_idle_conversations(self):
        old, message = self.conversation(200)
        recent, recent_message = self.conversation(10, "recent text")
        pending = Proposal.objects.create(conversation=old, kind="field", field="grade", value="N70", origin="supplied")
        preview = retention.plan()
        self.assertEqual(preview["categories"]["conversations"]["count"], 1)
        self.assertEqual(Message.objects.get(pk=message.pk).text, "CANARY-CHAT-5521")
        self.assertFalse(RetentionRun.objects.exists())
        run = retention.apply("test operator")
        self.assertEqual(Message.objects.get(pk=message.pk).text, retention.REDACTED)
        self.assertEqual(Message.objects.filter(conversation=old, data={}).count(), 2)
        self.assertEqual(Message.objects.get(pk=recent_message.pk).text, "recent text")
        self.assertEqual(Proposal.objects.get(pk=pending.pk).status, "stale")
        self.assertIsNotNone(Conversation.objects.get(pk=old.pk).redacted_at)
        self.assertEqual(run.counts["conversations"]["messages"], 2)
        self.assertNotIn("CANARY-CHAT-5521", json.dumps(run.counts) + json.dumps(run.policy))
        # A second run finds nothing more to do.
        self.assertEqual(retention.plan()["categories"]["conversations"]["count"], 0)

    def test_messages_cited_by_a_revision_are_kept(self):
        conv, message = self.conversation(400, "rod seal grade N70")
        item = svc.create(self.owner, self.ws.pk, "RET-001", "rod")
        svc.save(self.owner, self.ws.pk, item.pk, 1, {"grade": "N70"}, False, _evidence={
            "grade": {"source": "assistant", "assistant_evidence": {"kind": "employee", "message": message.pk}}})
        retention.apply("test operator")
        self.assertEqual(Message.objects.get(pk=message.pk).text, "rod seal grade N70")
        self.assertEqual(Message.objects.get(conversation=conv, author="assistant").text, retention.REDACTED)

    def test_staged_uploads_are_deleted_but_confirmed_import_evidence_is_refused(self):
        from unittest import mock
        with mock.patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(days=90)):
            staged = ImportBatch.objects.create(workspace=self.ws, actor=self.owner, original=b"x", rows=[],
                                                sha256="a" * 64, mapping={}, profile_version="p1")
            confirmed = ImportBatch.objects.create(workspace=self.ws, actor=self.owner, original=b"y", rows=[],
                                                   sha256="b" * 64, mapping={}, profile_version="p1")
            source = SourceDocument.objects.create(workspace=self.ws, actor=self.owner, name="old.csv", sha256="c" * 64)
        ImportBatch.objects.filter(pk=confirmed.pk).update(status="confirmed")
        retention.apply("test operator")
        self.assertFalse(ImportBatch.objects.filter(pk=staged.pk).exists())
        self.assertFalse(SourceDocument.objects.filter(pk=source.pk).exists())
        self.assertTrue(ImportBatch.objects.filter(pk=confirmed.pk).exists())
        with self.assertRaises(DatabaseError), transaction.atomic():
            ImportBatch.objects.filter(pk=confirmed.pk).delete()

    def test_superseded_documents_are_kept_by_default_and_when_cited(self):
        old = SourceDocument.objects.create(workspace=self.ws, actor=self.owner, name="v1.csv", sha256="d" * 64,
                                            status="confirmed")
        cited = SourceDocument.objects.create(workspace=self.ws, actor=self.owner, name="v0.csv", sha256="e" * 64,
                                              status="confirmed")
        new = SourceDocument.objects.create(workspace=self.ws, actor=self.owner, name="v2.csv", sha256="f" * 64,
                                            status="confirmed")
        stamp = timezone.now() - timedelta(days=400)
        SourceDocument.objects.filter(pk__in=[old.pk, cited.pk]).update(superseded_by=new, superseded_at=stamp)
        conv, _ = self.conversation(1)
        Proposal.objects.create(conversation=conv, kind="field", field="grade", value="N70", origin="imported",
                                source={"document": str(cited.pk), "row": 2})
        self.assertEqual(retention.plan()["categories"]["superseded_sources"]["action"], "keep")
        retention.apply("op", {"superseded_sources_days": 365})
        self.assertFalse(SourceDocument.objects.filter(pk=old.pk).exists())
        self.assertTrue(SourceDocument.objects.filter(pk=cited.pk).exists())

    def test_retention_runs_are_append_only(self):
        run = retention.apply("op")
        with self.assertRaises(DatabaseError), transaction.atomic():
            RetentionRun.objects.filter(pk=run.pk).update(operator="someone else")
        with self.assertRaises(DatabaseError), transaction.atomic():
            RetentionRun.objects.filter(pk=run.pk).delete()

    def test_policy_validation(self):
        for bad in ({"unknown": 1}, {"conversations_days": -1}, {"logs_days": "30"}, {"backups_keep": 0},
                    {"backups_keep": None}, {"conversations_days": True}):
            with self.subTest(bad), self.assertRaises(ValueError):
                retention.policy(bad)
        self.assertIsNone(retention.policy({"conversations_days": None})["conversations_days"])

    def test_files_and_backups_keep_the_newest(self):
        with tempfile.TemporaryDirectory() as folder:
            state, backups = Path(folder), Path(folder, "backups")
            for sub in ("tmp", "logs"):
                (state / sub).mkdir()
            backups.mkdir()
            old = time.time() - 90 * 86400
            files = [state / "tmp" / "upload.part", state / "logs" / "app.log"]
            files += [backups / f"datadesk_x-2026010{i}-000000.dump.enc" for i in range(1, 10)]
            for path in files:
                path.write_text("x")
                os.utime(path, (old, old))
            fresh = state / "logs" / "today.log"
            fresh.write_text("x")
            with override_settings(STATE=state, DATADESK_BACKUP_DIR=backups):
                retention.apply("op")
            self.assertTrue(fresh.exists())
            self.assertFalse(files[0].exists())
            self.assertFalse(files[1].exists())
            self.assertEqual(len(list(backups.iterdir())), 7)

    def test_command_previews_by_default_and_needs_an_operator(self):
        self.conversation(300)
        out = io.StringIO()
        call_command("apply_retention", stdout=out)
        self.assertIn("Preview only", out.getvalue())
        self.assertFalse(RetentionRun.objects.exists())
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command("apply_retention", "--apply", stdout=io.StringIO())
        call_command("apply_retention", "--apply", "--operator", "Ops", stdout=io.StringIO())
        self.assertEqual(RetentionRun.objects.get().operator, "Ops")


class TenantBindingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user
        cls.a = Workspace.objects.create(name="Alpha Seals")
        cls.b = Workspace.objects.create(name="Beta Fasteners")
        cls.person = user("two_hats", password="correct horse battery")
        Membership.objects.create(user=cls.person, workspace=cls.a, role="owner")
        Membership.objects.create(user=cls.person, workspace=cls.b, role="owner")

    def test_bound_deployment_serves_only_its_workspace(self):
        self.client.force_login(self.person)
        with override_settings(DATADESK_WORKSPACE="Alpha Seals"):
            self.assertEqual(self.client.get(reverse("overview", args=[self.a.pk])).status_code, 200)
            for name in ("overview", "catalogue", "assistant", "knowledge", "sources", "team", "onboarding"):
                with self.subTest(name):
                    self.assertEqual(self.client.get(reverse(name, args=[self.b.pk])).status_code, 403)
            home = self.client.get("/")
            self.assertEqual(home.status_code, 200)
            self.assertNotContains(home, "Beta Fasteners")
        self.assertEqual(self.client.get(reverse("overview", args=[self.b.pk])).status_code, 200)


class CarriedLedgerTests(TestCase):
    """Session 17: a demonstration reset dropped databases and with them their spend. Dropping must carry it."""

    def test_spend_from_a_dropped_database_stays_in_the_combined_ledger(self):
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("pilot_script", ROOT / "scripts" / "pilot.py")
        pilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pilot)
        with tempfile.TemporaryDirectory() as folder:
            pilot.STATE, pilot.CARRIED = Path(folder), Path(folder) / "carried-ledgers.json"
            with mock.patch.object(pilot, "ledger", side_effect=lambda db: (92228, 0) if db == "datadesk_synthetic_x"
                                   else (0, 0)), \
                    mock.patch.object(pilot, "databases", return_value=["datadesk_synthetic_x"]):
                self.assertIsNone(pilot.carry("datadesk_synthetic_empty", "reset"))
                entry = pilot.carry("datadesk_synthetic_x", "reset")
                self.assertEqual(entry["settled"], 92228)
            with mock.patch.object(pilot, "databases", return_value=[]):
                found = pilot.ledgers()
            self.assertEqual(sum(s for s, _h in found.values()), 92228)
            self.assertEqual(oct(pilot.CARRIED.stat().st_mode & 0o777), "0o600")
