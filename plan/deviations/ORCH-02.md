---
id: ORCH-02
task: orchestrator
kind: changed
severity: contract
status: accepted
affects: [T06, T09, T10, T11]
contracts: [api-v1]
---

## What the plan said

`plan/contracts/api-contract.md` v1, Conventions:

> **Money: JSON strings, never numbers.** `"120.50"` — exactly 2 decimal places
> on output. On input, 0–2 decimal places accepted; more is `invalid_field`.
> Must be non-negative. No currency symbols, no thousands separators.

No maximum was stated. `data-model.md` independently specifies `NUMERIC(12,2)`.

## What I did instead

Added an explicit bound to the money convention: **at most 10 integer digits**
(`9999999999.99`), with a larger value returning `400 invalid_field` naming the
field. This makes the API contract agree with the storage type rather than
silently contradicting it.

## Why

T07 found — and the orchestrator reproduced live against the running server —
that `POST /api/v1/coupons/reserve` with `order_amount: "99999999999.99"`
(11 integer digits) returns **`500 internal_error`**:

```
"9999999999.99"   (10 digits) -> 201 Created
"99999999999.99"  (11 digits) -> 500 internal_error
```

The value satisfies every rule v1 actually stated — matches `^\d+(\.\d{1,2})?$`,
positive, two decimal places — so `app/api/schemas.py::_money` accepted it, and
it then overflowed `NUMERIC(12,2)` on INSERT.

Two contracts were each self-consistent and mutually contradictory: the API
contract admitted values the data model could not store. That gap can only be
closed in one of the two documents, and the API contract is the one that was
silent. Bounding at 10 integer digits changes no behaviour for any value the
system could previously store — `9999999999.99` still succeeds, as T02's schema
tests already assert — and converts an unhandled fault into the documented
validation error.

Rejected alternative: widening `NUMERIC(12,2)`. It would invalidate T02's
migration and its passing round-trip tests, and no plausible order needs eleven
integer digits.

Nothing is corrupted by the current behaviour — the transaction rolls back and
no detail leaks, both asserted by T07 — so this is a correctness and contract
defect, not a security one.

## Files changed

`plan/contracts/api-contract.md` (money convention + amendment note)

## Impact on other tasks

- **T06** (via remediation task **T06b**) — bound `_money` in
  `app/api/schemas.py` and return `400 invalid_field` with the offending field.
  Applies to `order_amount` and `usage_amount`.
- **T09** — the fix is in scope for review; the review should confirm no other
  path lets an unvalidated `Decimal` reach the database.
- **T10** — assess whether an unbounded-input fault is reachable elsewhere.
- **T11** — document the maximum in the API usage guide's money rules.

## What I did NOT do

I did not widen the database column, and I did not audit every other numeric
input for magnitude bounds — only the money fields on `reserve` and `confirm`
are covered. `user_id` length was already bounded at 128 by v1.

The `404 not_found` gap (specified in prose, absent from the error-code table)
is **noted but deliberately not fixed here**; it is a documentation
inconsistency rather than a defect, the code implements the prose correctly, and
T07 covers it with a test. It is recorded in the amendment note so it is not
lost.
