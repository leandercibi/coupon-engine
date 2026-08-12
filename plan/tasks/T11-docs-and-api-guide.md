# T11 — README and API usage guide

**Role:** writer
**Depends on:** T07 (e2e), T08 (concurrency)
**Contracts:** all four in `plan/contracts/` ← the source of truth for anything
you document

## Objective

Write the two documents a newcomer actually needs: `README.md` (what this is,
how to run it, how to test it) and `docs/api-usage.md` (a working `curl`
walkthrough of the full reserve → confirm and reserve → cancel flows against a
locally running stack, plus the complete error-code reference).

## Context

`docs/dev-setup.md` already exists — T01 wrote it and owns it. Do not duplicate
it and do not edit it; link to it from the README.

You are documenting a system whose central idea is easy to miss: coupon
redemption is **two-phase**. A reader who thinks `reserve` redeems the coupon
will misuse the API and leak capacity. Lead with that, and make the state machine
(`pending → used | cancelled | expired`) visible early, because every error code
in the contract makes sense only once the reader has it.

The three things a caller will get wrong without being told:

- The reservation **expires** (default 15 minutes). If you do not confirm, the
  discount is released.
- `confirm`'s `usage_amount` must **exactly** equal the `discount_amount` the
  reserve returned. It is a checksum, not an instruction.
- Money is a **string** on the wire. Sending `250.00` as a JSON number is a
  `400`.

Everything you document must come from `plan/contracts/api-contract.md`, not
from reading the implementation. If the code and the contract disagree, that is a
finding for T09, not something you silently document as-is — report it.

Verify your `curl` examples actually run. Bring the stack up, `uv run python
seed.py`, and paste real output. Invented example output that does not match the
implementation is worse than no example.

You run in parallel with T09 and T10. They write into `reports/`; you do not.

## In scope

- `README.md`:
  - One-paragraph description of what the coupon engine does and why reserve /
    confirm are separate.
  - The reservation state machine as a small diagram.
  - Quick start: link to `docs/dev-setup.md`, then the three commands to a
    running stack with seeded data.
  - How to run the tests, including the note that they need Postgres up.
  - Project layout — one line per top-level directory.
  - A "design decisions" section summarizing PRD decisions D1–D16 in a table,
    linking to `plan/PRD.md` for the full reasoning.
  - A short "not implemented" list drawn from the PRD non-goals, so nobody
    assumes `free_shipping`, admin CRUD, or auth exists.
- `docs/api-usage.md`:
  - Auth header, base URL, and the money-as-string rule up front.
  - A complete worked walkthrough with real `curl` commands and **real captured
    output**: list coupons → reserve → confirm. Then a second: reserve → cancel.
    Then a third showing a rejection (e.g. `order_below_minimum`).
  - The full error-code table copied from the API contract, each row with a
    one-line "what the caller should do about it".
  - A short section on the expiry behaviour and what a caller should do if it
    receives `reservation_expired`.

## Out of scope

- `docs/dev-setup.md` — T01 owns it. Link, do not rewrite.
- Any file under `app/`, `tests/`, `migrations/`, or `reports/`.
- `plan/**` — including the PRD and contracts. Link to them; never edit them.
- Deployment, hosting, or production-operations docs. There is no deployment.
- API reference generated from code. The contract is the reference.

## Files you own

`README.md`, `docs/api-usage.md`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] `README.md` explains the two-phase reserve/confirm model in its first
      section, before any setup instructions.
- [ ] The reservation state machine appears in `README.md`, with all four states.
- [ ] `README.md` links to `docs/dev-setup.md`, `docs/api-usage.md`, and
      `plan/PRD.md`, and every link resolves to a file that exists.
- [ ] The design-decisions table covers all 16 PRD decisions.
- [ ] The "not implemented" list names, at minimum: no frontend, no user auth,
      no admin CRUD, no `free_shipping`/`cashback`, no coupon stacking, no
      partial redemption, no refunds.
- [ ] `docs/api-usage.md` documents all five endpoints.
- [ ] Every `curl` example was actually executed against a running stack, and
      the response shown is real captured output — not hand-written.
- [ ] The three walkthroughs (confirm, cancel, rejection) are each complete from
      listing coupons to the final response.
- [ ] The error table lists every code in the API contract with an action for
      the caller.
- [ ] The money-as-string rule and the exact-amount rule for `confirm` are both
      stated explicitly.
- [ ] No documented behaviour contradicts `plan/contracts/api-contract.md`; any
      contradiction found in the code was reported rather than documented.

## Verify

```bash
test -s README.md && test -s docs/api-usage.md && \
  grep -q "docs/api-usage.md" README.md && grep -q "docs/dev-setup.md" README.md
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T11.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T11.json <<'JSON'
{"task":"T11","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md`, `plan/PRD.md`, all four
contracts, and `plan/reports/T01.md` … `T08.md`. The manifest alone is stale the
moment a deviation is accepted — a documented behaviour that a deviation changed
is a wrong document.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T11-<n>.md` with what the plan said, what you
did, and **why**. If you find the implementation contradicting the API contract,
that is a `contract`-severity finding: **stop and report — do not document the
contradiction as if it were intended.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T11.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
