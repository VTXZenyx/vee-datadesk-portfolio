# Demonstration guide

A reproducible tour of DataDesk with fictional data and no AI model. Setup takes a few minutes; the tour about fifteen.

## Setup

Follow [Prerequisites and setup](../README.md#prerequisites-and-setup), then:

```sh
uv run python scripts/demo.py start --business seals --port 8077          # seals and gaskets
uv run python scripts/demo.py start --business fasteners --port 8078      # fasteners
uv run python scripts/demo.py start --business transmission --port 8079   # bearings and power transmission
```

Passwords: `.local/datadesk_synthetic_show-accounts.json` (and `…_show_fasteners…`, `…_show_transmission…`). Use a private
window per account, or sign out between steps.

To start again from a clean catalogue: `uv run python scripts/demo.py reset --yes` (drops and rebuilds only these three
demonstration databases; the accounts stay the same).

## 1. Find and compare (employee, seals)

Sign in as `demo_employee` → **Assistant**.

| Type | You should see |
|---|---|
| *Do we have any U-cup rod seals for a 22 mm rod?* | Approved U-cup seals around 22 mm, closest first, with the shared values said once |
| *Compare the first two* | A side-by-side comparison: recorded differences, no suitability opinion |

![Assistant search](screenshots/02-assistant-search.png)

## 2. Plan a variant

| Type or click | You should see |
|---|---|
| *Make a new one based on the first one, but 1 mm wider* | A plan beside the conversation: width 5 mm "calculated from 4 mm + 1 mm", classification and grade copied |
| **Keep 00002182's other sizes** | Nominal and outer diameter kept, marked as kept from the reference |
| **Use the next free code** | A free product code, checked against the catalogue |
| **Apply selected** | The draft exists; every value unverified |
| *Drawing reference DRW-22295, revision A* | Both values suggested from one message; **Apply selected** |
| *What's still missing before this can be approved?* | Verification, then independent approval |

![Variant plan](screenshots/05-variant-plan.png)

## 3. Verify and submit

1. In **Product details**, each value shows its source and a **Verify** box. **Verify all shown values…** lists every value and
   source; **Confirm and verify these N values**.
2. **Same customer description** explains that customers will see the same description as 00002182 and lists what differs
   (width, which is staff-only).
3. Tick **This is a separate product**, then **Submit for review**.

![Verification with sources](screenshots/06-verify-provenance.png)

## 4. Independent approval (reviewer)

Sign in as `demo_reviewer` → **Review queue** → the new product. The reviewer sees each value's source and who verified it,
the shared-description confirmation and the full history. **Approve revision**. The author has no approval control, and the
service refuses an approval from anyone who authored or submitted the revision, however it is requested.

![Review](screenshots/08-review-approval.png)

## 5. Customer workbook (sales)

Sign in as `demo_sales` → open the product → **Generate export** → **Download workbook**. It holds the code, classification,
grade, nominal size and two descriptions. Drawing, supplier, width, notes and cost are never included. Mark the file as
checked once you have opened it.

## 6. Business knowledge and setup (owner)

- *How do we normally name rod seals here?* (employee) — conventions found in approved records.
- `demo_reviewer` → **Business knowledge** → approve a proposed convention. A person decides whether a habit becomes a rule.
- `demo_owner` → **Business setup** → a product family's fields, visibility, description and what may be shared with an AI
  model; **Export layouts**.

![Business setup](screenshots/09-business-setup.png)

## 7. A second business

Fasteners (`--business fasteners`): *Do we have M10 bolts in zinc?* → *Only the 8.8 ones please* → *Plan a new bolt from the
first one but 60 mm long* → *Call it BLT-M10X060-ZP-D* → *What is still missing?* (the supplier code, an internal field you
type yourself).

Bearings (`--business transmission`): *What 25 mm bore bearings do we carry?* → *Use the metal shielded one as the base for a
new plan* → *Make it 1 mm wider* → *What does C3 clearance actually mean?*

Their own spreadsheet: on fasteners, `demo_owner` → **Business setup** → **Import your catalogue** →
`fixtures/demo/fastener-erp-export.xlsx`. Each column is matched, problem rows are explained, and nothing is saved until you
press **Import**.

![Excel import](screenshots/10-excel-import.png)

## What to say honestly

- It is a prototype, shown with fictional data.
- The assistant here runs without an AI model; a live model improves understanding of unusual wording but never decides values.
- It does not judge suitability or equivalence; that needs manufacturer data or an engineer.
