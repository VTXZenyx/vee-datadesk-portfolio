# Known limitations and readiness

DataDesk is a working research prototype. This page lists what it does not do, or does imperfectly, as of its final
prototype release (December 2026).

## Readiness

| Use | Status | What would be needed |
|---|---|---|
| Working research prototype | Yes | — |
| Supervised demonstrations with fictional data | Yes | — |
| Professional software portfolio | Yes | — |
| Independent use by a company's employees | Not yet | Testing with real employees, using their own wording and workflows |
| Processing real customer data | No | Representative data under a written agreement, suitable hosting, an independent security review and the customer's authorisation |
| Commercial customer pilots | No | All of the above, plus support and an agreed scope |
| Production deployment | No | The production template has not been run with a public certificate, monitoring or real users |

Public source code does not make DataDesk suitable for real data.

## The assistant

- **Unfamiliar wording.** During development the live assistant completed 73 of 82 previously unseen fictional tasks (89%,
  December 2026). That evaluation was designed and graded during development, not independently, and was not repeated for
  this release. Some requests fail or are asked back.
- **Without the AI model** (the default), plainer wording works better: name the thing and the value ("the width, 5 mm", "use
  RS-100001"). Long self-correcting sentences, numbers in words ("a forty five shaft") and some unlabelled values are not
  understood offline.
- **One product at a time.** A conversation prepares one new product; a second one needs its own conversation.
- **No engineering judgement.** By design, the assistant does not say a part suits an application or that two parts are
  interchangeable, does not choose housings for bearings, and does not invent specifications.
- A trade question attached to a request ("copy X in A4 — what strength class goes with A4?") gets the plan but not the answer;
  ask separately.
- A reply that uses the live model takes a few seconds, occasionally more than ten.

## Product data

- **Shared customer descriptions.** Two approved products may reach customers with the same description when they differ only in
  internal values (for example a seal's width). DataDesk flags it, asks the employee to confirm the products are separate,
  records that confirmation for the reviewer, and the product code tells them apart. A business that wants customers to see the
  difference adds a customer-visible field to the description; DataDesk does not change visibility by itself.
- A value typed into the form is verified after it is saved: type, **Save draft**, then tick **Verify**.
- After overriding a size taken from a supplier row, that row's supplier code is still suggested; check that it applies.
- "Start a new one from X" copies the type and grade of a seal; say "copy X" or "keep the other sizes" for a fuller copy.

## Platform

- Single server, single PostgreSQL database per business; no high-availability design.
- The local setup is written for macOS and Linux. Windows is untested.
- Live AI is implemented for one provider (OpenAI's Responses API); the adapter is small, but no other provider is implemented.
- Interface text is English only.

## Evidence

- All tests and evaluations were run by the project itself with fictional data. There has been no independent security review
  or independent usability study.
