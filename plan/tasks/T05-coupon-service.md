# T05 — Coupon service: reserve, confirm, cancel, expiry, locking

**Role:** executor
**Depends on:** T02 (models), T03 (calculator), T04 (test harness)
**Contracts:** `plan/contracts/module-contract.md`, `plan/contracts/data-model.md`,
`plan/contracts/api-contract.md` (for the check ordering and error codes)
← authoritative, do not deviate

## Objective

Implement the business core: `app/services/errors.py` (the `CouponError`
hierarchy) and `app/services/coupon_service.py` (`list_coupons`, `reserve`,
`confirm`, `cancel`, `get_reservation`). This is where row locking, lazy
expiry, the usage counter, the per-user rule, and the limit check all live. It
has no knowledge of HTTP.

## Context

**You are building in parallel with T06, which is writing the HTTP layer against
`plan/contracts/module-contract.md` at the same moment.** You will not see its
code and it will not see yours. The signatures in that contract are the entire
interface between you. Changing one silently breaks a sibling mid-flight.

The three rules that make this task non-trivial:

1. **Lock first, always.** Every write path — and `get_reservation` too, because
   it may expire a row — takes `SELECT … FOR UPDATE` on the `coupon_details` row
   before reading any usage row. For confirm/cancel/read the coupon id comes from
   the reservation, so the order is: read the reservation unlocked *only to find
   its `coupon_id`* → lock the coupon → **re-read the reservation under the
   lock** → act. Skipping the re-read is a lost-update bug that no single-threaded
   test will catch. `list_coupons` takes no lock and does no sweep.

2. **Sweep before you decide.** Immediately after taking the lock, transition
   every `pending` row for that coupon whose `expires_at <= now` to `expired` and
   decrement `coupon_usage_count` once per swept row. Only then evaluate the
   checks. This is what returns capacity from abandoned checkouts and it is why
   the counter can be trusted at decision time.

3. **Check order is contractual.** The API contract lists the reserve checks 1–10
   in order and states the first failure wins. A test asserts that an inactive,
   expired, already-used coupon reports `coupon_inactive` — not one of the other
   two. Implement the order literally.

Counter movements, stated once: **reserve `+1`; cancel `-1`; sweep-to-expired
`-1` per row; confirm `0`.** Floor at zero defensively.

`now` is a parameter on every function except `list_coupons`. Never call
`datetime.now()` inside the service — that is what makes T07's expiry tests
possible without sleeping.

You do not commit. `session_scope()` in T01's `app/db.py` and the caller (T06)
own the transaction boundary. Your job is to leave the session in a correct
state and raise the right exception.

## In scope

- `app/services/errors.py` — `CouponError` base with `code`, `http_status`,
  `message`, and all eleven subclasses from the module contract's table with
  exactly those codes and statuses.
- `app/services/coupon_service.py` — the five functions, exactly the signatures
  in the module contract. Build `CouponRules` from a `Coupon` row and delegate
  all arithmetic to `app.domain.discount.compute_discount`. **Do not reimplement
  any money math here** — if you find yourself writing `Decimal` arithmetic on a
  discount, you are duplicating T03.
- An internal `_expire_lapsed(session, coupon, now)` helper, private to the
  module.
- `tests/test_coupon_service.py` — service-level tests against a real database
  using T04's fixtures. No Flask, no HTTP.

## Out of scope

- **Anything HTTP** — no Flask import, no request parsing, no status codes in
  the routing sense, no JSON. T06 owns all of it. Your errors carry an
  `http_status` attribute; you never *return* one.
- `app/domain/discount.py` (T03), `app/models/**` (T02), `tests/conftest.py`
  (T04), `app/api/**` (T06).
- The concurrency test itself — T08 owns `tests/test_concurrency.py`. Your job
  is to make the locking correct; T08's is to prove it under two connections.
- End-to-end tests — T07.

## Files you own

`app/services/errors.py`, `app/services/coupon_service.py`,
`tests/test_coupon_service.py`

`app/services/__init__.py` was created empty by T01. You may add re-exports to
it. Do not edit anything else outside this set; if the work seems to require it,
stop and report.

## Acceptance criteria

- [ ] All five functions match the module contract's signatures exactly,
      including keyword-only arguments and the injected `now`.
- [ ] Every one of the eleven `CouponError` subclasses exists with the exact
      `code` and `http_status` from the contract — asserted in a table-driven
      test.
- [ ] `reserve` on a valid coupon returns a `pending` row with the discount from
      `compute_discount`, `expires_at == now + RESERVATION_TTL_MINUTES`, and
      `coupon_usage_count` incremented by exactly 1.
- [ ] Each of the reserve failure paths raises its correct exception:
      unknown coupon, inactive, expired, `free_shipping`, second use by the same
      user, limit reached, order below minimum.
- [ ] **Check ordering:** a coupon that is simultaneously inactive, expired, and
      already used by the user raises `CouponInactive`; drop the inactive
      condition and it raises `CouponExpired`; drop that and it raises
      `AlreadyUsedByUser`.
- [ ] `coupon_usage_limit=None` never raises `UsageLimitReached`.
- [ ] `confirm` with the matching amount sets `used`, `usage_date`, and leaves
      `coupon_usage_count` unchanged.
- [ ] `confirm` with a mismatched amount raises `AmountMismatch` **and leaves the
      reservation `pending`** — asserted after the exception.
- [ ] `confirm` on a lapsed reservation raises `ReservationExpired` and the row
      is `expired` with the counter decremented.
- [ ] `confirm` twice raises `ReservationNotPending` the second time.
- [ ] `cancel` sets `cancelled`, decrements the counter, and afterwards the same
      user can `reserve` the same coupon again.
- [ ] `cancel` on a lapsed-but-still-`pending` row yields `cancelled`, not
      `expired`.
- [ ] `get_reservation` on a lapsed `pending` row returns it as `expired` with
      the counter decremented; a second call returns `expired` and does not
      decrement again.
- [ ] The sweep frees capacity: an exhausted coupon whose pending rows have all
      lapsed accepts a new `reserve`.
- [ ] Counter invariant holds after a mixed sequence of at least 10
      reserve/confirm/cancel/expire operations:
      `coupon_usage_count == count(usage WHERE status IN ('pending','used'))`.
- [ ] `grep -rn "datetime.now\|utcnow" app/services/` finds nothing.
- [ ] `grep -rn "flask\|request\|jsonify" app/services/` finds nothing.

## Verify

```bash
uv run pytest tests/test_coupon_service.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T05.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T05.json <<'JSON'
{"task":"T05","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T02.md`,
`plan/reports/T03.md`, and `plan/reports/T04.md` (the fixture list you will
build tests on). The manifest alone is stale the moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T05-<n>.md` with what the plan said, what you
did, and **why**. **T06 is building against your signatures right now.** Any
change to a function signature, an error `code`, or an `http_status` is a
`contract`-severity deviation: **stop immediately, do not implement it, do not
edit the contract.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T05.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
