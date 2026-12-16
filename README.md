# VEE DataDesk — AI-Assisted Industrial Product Data Management

[![Repository checks](https://github.com/VTXZenyx/vee-datadesk-portfolio/actions/workflows/checks.yml/badge.svg)](https://github.com/VTXZenyx/vee-datadesk-portfolio/actions/workflows/checks.yml)

An independently developed research prototype exploring how artificial intelligence, structured data management and
controlled business workflows can improve industrial product-data operations.

![The DataDesk assistant planning a new rod seal from an approved one, with each value's source beside the conversation](docs/screenshots/05-variant-plan.png)

> **Status:** working research prototype, demonstrated with fictional data only. It is not a commercial product, has not
> been independently security-audited, has no customers and is not approved for real customer data. See
> [Development status](#development-status) and [Known limitations](docs/LIMITATIONS.md).

## Contents

[Overview](#overview) · [The problem](#the-industrial-business-problem) · [Capabilities](#main-capabilities) ·
[Screenshots](#screenshots) · [Example workflow](#example-product-creation-workflow) · [Architecture](#architecture-overview) ·
[Technology](#technology-stack) · [Hybrid AI](#hybrid-ai-and-deterministic-validation) · [Provenance](#evidence-provenance) ·
[Confidentiality and approval](#confidentiality-and-approval-design) · [Excel](#excel-compatibility) ·
[Testing](#testing-methodology) · [Fictional businesses](#fictional-demonstration-environments) · [Setup](#prerequisites-and-setup) ·
[AI modes](#offline-and-optional-live-ai-modes) · [Limitations](#known-limitations) · [Status](#development-status) ·
[Author](#author) · [Licence and use](#licence-and-use)

## Overview

DataDesk is a web application for the people who keep an industrial company's product catalogue correct: the employees
who create product records, the colleagues who approve them, the sales staff who send product lists to customers and the
owner who decides how the business describes its products.

It combines four ideas:

1. **A structured product catalogue** in PostgreSQL, with every change stored as an append-only revision.
2. **An assistant you can talk to in ordinary workshop language** ("make a new one based on the first one, but 1 mm
   wider"). It finds products, compares them and prepares new records. It runs fully offline on DataDesk's own
   deterministic interpreter, and can optionally use a large language model to read less familiar wording.
3. **Evidence for every value.** Each technical value records where it came from: an approved product, a calculation, the
   employee's own message or a row in a supplier document. Nothing the assistant suggests is saved until a person applies it,
   and nothing is released until a person verifies each value and someone else approves it.
4. **Confidentiality by design.** Drawings, suppliers, costs and internal notes never appear in customer workbooks.
   Product codes, drawings and suppliers are masked before anything is sent to an AI provider, and one final check refuses
   any outgoing request that still contains a private value.

## The industrial business problem

Consider a fictional distributor of seals, fasteners or bearings with several thousand catalogue items. Product records are
kept in spreadsheets and an ERP system. When a customer asks for "the same seal as last time but 1 mm wider", an experienced
employee:

- searches for the closest existing product, usually by remembering a code;
- copies its values into a new row, then edits the one that changes;
- checks the drawing or supplier sheet for the new size;
- writes a short customer description, often limited to 40 characters;
- asks a colleague to check it, usually informally;
- exports a product list for the customer, taking care not to include costs or supplier codes.

Each step is a chance to copy the wrong value, lose track of where a number came from, or send internal information to a
customer. Knowledge of naming conventions lives in a few people's heads. A general-purpose chatbot does not fix this. It
can invent specifications, it has no access to the approved records, and sending the catalogue to it would disclose
confidential data.

DataDesk explores a different design: **the software keeps the facts, the rules and the approvals; the AI only helps
understand what the employee means.**

## Main capabilities

| Area | What it does |
|---|---|
| Catalogue search | Search by code, type, material or size; ranges ("between 15 and 25 mm"); nearest sizes; follow-ups that keep earlier criteria ("only the U-cup ones") |
| Comparison | Side-by-side comparison of two to four products; identical values are stated once, differences are highlighted; no suitability opinions |
| Assistant | Ordinary-language conversation about products, plans and missing information, in a business's own vocabulary |
| Product plans | A new product "based on" an approved one: copied values, calculated changes (4 mm + 1 mm), the next free code, and what is still needed |
| Product creation and editing | Grouped forms with required details first; long families fold optional details away; values typed, applied or imported |
| Evidence and sources | Every value shows its source; verification records who checked it without replacing the source |
| Missing-information assistance | "What is still missing before this can be approved?" names the exact fields and next step |
| Verification and approval | Per-value verification, then independent approval; the author can never approve their own work |
| Duplicates and shared descriptions | Exact technical duplicates are refused; products that share a customer description are flagged, confirmed and recorded |
| Business knowledge | DataDesk finds naming and description habits in approved records; a person decides whether they become company conventions |
| Business setup | Product families with typed fields, units, choices, dependencies and visibility (customer-visible, internal, restricted); versioned |
| Excel | Import existing spreadsheets with column matching and row-level diagnostics; export customer and internal workbooks through approved layouts |
| Supplier evidence | Supplier CSV/PDF sheets as evidence; superseded issues tracked; never treated as approved data |
| Activity and history | Append-only history of every save, verification, submission, approval, export and download |
| Roles | Owner, employee, reviewer and sales (export only), plus finer capabilities per person |

## Screenshots

All screenshots show the final application with fictional data.

| | |
|---|---|
| ![Overview](docs/screenshots/01-overview.png) **Overview** — work waiting for each person | ![Assistant search](docs/screenshots/02-assistant-search.png) **Assistant** — a search in ordinary language |
| ![Comparison](docs/screenshots/04-comparison.png) **Comparison** — recorded differences, no opinions | ![Provenance](docs/screenshots/06-verify-provenance.png) **Provenance** — every value with its source, verified one by one |
| ![Review](docs/screenshots/08-review-approval.png) **Independent review** — sources, shared description and history | ![Business setup](docs/screenshots/09-business-setup.png) **Business setup** — families, visibility and AI sharing |

More in [docs/screenshots](docs/screenshots) and the [demonstration guide](docs/DEMONSTRATION.md).

## Example product-creation workflow

The fictional seals business, without any AI model (DataDesk's own interpreter):

1. **Employee:** *Do we have any U-cup rod seals for a 22 mm rod?* → approved seals around 22 mm, closest first.
2. *Make a new one based on the first one, but 1 mm wider* → a plan: width 5 mm, **calculated from 4 mm (00002182 · revision
   1) + 1 mm**; classification and grade copied; sizes kept only when asked.
3. **Keep 00002182's other sizes** → **Use the next free code, RS-108567** → **Apply selected**. A draft exists; every value
   is still unverified.
4. *Drawing reference DRW-22295, revision A* → both values suggested from one message → **Apply selected**.
5. **Verify all shown values…** lists each value and its source → **Confirm**.
6. The draft shares its customer description ("Rod seal V75 22 mm") with 00002182, because seal width is staff-only. DataDesk
   says so, lists what differs, and asks the employee to confirm **This is a separate product**. The confirmation is
   recorded for the reviewer.
7. **Reviewer:** checks the sources and approves. The employee could not.
8. **Sales:** **Generate export** → a customer workbook with the code, classification, grade, nominal size and two
   descriptions. No width, drawing, supplier, note or cost.

The same software runs the fasteners and bearings businesses with their own product families. See the
[demonstration guide](docs/DEMONSTRATION.md).

## Architecture overview

One Django application ("modular monolith") with server-rendered pages, a PostgreSQL database and an assistant package.
Authoritative facts, validation, permissions, approvals and exports live in one service layer; the pages and the
assistant only propose.

```mermaid
flowchart LR
    U["Employee, reviewer, sales, owner<br/>(browser)"] --> V["Django views and templates<br/>(server-rendered)"]
    V --> S["Service layer<br/>validation · permissions · revisions · approvals · exports"]
    V --> A["Assistant<br/>deterministic interpreter · plans · proposals"]
    A -->|"proposals only"| S
    A -.->|"optional, masked"| L["Language model provider<br/>(OpenAI Responses API)"]
    S --> D[("PostgreSQL 17<br/>append-only revisions<br/>integrity triggers")]
    S --> X["Excel workbooks<br/>import · export"]
```

Details, data model and the reasons behind the main decisions: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Technology stack

| Layer | Choice | Why |
|---|---|---|
| Language and framework | Python 3.12, Django 5.2 LTS | Mature authentication, forms, migrations and templates; long-term support |
| Database | PostgreSQL 17 | Transactions, JSON fields, check constraints and triggers that enforce append-only history |
| Pages | Server-rendered HTML, CSS and a small JavaScript file | No single-page framework; works on a phone; easy to audit |
| Excel | openpyxl, defusedxml | Read and write `.xlsx` safely (no formulas or macros executed) |
| AI (optional) | OpenAI Responses API through a small adapter | Structured outputs validated by DataDesk; replaceable behind one interface |
| Tests | Django test runner on PostgreSQL, Playwright with Chromium | Real database behaviour and real browser journeys |
| Packaging | uv with a lockfile | Reproducible installs |
| Production template | Gunicorn, WhiteNoise, Caddy, systemd | A documented single-server deployment template (not deployed) |

About 32,000 lines of application Python (21,000 of them in the assistant), 16,000 lines of tests, 30 templates and 20
migrations.

## Hybrid AI and deterministic validation

DataDesk decides and acts locally. A language model, when enabled, only **reads** a masked version of the employee's
message and returns structured operations, such as "change the width by +1 mm on the referenced product". DataDesk then:

- checks every operation against the employee's actual words, so a number the model returns must appear in the message;
- resolves references against the approved catalogue itself;
- performs every calculation in decimal arithmetic (4 + 1 = 5, never "about 5");
- validates units, choices, dependencies and family rules;
- turns the result into **proposals**, each bound to its evidence, which a person applies or dismisses.

Without a model, DataDesk's own interpreter handles the same requests, with plainer wording working best. The assistant is
built so that a wrong reading leads to a question or a refusal, never to a silently wrong value: it never invents
specifications, suitability or equivalence. See [Hybrid assistant](docs/ARCHITECTURE.md#5-hybrid-assistant).

## Evidence provenance

Every saved value carries a structured source, shown in plain words everywhere it appears:

| Source | Shown as |
|---|---|
| Copied from an approved product | Copied from 00002182 · revision 1 |
| Calculated from a reference | Calculated from 4 mm (00002182 · revision 1) + 1 mm |
| Kept from a reference on request | Kept the same as 00002182 · revision 1 |
| The employee's message | From employee_ben's assistant message (· read by AI, when the model read it) |
| A supplier document | Supplier document supplier-rodseals.csv · row 4 |
| Typed into the form | Employee entry |
| Verified | … · verified by employee_ben |

When the employee applies a proposal, the evidence is re-derived from DataDesk's records and re-checked; a reference that
changed in the meantime is refused. Verification is per value, and changing a value makes it unverified again.

## Confidentiality and approval design

- **Field visibility** is part of each product family: *customer-visible*, *internal* or *restricted* (for example cost).
  Customer pages and workbooks are built from customer-visible fields only. Unknown fields default to restricted.
- **Outbound AI boundary.** Only fields the owner chose to share are sent, after masking codes, drawings, suppliers, notes and
  file names. A final check compares every serialised request with the business's private identifiers and refuses to send
  on a match. Tests scan the actual request bodies for planted values.
- **Spending control.** Each live request is priced and reserved before it is sent, under a combined ceiling, with zero
  automatic retries.
- **Separation of duties.** Anyone who authored or submitted a revision cannot approve it; the service refuses, not just the
  page. Approvals pin the knowledge and family versions they were made under.
- **Append-only records.** Revisions, approvals, audit events, duplicate decisions and export files are protected by database
  triggers. The web application connects as a role that cannot alter, truncate or delete them.
- **Business isolation.** Every query is scoped to the signed-in member's business; a route-by-route test proves another
  business's records are never served or changed.

More: [docs/SECURITY.md](docs/SECURITY.md). These are design controls verified by the project's own tests, not an
independent security audit.

## Excel compatibility

- **Import**: an existing workbook is read, each column matched to a field, every row checked, and problems explained
  before anything is saved. Imported rows become unverified records that still need verification and approval.
- **Export**: approved revisions only, as customer or internal workbooks, through the standard layout or owner-defined,
  reviewer-approved layouts. A layout can only rename and order fields the audience may already receive. Descriptive text
  and headings may not start with spreadsheet formula characters. Every file is fingerprinted, its download recorded, and its contents can be marked as
  checked.

## Testing methodology

- The automated suite runs on **PostgreSQL** (never SQLite) and includes **Chromium browser journeys** through Playwright:
  the complete variant workflow, verification controls, keyboard use and a fictional 35-field product family.
- Integrity: append-only triggers, the runtime role's missing privileges, concurrency (two people saving or approving at
  once), backup and restore fingerprints.
- Authorisation: every route as every role, and as a member of another business.
- Confidentiality: serialised AI request bodies scanned for planted private values; customer workbooks checked in every
  package part.
- Assistant: frozen sets of phrasings with expected values, run offline and with a stubbed model response; a regression
  test for each defect found.
- Static checks: compile, Django system and production-deployment checks, missing migrations, lockfile, credential patterns.

The public repository's own test count and its latest results are in [docs/TESTING.md](docs/TESTING.md). GitHub Actions runs
the full suite on every push without any API key. Tests never contact an AI provider.

During development the live assistant was measured on previously unseen fictional tasks. The last such measurement
(December 2026) completed **73 of 82 (89%)**. It was designed and graded during development, not by an independent
evaluator, and it was not repeated for this release.

## Fictional demonstration environments

Three invented businesses with generated catalogues and supplier documents. No real company, customer or supplier data is
included.

| Business | Catalogue | Shows |
|---|---|---|
| Fictional Seals & Gaskets Ltd | 5,000 rod seals and gaskets (built-in families) | Variants by calculation, drawings, supplier sheets, shared customer descriptions |
| Fictional Fasteners Wholesale Ltd | 800 bolts, nuts and washers (configured families) | Business-defined families, an ERP-style spreadsheet import |
| Fictional Bearings & Power Transmission Ltd | A small catalogue of bearings, housings and pulleys | Dependent dimensions, trade terms (C3 clearance) |

Each comes with four accounts (`demo_owner`, `demo_employee`, `demo_reviewer`, `demo_sales`) whose passwords are generated
on your machine during setup.

## Prerequisites and setup

Requirements: macOS or Linux, Python 3.12, [uv](https://docs.astral.sh/uv/), and PostgreSQL 17 server programs (`initdb`,
`pg_ctl`, `psql`). On macOS: `brew install postgresql@17`. Elsewhere, set `DATADESK_PGBIN` to the folder that holds them
(for example `/usr/lib/postgresql/17/bin`).

```sh
git clone https://github.com/VTXZenyx/vee-datadesk-portfolio.git
cd vee-datadesk-portfolio
uv sync --locked                                   # Python dependencies from the lockfile
uv run python scripts/localdb.py                   # a private PostgreSQL cluster in .local/ with fresh random credentials
uv run python scripts/demo.py setup                # the three fictional businesses and their demonstration accounts
uv run python scripts/demo.py start --business seals --port 8077
```

Open <http://127.0.0.1:8077/>. The generated passwords are in `.local/datadesk_synthetic_show-accounts.json` (fasteners:
`…_show_fasteners…`, bearings: `…_show_transmission…`). They are never printed. Stop with Control-C. On macOS,
`scripts/DataDesk Demo.command` does the same from Finder.

The database listens on a Unix socket only (no network port). Everything DataDesk creates stays in `.local/`, which Git ignores.

Run the tests:

```sh
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.local/browsers"
uv run playwright install chromium
DATADESK_TEST_NAME=test_datadesk_checks uv run python manage.py test --noinput
```

## Offline and optional live AI modes

| Mode | How | Cost |
|---|---|---|
| **Offline (default)** | `scripts/demo.py start` | None. DataDesk's own interpreter; no network requests |
| Live AI (optional) | `scripts/demo.py start --live --allowance 0.50` and type **your own** OpenAI API key at the hidden prompt | Paid by you to OpenAI, within the allowance and the combined ceiling |

No key is included, and none is needed for anything except the live mode. The key is read without echo, kept only in the
server process's memory, and never written to disk or logs. The combined ceiling defaults to NZ$2.00 in ledger units and can
be changed with `DATADESK_AI_CEILING_NZD`. Live mode uses the model configured in `scripts/pilot.py`; check that your OpenAI
project can use it and review the provider's pricing first. There is no hosted version of DataDesk and no shared AI service.

## Known limitations

The main ones, in full in [docs/LIMITATIONS.md](docs/LIMITATIONS.md):

- Unfamiliar wording is not always understood, especially without the AI model; plainer phrasing works better.
- It has been used only with fictional data, by its developer, in supervised demonstrations. Real employees have not yet used it
  with their own wording and data.
- Two products may share a customer description (confirmed and recorded, then distinguished by product code).
- Single-server design; the production template has not been run with a public certificate or real users.
- The assistant does not judge suitability or equivalence, by design.

## Development status

The planned prototype-development phase is complete (December 2026). The project is in maintenance and demonstration mode.

| Use | Status |
|---|---|
| Working research prototype | Yes |
| Supervised demonstrations with fictional data | Yes |
| Professional software portfolio | Yes (this repository) |
| Independent use by employees | Not yet: needs testing with real employees |
| Real customer data | No: needs representative data under agreement, suitable hosting, an independent security review and the customer's authorisation |
| Commercial customer pilots | No |
| Production deployment | No |

## Author

**Viraj Gandhi.** Information Systems and Data Science student at Victoria University of Wellington. Independent developer and
founder of VEE.

DataDesk was developed with AI-assisted engineering tools under my direction. I defined the problem, the requirements and
the business rules; set the safety constraints, such as human approval, confidentiality and spending limits; reviewed the
behaviour; and decided what to build next across iterative development sessions, each with structured requirements,
automated tests and product evaluation. The code was largely written by AI coding agents working to those requirements, not
typed by me line by line.

## Licence and use

Copyright © 2026 Viraj Gandhi. All rights reserved.

This repository is public so it can be **viewed and evaluated** as a professional portfolio. No licence is granted to use,
copy, modify or distribute the code, beyond what GitHub's terms allow for viewing and forking on GitHub. See
[COPYRIGHT.md](COPYRIGHT.md). Third-party components keep their own licences: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
