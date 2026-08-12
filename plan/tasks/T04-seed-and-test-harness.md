# T04 — Seed data and the pytest database harness

**Role:** test-engineer
**Depends on:** T02 (models + migration)
**Contracts:** `plan/contracts/data-model.md`, `plan/contracts/config-contract.md`
← authoritative, do not deviate

## Objective

Build the test harness every later task depends on: `tests/conftest.py` with
session-scoped database setup, per-test truncation, a Flask test client, and
coupon/reservation factory fixtures — plus a standalone `seed.py` that populates
a development database with representative coupons. After this task,
five downstream tasks can write database-backed tests without any setup of their
own.

## Context

This is infrastructure for other people. Four tasks (T05, T06, T07, T08) import
your fixtures and never see your code. Design the fixture API for a stranger.

The database is **real Postgres**, per PRD decision D14 — not SQLite. That was
chosen specifically so `SELECT … FOR UPDATE`, `NUMERIC`, and partial unique
indexes are actually exercised. Do not add a SQLite fallback "for speed"; it
would silently disable the tests that matter most.

Key design points:

- **Schema once per session, truncate per test.** Run `alembic upgrade head`
  against `TEST_DATABASE_URL` once at session start (creating the database if
  absent), then `TRUNCATE coupon_usage, coupon_details RESTART IDENTITY CASCADE`
  before each test. Truncation is far faster than re-migrating and far more
  reliable than transaction rollback once T08 starts using two real connections
  — a rollback-based harness cannot see another connection's uncommitted work,
  which would break the concurrency test outright.
- **T08 needs two independent connections.** Provide a fixture that hands out a
  second, separate `Session` on its own connection. If your harness wraps every
  test in one outer transaction, T08 cannot work. This is the single most
  important constraint on your design.
- **Time is injected, never slept.** Per the module contract, every service
  function takes `now`. Your factories must let a test create a reservation with
  an arbitrary `expires_at` (past or future) directly.

## In scope

- `tests/conftest.py`:
  - `db_engine` (session scope) — creates `coupon_engine_test` if missing, runs
    `alembic upgrade head`, yields the engine, disposes at teardown.
  - `clean_db` (function scope, autouse) — truncates both tables before each test.
  - `db_session` (function scope) — a `Session` that **commits** normally; not
    wrapped in an outer transaction.
  - `second_session` (function scope) — a Session on a **separate connection**,
    for concurrency tests.
  - `app` / `client` — a Flask app built via `create_app()` with test config and
    a known `COUPON_API_KEY`, plus a `client` whose requests carry the
    `X-API-Key` header by default, and a way to send a request *without* it.
  - Factories: `make_coupon(**overrides)` and `make_usage(**overrides)` —
    keyword overrides on sane defaults, committing and returning the row.
    Defaults: an `active`, `discount`/`percentage` coupon, 20%, min 100, cap 50,
    expiring one year out, `coupon_usage_limit=10`, count 0.
  - Named convenience factories for the states every downstream test needs:
    `expired_coupon`, `inactive_coupon`, `exhausted_coupon` (count == limit),
    `unlimited_coupon` (`coupon_usage_limit=None`), `fixed_coupon`,
    `free_shipping_coupon`, `no_minimum_coupon`, `uncapped_coupon`.
- `tests/test_fixtures.py` — proves the harness itself works.
- `seed.py` — idempotent (safe to re-run), inserts against `DATABASE_URL` a
  labelled set of coupons covering: percentage with cap, percentage uncapped,
  fixed, high minimum, already expired, inactive, usage-limit-exhausted,
  unlimited, `free_shipping` (to exercise the 422 path), and `cashback`. Prints
  each coupon's `coupon_id` and `coupon_code` on completion so a human can curl
  against it. Re-running must not duplicate rows — match on `coupon_code`.

## Out of scope

- **Any service or endpoint test.** You test the harness, not the product. T05
  tests the service, T06 the HTTP layer, T07 end-to-end, T08 concurrency.
- Any file under `app/`. You are a consumer of `app/`, never an editor of it.
- An admin API for creating coupons — explicitly out of scope per the PRD.

## Files you own

`tests/conftest.py`, `tests/test_fixtures.py`, `seed.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] `db_engine` creates `coupon_engine_test` when it does not exist and
      migrates it to head.
- [ ] Two consecutive tests each inserting a coupon with the same
      `coupon_code` both pass — proving truncation actually runs between them.
- [ ] `db_session` and `second_session` are on **different connections**:
      a row committed in `db_session` becomes visible to `second_session`, and a
      row merely *inserted-not-committed* in one is **not** visible in the other.
- [ ] `make_coupon()` with no arguments returns a valid `active` coupon; every
      documented named factory returns a row in the state its name claims
      (asserted field by field).
- [ ] `make_usage(expires_at=<past>)` creates a `pending` row already lapsed —
      no sleeping anywhere in the suite (`grep -r "time.sleep" tests/` finds
      nothing).
- [ ] `client` sends `X-API-Key` by default and offers a documented way to omit
      it, so T06/T07 can test `401`.
- [ ] `uv run python seed.py` twice in a row leaves the same number of coupon
      rows and exits 0 both times.
- [ ] `seed.py` prints a `coupon_id`/`coupon_code` line per seeded coupon.

## Verify

```bash
uv run pytest tests/test_fixtures.py -q && uv run python seed.py && uv run python seed.py
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T04.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T04.json <<'JSON'
{"task":"T04","status":"claimed","owner":"<run>/<role>","attempt":1,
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
specified → write `plan/deviations/T04-<n>.md` with what the plan said, what you
did, and **why**. Renaming or dropping a fixture listed above is an `interface`
deviation — four downstream tasks import them by name. **Stop and report.**
Document the full fixture list in `plan/reports/T04.md`; that report is what
T05–T08 read before writing a single test.

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T04.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
