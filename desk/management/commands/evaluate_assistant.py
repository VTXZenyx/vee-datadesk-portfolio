"""Offline evaluation of retrieval, duplicate warnings, intent recognition and local latency.

Runs in a designated synthetic database (never the demo or a customer database), in a fresh
workspace built from the deterministic catalogue generator, and writes a JSON report. No AI
service is contacted: the assistant runs with DataDesk's own replies. Expected answers come from
the generator's labels (identity, injected duplicates) and the hand-labelled INTENT_CASES.
"""
import json
import random
import re
import statistics
import time
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test.utils import override_settings

from desk import catalogue, datasets, finder
from desk.ai import orchestrator
from desk.ai.engine import State
from desk.ai.intent import understand
from desk.models import Membership, Workspace


def pct(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(round(q * (len(values) - 1))))] * 1000, 1)


class Command(BaseCommand):
    help = "Evaluate the assistant offline on a fresh fictional 5,000-item workspace."

    def add_arguments(self, parser):
        parser.add_argument("--count", type=int, default=5000)
        parser.add_argument("--queries", type=int, default=200)
        parser.add_argument("--out", default="")

    def handle(self, *args, **options):
        name = connection.settings_dict["NAME"]
        if not re.fullmatch(r"datadesk_synthetic_[a-z0-9_]{1,24}", name) or not settings.DATADESK_AI_SYNTHETIC:
            raise CommandError("Run the evaluation in a designated datadesk_synthetic_ database.")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        User = get_user_model()
        ws = Workspace.objects.create(name=f"Evaluation {stamp}")
        author = User.objects.create_user(f"eval_author_{stamp}")
        owner = User.objects.create_user(f"eval_owner_{stamp}")
        Membership.objects.create(workspace=ws, user=author, role="employee",
                                  capabilities=["create", "edit", "verify", "submit"])
        Membership.objects.create(workspace=ws, user=owner, role="owner")
        started = time.monotonic()
        manifest = datasets.build_catalogue(ws, author, owner, count=options["count"])
        build_seconds = time.monotonic() - started
        rng = random.Random(20261128)
        approved = [r for r in manifest.records if r["status"] == "approved"]
        report = {"database": name, "workspace": ws.name, "records": len(manifest.records),
                  "approved": len(approved), "build_seconds": round(build_seconds, 1)}
        with override_settings(DATADESK_AI={"provider": "simulated"}):
            report["lookup"] = self.lookups(owner, ws, approved, rng, options["queries"])
            report["size_search"] = self.size_search(owner, ws, approved, rng, options["queries"])
            report["grade_search"] = self.grade_search(owner, ws, approved, rng, options["queries"])
            report["duplicates"] = self.duplicates(owner, ws, manifest)
            report["intents"] = self.intents()
            report["latency"] = self.latency(author, ws, approved, rng)
        text = json.dumps(report, indent=2, default=str)
        out = options["out"] or str(settings.STATE / f"session08-eval-{stamp}.json")
        with open(out, "w") as handle:
            handle.write(text)
        self.stdout.write(text)
        self.stdout.write(f"Report written to {out}")

    def lookups(self, user, ws, approved, rng, n):
        sample = rng.sample(approved, min(n, len(approved)))
        hits = sum(1 for r in sample if (finder.by_identifier(user, ws.pk, r["material_id"])[0] or None) and
                   finder.by_identifier(user, ws.pk, r["material_id"])[0].material_id == r["material_id"])
        return {"queries": len(sample), "exact_top1": hits}

    def size_search(self, user, ws, approved, rng, n):
        sample = rng.sample(approved, min(n, len(approved)))
        top_exact = within = 0
        for r in sample:
            nominal = r["facts"]["nominal_mm"]
            found = finder.find(user, ws.pk, finder.Criteria(family=r["family"], near=nominal))
            rows = found["results"]
            if rows and Decimal(rows[0]["dimensions"]["nominal_mm"]) == Decimal(nominal) and rows[0]["family"] == r["family"]:
                top_exact += 1
            if all(abs(Decimal(x["dimensions"]["nominal_mm"]) - Decimal(nominal)) <= finder.tolerance(Decimal(nominal))
                   for x in rows):
                within += 1
        return {"queries": len(sample), "top1_same_family_and_nominal": top_exact, "all_results_within_window": within}

    def grade_search(self, user, ws, approved, rng, n):
        sample = rng.sample(approved, min(n, len(approved)))
        hits = recall5 = 0
        for r in sample:
            facts = r["facts"]
            found = finder.find(user, ws.pk, finder.Criteria(family=r["family"], near=facts["nominal_mm"],
                                                             exact={"grade": facts["grade"]}))
            rows = found["results"]
            if rows and rows[0]["grade"] == facts["grade"] and Decimal(rows[0]["dimensions"]["nominal_mm"]) == \
                    Decimal(facts["nominal_mm"]):
                hits += 1
            if r["material_id"] in [x["material_id"] for x in rows] or found["total"] > 5:
                recall5 += 1 if r["material_id"] in [x["material_id"] for x in rows] or found["total"] > 5 else 0
        return {"queries": len(sample), "top1_grade_and_nominal": hits,
                "target_in_top5_or_more_than_5_equal_matches": recall5}

    def duplicates(self, user, ws, manifest):
        ids = {r["material_id"]: r["id"] for r in manifest.records}
        labelled = {frozenset(pair) for pair in manifest.duplicates}
        found_pairs, recall = set(), 0
        approved = [r for r in manifest.records if r["status"] == "approved"]
        for r in approved:
            flagged = catalogue.possible_duplicates(user, ws.pk, r["id"])
            for f in flagged:
                found_pairs.add(frozenset((r["material_id"], f["material_id"])))
        for pair in labelled:
            recall += 1 if pair in found_pairs else 0
        true_flags = len(found_pairs & labelled)
        return {"labelled_pairs": len(labelled), "flagged_pairs": len(found_pairs), "recalled": recall,
                "precision": round(true_flags / len(found_pairs), 3) if found_pairs else None,
                "note": "Non-duplicate approved items are generated with distinct compared facts; see docs."}

    def intents(self):
        wrong = []
        for text, expected in datasets.INTENT_CASES:
            got = understand(text, State()).intent
            if got != expected:
                wrong.append({"text": text, "expected": expected, "got": got})
        return {"cases": len(datasets.INTENT_CASES), "correct": len(datasets.INTENT_CASES) - len(wrong),
                "mistakes": wrong}

    def latency(self, user, ws, approved, rng):
        finds, turns = [], []
        for r in rng.sample(approved, 60):
            t = time.monotonic()
            finder.find(user, ws.pk, finder.Criteria(family=r["family"], near=r["facts"]["nominal_mm"]))
            finds.append(time.monotonic() - t)
        conversation = orchestrator.start(user, ws.pk)[0]
        for r in rng.sample(approved, 25):
            noun = "rod seals" if r["family"] == "rod" else "gaskets"
            t = time.monotonic()
            orchestrator.respond(user, ws.pk, conversation, f"any {noun} around {r['facts']['nominal_mm']} mm?")
            turns.append(time.monotonic() - t)
            conversation = orchestrator.start(user, ws.pk)[0] if len(turns) % 10 == 0 else conversation
        return {"search_ms": {"p50": pct(finds, .5), "p95": pct(finds, .95), "n": len(finds)},
                "assistant_turn_ms": {"p50": pct(turns, .5), "p95": pct(turns, .95), "n": len(turns),
                                      "note": "Local only. Live AI wording adds the provider round trip."}}
