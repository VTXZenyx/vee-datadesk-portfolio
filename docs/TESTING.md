# Testing

## How to run

```sh
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.local/browsers"
uv run playwright install chromium                       # once
DATADESK_TEST_NAME=test_datadesk_checks uv run python manage.py test --noinput
uv run python manage.py check && uv run python manage.py makemigrations --check --dry-run
```

Prerequisite: `uv run python scripts/localdb.py` (the local PostgreSQL cluster and its test role). Test databases must be named
`test_datadesk_*`; they are created and destroyed by the test runner. Tests never contact an AI provider: live-model behaviour is
tested with a stubbed transport whose request bodies are captured and inspected.

## Results for this repository

| Run | Where | Tests | Result |
|---|---|---|---|
| Fresh clone of this repository, fresh database cluster, Chromium downloaded by `playwright install` | macOS (Apple silicon), PostgreSQL 17, Python 3.12 | 1,074 | All passed (174 s) |
| GitHub Actions, `Repository checks` workflow | Ubuntu, PostgreSQL 17 service, Python 3.12, no secrets | 1,074 | See the [Actions tab](https://github.com/VTXZenyx/vee-datadesk-portfolio/actions/workflows/checks.yml) |

The same 1,074 tests pass in the private development repository from which this version was prepared. This repository leaves out
only development evaluation scripts, internal reports and process files, none of which the test suite uses.

## What the suite covers

| Area | Examples |
|---|---|
| Domain rules | Required fields, unknown and not-applicable markers, conflicts (outer diameter ≤ nominal), dependent values, description length, identifier preservation (leading zeros, case, Unicode) |
| Workflow | Create → save → verify per value → submit → approve or return → export; returned revisions; concurrent saves and approvals |
| Separation of duties | Authors and submitters can never approve; governance requests need a different decider |
| Integrity | Append-only triggers refuse `UPDATE`/`DELETE`; the runtime role cannot alter, truncate or disable triggers |
| Authorisation | Every route, as every role and as a member of another business, for reading and changing |
| Confidentiality | Customer pages and every part of customer workbooks scanned for private values; serialised AI request bodies scanned for planted canaries, including a path that deliberately skips masking |
| Assistant | Search phrasings, follow-ups, comparisons, plans with calculations, references, combined values in one message, supplier rows, refusals of unsafe actions, frozen phrasing sets run offline and with a stubbed model |
| Duplicates and shared descriptions | Exact technical duplicates refused; shared descriptions flagged, confirmed and recorded; withdrawn products and other businesses ignored |
| Excel | Import mapping and diagnostics, malformed and oversized workbooks, formula characters, export layouts, workbook drift |
| Operations | Production settings (`check --deploy`), backups and restore fingerprints, retention, logging without query strings |
| Browser (Chromium) | The complete variant journey, verification controls, keyboard use, phone width, a fictional 35-field product family |

## Evaluation of the assistant (historical)

During development, the live assistant was measured on frozen sets of previously unseen fictional requests. The last
measurement (December 2026) completed 73 of 82 tasks (89%). The sets and grading were designed by the development process
itself, not by an independent evaluator, and the measurement was not repeated for this release. The evaluation scripts are not
part of this repository.
