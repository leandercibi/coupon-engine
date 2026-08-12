# T03 — Pure discount calculator

**Role:** executor
**Depends on:** T02 (phase ordering only — you do not use the models)
**Contracts:** `plan/contracts/module-contract.md` ← authoritative, do not deviate

## Objective

Implement `app/domain/discount.py`: the `CouponRules` frozen dataclass and
`compute_discount(rules, order_amount) -> Decimal`. It is the only place in the
system where money arithmetic happens. It is pure — no database, no clock, no
Flask, no SQLAlchemy import — and it is exhaustively unit-tested.

## Context

This is the smallest task in the plan and the one most worth getting exactly
right. Every discount the service ever quotes comes from these ~30 lines.

The module contract specifies the algorithm as four ordered steps and gives six
worked examples. Two subtleties the steps encode:

- **Rounding happens before capping**, not after. `10%` of `99.99` is `9.999`,
  which rounds to `10.00` and only then meets the cap.
- **There are two independent caps** — the coupon's `max_discount_amount`
  (may be `None`) and the order amount itself (always applies, PRD assumption
  A5). A `₹500` fixed coupon on a `₹300` order yields `300.00`, so
  `final_amount` can be `0.00` but never negative.

`ROUND_HALF_UP`, not Python's default `ROUND_HALF_EVEN`. `Decimal("0.005")`
must round up. Getting this wrong is invisible until a customer complains about
a one-cent discrepancy.

You run in parallel with T04. Your files and its files do not overlap.

## In scope

- `app/domain/discount.py` — `MONEY`, `CouponRules`, `compute_discount`,
  implemented exactly per the module contract's four steps and its raise
  conditions (`ValueError` for `order_amount <= 0` or a non-`discount`
  `coupon_type`).
- `tests/test_discount.py` — all six worked examples from the contract as
  explicit cases, plus the boundary and error cases below.

Keep the module free of any import beyond `dataclasses`, `decimal`, and
`typing`. If you find yourself importing something else, stop — the purity is
the point, and it is what lets T05 and T06 both reason about this function
without running it.

## Out of scope

- Coupon status, expiry, usage limits, per-user rules, minimum-order checks.
  **The calculator assumes the caller already validated all of these.** T05 owns
  every one of them. Adding a check here duplicates logic and creates two places
  where a rule can be wrong.
- Anything touching `app/models/`, `app/services/`, `app/api/`, or a database.
- `app/domain/__init__.py` — T01 created it; leave it empty.

## Files you own

`app/domain/discount.py`, `tests/test_discount.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] All six worked cases in the module contract's table produce exactly the
      stated result, asserted as `Decimal` equality **and** string equality
      (`str(result) == "50.00"`) so trailing-zero quantization is proven.
- [ ] `ROUND_HALF_UP` is proven: a case whose exact value ends in `.005` rounds
      up, and would round *down* under banker's rounding.
- [ ] `max_discount_amount=None` means uncapped.
- [ ] `discount_type='fixed'` with `discount_value` exceeding `order_amount`
      returns `order_amount`, never more.
- [ ] `percentage` at `100.00` returns the whole order amount.
- [ ] The result is always `>= 0` and `<= order_amount` — asserted across a
      table of at least 12 varied inputs.
- [ ] `order_amount = Decimal("0")` and a negative order amount both raise
      `ValueError`.
- [ ] `coupon_type` of `free_shipping` and of `cashback` both raise `ValueError`.
- [ ] `grep -rE "float|round\(" app/domain/discount.py` finds nothing — no
      float and no builtin `round` anywhere in the module.

## Verify

```bash
uv run pytest tests/test_discount.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T03.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T03.json <<'JSON'
{"task":"T03","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T02.md`.
The manifest alone is stale the moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T03-<n>.md` with what the plan said, what you
did, and **why**. Changing `compute_discount`'s signature or `CouponRules`'
fields is a `contract` deviation — T05 is being built against it **right now**.
**Stop and report — do not implement it.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T03.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
