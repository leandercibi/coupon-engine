# T02 — SQLAlchemy models and the initial Alembic migration

**Role:** executor
**Depends on:** T01 (scaffold, config, engine)
**Contracts:** `plan/contracts/data-model.md` ← authoritative, do not deviate
`plan/contracts/config-contract.md` (tooling, `DATABASE_URL`)

## Objective

Create the two tables the whole system rests on — `coupon_details` and
`coupon_usage` — as SQLAlchemy 2.x typed declarative models plus one Alembic
migration that produces exactly the schema in the data-model contract: four
native enums, every CHECK constraint, the case-insensitive unique index on
`coupon_code`, and the two partial indexes on `coupon_usage`. At the end,
`alembic upgrade head` builds the schema on an empty database and
`alembic downgrade base` removes it completely.

## Context

The data-model contract is unusually specific — every constraint is named and
every index has a stated purpose. That is deliberate: three later tasks depend on
these constraints being real database constraints, not application-level checks.

Two of them are load-bearing and easy to get subtly wrong:

- **`uq_coupon_user_active`** is a *partial* unique index
  (`WHERE usage_status IN ('pending','used')`). A plain unique index would make
  it impossible to ever re-reserve after a cancellation, breaking T05's cancel
  path. Alembic writes this with `postgresql_where=`.
- **`ix_usage_pending_expiry`** exists so T05's lazy expiry sweep is an index
  scan. Also partial.

Autogenerate will not produce partial indexes, CHECK constraints, or the
`upper(coupon_code)` functional index correctly. Expect to hand-write the
migration. That is normal; do not fight autogenerate.

`gen_random_uuid()` needs `CREATE EXTENSION IF NOT EXISTS pgcrypto;` as the first
statement of `upgrade()`.

## In scope

- `alembic.ini` and `migrations/` (env.py, script.py.mako, versions/).
  `migrations/env.py` must read `DATABASE_URL` through `app.config.Config`, not
  from `alembic.ini`, and must import the models' `Base.metadata` as
  `target_metadata`.
- `app/models/__init__.py` — `Base`, plus re-exports of `Coupon` and `Usage`.
  **T01 created this file empty; you now own and fill it.**
- `app/models/coupon.py` — `Coupon` mapped to `coupon_details`, typed
  `Mapped[]` columns, every CHECK in `__table_args__`, the functional unique
  index, and Python enums matching the four Postgres enum types.
- `app/models/usage.py` — `Usage` mapped to `coupon_usage`, all columns and
  constraints, both partial indexes, and the FK to `coupon_details` with
  `ON DELETE RESTRICT`.
- `migrations/versions/<rev>_initial_schema.py` — one revision. `upgrade()`
  creates extension → enums → tables → indexes. `downgrade()` reverses exactly,
  dropping the enum types last.
- `tests/test_schema.py` — your verification. Run against a real database.

## Out of scope

- **Any query, service function, or business logic.** You define the shape; T05
  uses it. Do not add helper methods that encode rules (no `is_expired()`, no
  `can_be_used_by()`) — those belong in the service and would duplicate logic
  T05 owns.
- `seed.py` and `tests/conftest.py` — T04. You will need a database connection
  in `tests/test_schema.py`; build it yourself from `TEST_DATABASE_URL` rather
  than waiting on T04's fixtures, since T04 runs in the next phase.
- Any file under `app/services/`, `app/api/`, `app/domain/`.

## Files you own

`alembic.ini`, `migrations/**`, `app/models/**`, `tests/test_schema.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] `alembic upgrade head` on an empty database creates both tables, all four
      enum types, and every index and constraint in the contract.
- [ ] `alembic downgrade base` leaves no tables, no indexes, and **no orphaned
      enum types**.
- [ ] Inserting two `pending` usage rows for the same `(coupon_id, user_id)`
      raises an `IntegrityError`.
- [ ] Inserting a `pending` row for a `(coupon_id, user_id)` that already has a
      `cancelled` row **succeeds** — this proves the index is partial.
- [ ] A `used` row plus a new `pending` row for the same pair raises
      `IntegrityError`.
- [ ] `discount_value = 0` is rejected; `discount_type='percentage'` with
      `discount_value = 101` is rejected.
- [ ] `discount_amount > order_amount` is rejected by
      `ck_discount_within_order`.
- [ ] `usage_status='used'` with a NULL `usage_amount` is rejected by
      `ck_usage_amount_set_iff_used`; `usage_status='pending'` with a non-NULL
      `usage_amount` is also rejected.
- [ ] A money column round-trips `Decimal("0.01")` and `Decimal("9999999999.99")`
      exactly, with no float in the path.
- [ ] Deleting a coupon that has usage rows raises (ON DELETE RESTRICT).

## Verify

```bash
uv run alembic upgrade head && uv run pytest tests/test_schema.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T02.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T02.json <<'JSON'
{"task":"T02","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T01.md`.
The manifest alone is stale the moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T02-<n>.md` with what the plan said, what you
did, and **why**. If the deviation touches an interface another task consumes, or
contradicts a frozen contract: **stop and report — do not implement it.**
Adding or renaming a column is a `contract` deviation. Stop.

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T02.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
