# T07 — End-to-end integration tests against a real database

**Role:** test-engineer
**Depends on:** T05 (service), T06 (http layer)
**Contracts:** `plan/contracts/api-contract.md` ← authoritative, the test oracle
`plan/contracts/data-model.md` (the counter invariant)

## Objective

Prove that the two halves built in parallel actually fit: drive the real Flask
app, through the real service, against real Postgres, and assert that every
endpoint, every status code, and every error code in the API contract behaves as
written. Nothing is mocked.

## Context

T05 and T06 were built concurrently from `plan/contracts/module-contract.md`
without ever seeing each other's code. T06 tested itself with the service
patched out; T05 tested itself with no HTTP at all. **This task is the first
moment the two run together.** Integration mismatches — a wrong keyword argument,
a serialization mismatch, an unregistered handler — surface here or not at all.

Before writing anything, read `plan/reports/T05.md` and `plan/reports/T06.md`,
including any deviations they logged. Then read the API contract as the test
oracle: your tests assert what the *contract* says, never what the code happens
to do. If the code and the contract disagree, the code is wrong — report it,
do not adjust the test to match.

Time is injected in the service but the HTTP layer passes real
`datetime.now(timezone.utc)`. To test expiry end to end, create the reservation
with a past `expires_at` via T04's `make_usage` factory rather than sleeping, or
set `RESERVATION_TTL_MINUTES` low in the test app config. **No `time.sleep`.**

You run in parallel with T08. You own `tests/test_e2e_*.py`; T08 owns
`tests/test_concurrency.py`. Do not touch its file.

## In scope

- `tests/test_e2e_lifecycle.py` — the happy paths:
  - `GET /coupons` returns seeded coupons, hides inactive and expired ones, and
    `?code=` matches case-insensitively.
  - reserve → confirm: correct `201` then `200`, correct `discount_amount`,
    `final_amount`, `usage_status` transitions, `usage_date` set.
  - reserve → cancel: `cancelled`, counter returned, and the same user can then
    reserve the coupon again.
  - reserve → lapse → `GET /reservations/{id}`: returns `expired`.
  - reserve → lapse → confirm: `409 reservation_expired`, and the freed capacity
    is usable by another user.
  - percentage-with-cap, percentage-uncapped, and fixed coupons each quote the
    amount the calculator's rules predict.
- `tests/test_e2e_errors.py` — **one test per error code in the API contract's
  table**, each asserting status, `code`, and the presence/absence of `field`:
  `invalid_field`, `unauthenticated`, `coupon_not_found`,
  `reservation_not_found`, `coupon_inactive`, `coupon_expired`,
  `usage_limit_reached`, `already_used_by_user`, `reservation_not_pending`,
  `reservation_expired`, `amount_mismatch`, `order_below_minimum`,
  `unsupported_coupon_type`. Include the documented `404 not_found` for an
  unknown path and the `405` bare-body behaviour.
- `tests/test_e2e_invariants.py` — after a mixed sequence of at least 15
  reserve/confirm/cancel/expire calls across several users and coupons, assert
  `coupon_usage_count == count(usage WHERE status IN ('pending','used'))` for
  every coupon; assert no reservation ever left a terminal state; assert every
  money field in every response matched `^\d+\.\d{2}$`.

## Out of scope

- **Fixing bugs in `app/`.** You own no application code. A failure here is a
  finding: write the failing test, log a deviation naming the task at fault, and
  report. Do not patch `app/services/` or `app/api/` to make your test pass —
  that would silently overwrite another task's work.
- Concurrency and race conditions — T08.
- Unit-level coverage of the calculator (T03), the service (T05), or the
  parsers (T06). Do not re-test those; test the seams.
- `tests/conftest.py` — T04's. If you need a new fixture, define it locally in
  your own file.

## Files you own

`tests/test_e2e_lifecycle.py`, `tests/test_e2e_errors.py`,
`tests/test_e2e_invariants.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] Nothing is mocked or patched anywhere in these three files
      (`grep -rn "mock\|patch" tests/test_e2e_*.py` finds nothing).
- [ ] Every error code in the API contract's table has exactly one dedicated
      test, asserting status **and** `code`.
- [ ] `field` is present on `invalid_field` responses and absent on every other
      error response.
- [ ] The full reserve → confirm, reserve → cancel, and reserve → expire
      lifecycles each pass end to end with the database state asserted after
      each step, not just the response body.
- [ ] Cancelling returns the user's allowance: the same user re-reserves
      successfully afterwards.
- [ ] Expiry frees global capacity: an exhausted coupon becomes reservable once
      its pending rows lapse.
- [ ] The counter invariant holds for every coupon after the 15-step mixed
      sequence.
- [ ] Every money field in every asserted response matches `^\d+\.\d{2}$`.
- [ ] Every timestamp field ends in `Z`.
- [ ] No `time.sleep` anywhere in the files you own.

## Verify

```bash
uv run pytest tests/test_e2e_lifecycle.py tests/test_e2e_errors.py tests/test_e2e_invariants.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T07.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T07.json <<'JSON'
{"task":"T07","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T05.md`
and `plan/reports/T06.md`. The manifest alone is stale the moment a deviation is
accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T07-<n>.md` with what the plan said, what you
did, and **why**. If an integration mismatch between T05 and T06 makes a
contract-mandated behaviour impossible, that is `contract` severity: **stop and
report — do not implement a fix in someone else's files.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T07.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
