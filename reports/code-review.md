# Code review — coupon-engine

**Task:** T09 · **Reviewer:** orchestrator-run-1 / reviewer / T09-worktree
**Date:** 2026-08-12
**Oracle:** the four frozen contracts in `plan/contracts/`, as amended by ORCH-01
(config v2) and ORCH-02 (api money bound), plus the eight accepted deviations.
**Baseline verified:** `TEST_DB_SCHEMA=coupon_test_t09 uv run pytest -q` →
**444 passed**, exit 0. Schema dropped afterwards.

## Verdict

The application code is good. Six tasks built it against frozen documents without
seeing each other's work, and the two seams that were most likely to fail —
domain/service and service/HTTP — did not. The locking discipline is real and
uniform, money is `Decimal` end to end, no business rule is implemented twice,
and the counter is mutated in exactly three places, all under the lock.

Everything worth fixing lives in **one place and has one root cause**: the
application's *resolved* `Config` is not what the running process actually obeys.
`create_app(config)` stores a `Config` that the data layer and the service layer
both ignore in favour of process-global state and a fresh `os.environ` read.
Findings 1 and 2 are two faces of that, and one fix closes both.

Nothing found is a correctness defect in the reserve/confirm/cancel/read logic
itself. No finding below is a `critical`.

---

## Files reviewed

Every file under `app/` was read in full:

| File | Lines | Owner |
|---|---|---|
| `app/__init__.py` | 42 | T01 |
| `app/config.py` | 111 | T01 |
| `app/db.py` | 113 | T01 |
| `app/domain/__init__.py` | 0 (intentionally empty) | T01 |
| `app/domain/discount.py` | 87 | T03 |
| `app/models/__init__.py` | 37 | T02 |
| `app/models/coupon.py` | 132 | T02 |
| `app/models/usage.py` | 113 | T02 |
| `app/services/__init__.py` | 0 (intentionally empty) | T01 |
| `app/services/errors.py` | 120 | T05 |
| `app/services/coupon_service.py` | 319 | T05 |
| `app/api/__init__.py` | 19 | T06 |
| `app/api/auth.py` | 40 | T06 |
| `app/api/errors.py` | 88 | T06 |
| `app/api/routes.py` | 105 | T06 |
| `app/api/schemas.py` | 214 | T06 / T06b |

Also read in full: `migrations/env.py`, `migrations/versions/0001_initial_schema.py`,
`alembic.ini`, `seed.py`, `.env.example`, `pyproject.toml`, `tests/conftest.py`.
Read selectively: the other ten test files (see *What was not reviewed*).

---

## Findings

Ranked `critical` › `high` › `medium` › `low`. No `critical` findings.

### 1 · HIGH — `create_app(config)` does not determine which database a request reads

**Where:** `app/db.py:84-96` (`get_engine`, `SessionLocal`), `app/api/routes.py:51,60,74,89,100`
(`session_scope()` called with no argument), `app/__init__.py:33`.

**What is wrong.** A route opens its transaction with `session_scope()` →
`SessionLocal()` → `get_engine()`, which returns the **module-global** `_engine`.
If that global is unbound, `get_engine()` builds it from `Config.from_env()` —
i.e. from `os.environ` — not from the `Config` the caller handed to `create_app`.
`create_app` never calls `init_engine`. The only callers of `init_engine` in the
whole repo are `tests/conftest.py:148` and `tests/test_e2e_errors.py:376`. So the
`Config` at `app.config["APP_CONFIG"]` governs exactly one thing: the API key
(`app/api/auth.py:27`).

**Concrete failure scenario.** An operator wires the app from a secrets manager
rather than the environment:

```python
cfg = Config(database_url="postgresql+psycopg://svc@db-prod/orders",
             coupon_api_key=vault.get("coupon-key"),
             db_schema="coupon_v2")
app = create_app(cfg)
```

with the process environment still carrying the staging values
`DATABASE_URL=postgresql+psycopg://leander@localhost:5432/demo_db`,
`DB_SCHEMA=coupon`. Result: authentication uses the production key, and every
`POST /api/v1/coupons/reserve` reads and writes `demo_db`'s `coupon` schema. No
exception, no log line, no test failure — the app serves `201`s against the wrong
database. Reversing the two configurations writes production rows from a staging
process.

T07b identified this coupling (`plan/reports/T07b.md`, "Impact on other tasks")
and correctly exploited it to build a genuine `500` trigger, but no deviation was
filed and no code changed.

**Suggested fix.** Have `create_app` bind the data layer to the config it
resolved — one line after `app.config["APP_CONFIG"] = config`:

```python
from app.db import init_engine
init_engine(config)
```

and make `get_engine()`'s environment fallback raise instead of silently
constructing an engine from `os.environ`. `tests/conftest.py:148` already binds
the engine before the `app` fixture runs, so it keeps working.

---

### 2 · HIGH — the reservation TTL is re-read from `os.environ` on every `reserve`, ignoring the injected `Config`

**Where:** `app/services/coupon_service.py:65-73` (`_reservation_ttl`), called at
`app/services/coupon_service.py:247`. Contradicted by the docstring at
`app/__init__.py:20-22`.

This is the question the brief asked me to judge. **It should be hoisted.** It is
not merely a per-request `os.environ` read costing a dict copy; it produces two
observable wrong behaviours.

**Concrete failure scenario A — a `500` on a correctly-configured app.** A caller
builds the `Config` in process and does not export the variables (the pattern
above, or any test that constructs a `Config` directly):

```python
os.environ.clear()
app = create_app(Config(database_url="…", coupon_api_key="k"))
client.post("/api/v1/coupons/reserve", json={"coupon_id": …, "user_id": "u-1",
                                             "order_amount": "200.00"})
```

`_reservation_ttl()` calls `Config.from_env()`, which hits `_require(env,
"DATABASE_URL")` at `app/config.py:101` and raises
`ConfigError: DATABASE_URL is required but is unset or empty`. That escapes the
service, `session_scope` rolls back, and the caller gets **`500 internal_error`**
— for a reservation on a perfectly valid coupon, with nothing misconfigured.
T05 flagged exactly this in `plan/reports/T05.md`; it is still true.

**Concrete failure scenario B — the injected TTL is silently overridden.**
`create_app(Config(..., reservation_ttl_minutes=15))` in a process whose
environment carries `RESERVATION_TTL_MINUTES=60`. Every reservation gets
`expires_at = now + 60min`, not 15. Note also that `create_app` only calls
`load_dotenv()` when `config is None` (`app/__init__.py:24-27`), so in the
`create_app(config)` path `.env` is never loaded and the TTL silently falls back
to the hard-coded default of 15 even when `.env` says otherwise.

**Why this is not simply acceptable.** The mitigating argument — "the frozen
five-function signature has nowhere to pass a TTL, and `app.config` is the only
module allowed to read the environment" — justifies reading a `Config`, not
reading *the environment* a second time. The module contract's own rule is that
`now` is always injected precisely so the service has no ambient dependencies;
the TTL is the same kind of dependency and got the opposite treatment. And the
per-call re-read is documented as being "so a test can change it"
(`app/services/coupon_service.py:71`) — a production behaviour justified by a
test convenience that no test in the suite actually uses.

**Suggested fix**, in increasing order of cost:

1. Cheapest and contract-neutral: resolve the `Config` once at startup and let
   the service read *that*. Combined with finding 1, `create_app` becomes the one
   place that decides — `init_engine(config)` plus a module-level
   `set_runtime_config(config)` in `app/services`. No frozen signature changes.
2. Cleanest: amend the module contract to pass `expires_at` (or `ttl_minutes`)
   into `reserve`, matching how `now` is already injected. That is a contract
   amendment, not a unilateral change, and is the right long-term shape.

Do **not** fix it by caching `Config.from_env()` in an `lru_cache` — that hides
scenario A's failure at first-call time instead of removing it.

---

### 3 · MEDIUM — `alembic downgrade base` drops the entire schema, including objects the migration never created

**Where:** `migrations/env.py:67-81` (`_drop_schema_if_no_revisions_remain`),
called unconditionally at `migrations/env.py:116`.

**What is wrong.** After every online migration run, if the version table is
empty, `env.py` executes `DROP SCHEMA IF EXISTS "<schema>" CASCADE` and commits.
The data-model contract asks only that `downgrade()` "fully reverse" the
migration, "dropping enums last" — it says nothing about destroying the schema.
This is a **destructive behaviour beyond the contract that was never logged as a
deviation**; it is described in `plan/reports/T02.md` prose only.

**Concrete failure scenario.** An operator adds an audit table beside the
coupon-engine tables in the app schema —
`psql -d demo_db -c 'CREATE TABLE coupon.redemption_audit (…)'` — accumulates six
months of rows, then rolls back a bad release with
`uv run alembic downgrade base`. `coupon_usage` and `coupon_details` are dropped
by the revision; then `DROP SCHEMA coupon CASCADE` takes `redemption_audit` with
them. There is no warning, and `upgrade head` afterwards recreates an empty
schema, so the loss looks like a successful round trip. The same applies to any
view, function, sequence, or grant placed in that schema.

**Suggested fix.** Either narrow it — drop the four enum types and the version
table explicitly rather than the schema — or, if dropping the schema is the
intent (it is what makes "no orphaned enum types" true), gate it behind an
explicit `-x drop_schema=true` and log the deviation. This is also worth a note
to T10: it is a destructive operation reachable from a routine command.

---

### 4 · MEDIUM — the money magnitude bound is stated in three unlinked places

**Where:** `app/api/schemas.py:37` (`MAX_MONEY_INTEGER_DIGITS = 10`),
`app/models/coupon.py:32` (`MONEY = Numeric(12, 2)`),
`migrations/versions/0001_initial_schema.py:34` (`MONEY = sa.Numeric(12, 2)`).

**What is wrong.** ORCH-02's fix is correct and, as far as I can determine,
complete (see the *Money* answer below) — but the API-layer bound and the column
it mirrors are joined only by a comment (`app/api/schemas.py:36`). Nothing
mechanically ties them, and no test asserts the relationship.

**Concrete failure scenario.** A later change widens money to `NUMERIC(14,2)` in
a new revision and updates `app/models/coupon.py`. `_money` still rejects
`order_amount: "12345678901.00"` with `400 invalid_field`, a value the database
can now store, and the full suite stays green because every money test is written
against one side or the other. The dangerous direction is the mirror image:
narrow the column to `NUMERIC(11,2)` and `"999999999.99"`-plus reopens exactly
the `500 internal_error` ORCH-02 was raised to close — again with 444 tests
green, because `tests/test_api_contract.py`'s boundary tests assert the `400` at
10 digits and nothing asserts that 10 digits is what the column holds.

**Suggested fix.** One test that reads the mapped column's precision and asserts
`10**MAX_MONEY_INTEGER_DIGITS` is the first value it cannot store — or derive the
constant from `Coupon.__table__.c.discount_value.type.precision`.

---

### 5 · LOW — `app/db.py` does not refuse `public`, though `migrations/env.py` and `tests/conftest.py` both do

**Where:** `app/db.py:38-48` (`_search_path_options`) validates the identifier
shape but not the name. Compare `migrations/env.py:59-63` and
`tests/conftest.py:96-100`, which both refuse `public` explicitly.

**Concrete failure scenario.** `DB_SCHEMA=public` in `.env`. Alembic refuses with
the intended message. The *application*, however, starts fine and pins every
connection's `search_path` to `public` — `demo_db`'s other project's schema. The
blast radius today is bounded to `500`s (the coupon tables do not exist there, so
every request faults with `UndefinedTable`), because the migration is what
refuses. But the guard is stated three times and the one copy that is missing is
in the module the running application actually uses.

**Suggested fix.** Move the check into `app/db.py::_search_path_options` — the
single place every engine in the repo is built — and let the other two call it.

---

### 6 · LOW — `seed.py` writes a coupon that permanently violates the counter invariant

**Where:** `seed.py:130-143` — `SOLDOUT` is seeded with `coupon_usage_count: 5`
and `coupon_usage_limit: 5`, and no `coupon_usage` rows are created.

**Concrete failure scenario.** A developer runs `uv run alembic upgrade head &&
uv run python seed.py`, then `GET /api/v1/coupons` returns
`"coupon_code": "SOLDOUT", "coupon_usage_count": 5` for a coupon with zero usage
rows. The data-model contract's counter invariant
(`count = count(* where status in (pending,used))`) is false in the app schema
from the moment the seed runs, and nothing repairs it: the sweep only decrements
per *swept pending row*, and there are none. Anyone who points T07's or T08's
invariant assertion at the development schema gets a failure that is not a bug.

**Suggested fix.** Seed five `used` `coupon_usage` rows alongside it, or rename it
to make the deliberate lie visible and say so in the printed output.

---

### 7 · LOW — `field: "body"` is invented at the HTTP boundary

**Where:** `app/api/schemas.py:57`.

The API contract specifies `field: "content-type"` for a missing content type
(implemented correctly at `app/api/schemas.py:52-54`) but says only that a
non-object body is `400 invalid_field`; it names no field. T06 chose `"body"` and
documented the choice in `plan/reports/T06.md` without logging a deviation.

**Concrete failure scenario.** A client that maps `error.field` onto a form input
to highlight it receives `"body"`, which corresponds to no input, and either
highlights nothing or throws. Low impact, but it is an interface detail invented
at a boundary two tasks share.

**Suggested fix.** Name it in the API contract (or omit `field` entirely for a
whole-body rejection, which the envelope permits).

---

### 8 · LOW — `app/__init__.py`'s docstring describes behaviour that does not exist

**Where:** `app/__init__.py:20-22`: *"The resolved Config is stored at
`app.config["APP_CONFIG"]` — that is how the HTTP layer reads the API key **and
the reservation TTL**."*

Nothing reads the TTL from there. `grep -rn reservation_ttl_minutes app/` returns
`app/config.py:86,106` and `app/services/coupon_service.py:73` — the last being
a fresh `Config.from_env()`. A reader auditing configuration flow is told the
opposite of finding 2. Fix the sentence when finding 2 is fixed.

---

### 9 · LOW — `confirm`'s check order drifts from the contract's prose (and the code is the one that is right)

**Where:** `app/services/coupon_service.py:271-274` versus the API contract's
confirm evaluation order, steps 3 and 4.

The contract puts `expires_at > now()` (step 3, → `409 reservation_expired`)
*before* `usage_status == 'pending'` (step 4, → `409 reservation_not_pending`).
The code sweeps first — and the sweep only touches `pending` rows — then branches
on status.

**Concrete failure scenario.** Reserve at 09:30 with a 15-minute TTL; confirm
successfully at 09:32 (row becomes `used`, `expires_at` stays 09:45); confirm
again at 09:50. A literal reading of the contract's step 3 says `expires_at <=
now()`, therefore "the row is transitioned to `expired`, the counter decremented,
and `409 reservation_expired` returned". The code returns `409
reservation_not_pending` and touches nothing.

**The code is correct** — transitioning a `used` row to `expired` and decrementing
a counter for an already-redeemed coupon would corrupt the ledger and violate the
data model's "no transition out of a terminal state". The contract's step 3 is
missing an implicit "for a `pending` row". **Fix the contract, not the code.** It
is listed here because it is undocumented drift, not because it is a defect.

---

### Two things checked and found *not* to be defects

- **The row lock is real and uniform.** `with_for_update()` at
  `app/services/coupon_service.py:105`, reached by all four locked paths, with
  `populate_existing=True` (`_fresh`, line 91-99) on every locked read — without
  which the lock would be taken and a stale identity-map value used. T08's
  falsification (lock removed via a throwaway plugin: 6/8 concurrency tests fail,
  4 winners against `limit=1`, 12 winners against `limit=6`) is the right kind of
  evidence and I did not attempt to re-derive it.
- **The per-user race is refused by the lock-then-re-read path**
  (`app/services/coupon_service.py:222-230`, after the lock at line 210), yielding
  `409 already_used_by_user`, not by `uq_coupon_user_active`. T08 established this
  over 13 runs. The untranslated `IntegrityError` path does still exist in code —
  the service catches nothing — but it is reachable only if the lock is gone, at
  which point the `500` is the least of the problems. Not an open risk.

---

## Contract conformance

Row-by-row against all four contracts. "Drift" means the code and the document
disagree; where the code is the better of the two I say so.

| # | Contract | Clause | Status | Detail |
|---|---|---|---|---|
| **API contract v1 + ORCH-02** ||||
| A1 | api | Base path `/api/v1` | conforms | `app/api/routes.py:39` |
| A2 | api | `Content-Type: application/json; charset=utf-8` | conforms | `app/api/errors.py:29,48` |
| A3 | api | `X-API-Key` on every endpoint, no public routes | conforms | `@require_api_key` on all five views, `app/api/routes.py:48,57,72,86,97` |
| A4 | api | Timestamps RFC 3339 UTC with `Z` | conforms | `app/api/schemas.py:165-167` |
| A5 | api | UUIDs as lowercase hyphenated strings | conforms | `str(uuid)`, `app/api/schemas.py:199-200` |
| A6 | api | `user_id` non-empty, ≤128 | conforms | `app/api/schemas.py:111-119`, mirrored by `ck_user_id_non_empty` |
| A7 | api | Money is a JSON string, never a number; 0–2 dp in, exactly 2 dp out; non-negative | conforms | in: `app/api/schemas.py:86-97` (`isinstance(value, str)` rejects `bool`/`int`/`float`); out: `app/api/schemas.py:160-162` |
| A8 | api | **Money max 10 integer digits** (ORCH-02) | conforms | `app/api/schemas.py:37,100-105`; bound on magnitude, not string length; applies to `order_amount` and `usage_amount` alike |
| A9 | api | Unknown request fields → `400 invalid_field` | conforms | `app/api/schemas.py:61-68`, unknown before missing |
| A10 | api | Non-object body → `400 invalid_field` | conforms, minor drift | `app/api/schemas.py:55-57`; `field: "body"` is invented — **finding 7** |
| A11 | api | POST without `application/json` → `400`, `field: "content-type"` | conforms | `app/api/schemas.py:51-54` |
| A12 | api | Error envelope `{"error":{"code","message","field"?}}`; `field` only on `invalid_field` | conforms | `app/api/errors.py:52-57`, `field` passed only from the `InvalidField` handler (line 69) |
| A13 | api | Error table, 14 rows: codes and statuses | conforms | all 11 service codes in `app/services/errors.py:56-119` match the table exactly; `invalid_field`/400, `unauthenticated`/401, `internal_error`/500 in `app/api/errors.py:69,87` and `app/api/auth.py:34-36` |
| A14 | api | `404 not_found` for an unknown path (prose only — absent from the table) | conforms to prose | `app/api/errors.py:75-77`. **Document defect, not a code defect — see the judgement below** |
| A15 | api | `405` keeps Flask's default response, not the envelope | conforms | `app/api/errors.py:84-85` returns `exc.get_response()` for any `HTTPException`. (T07 Finding 2 notes the contract's "empty body" is wrong about Flask; the code is right) |
| A16 | api | `400` evaluated after auth, before the body | conforms | decorator wraps the view; parsing happens inside it |
| A17 | api | `GET /coupons` — active + unexpired, `created_at DESC, coupon_id ASC` | conforms | `app/services/coupon_service.py:188-195` |
| A18 | api | `GET /coupons?code=` — exact, case-insensitive | conforms | `func.upper(...) == func.upper(code)`, line 193 |
| A19 | api | `GET /coupons` — unknown query param → `400` | conforms | `app/api/schemas.py:122-127` |
| A20 | api | `GET /coupons` — no lock, no sweep, count advisory | conforms | `app/services/coupon_service.py:179-195` |
| A21 | api | reserve — evaluation order, steps 1–10 | conforms | 2:`:210`, 3:`:211`, 4:`:213`, 5:`:215`, 6:`:217`, 7:`:222-230`, 8:`:232-234`, 9:`:235`, 10:`:241-253` — the contract's order exactly |
| A22 | api | reserve — `expires_at = now + RESERVATION_TTL_MINUTES` | drifts | value correct, source wrong — the TTL comes from `os.environ`, not the app's `Config`. **Finding 2** |
| A23 | api | reserve — `201`, `Reservation` shape | conforms | `app/api/routes.py:68`, `app/api/schemas.py:192-213`; all 12 fields present, none extra |
| A24 | api | confirm — evaluation order, steps 1–6 | drifts (documentation) | `app/services/coupon_service.py:271-277`; steps 3/4 effectively swap for a terminal row. **Finding 9 — the code is right** |
| A25 | api | confirm — counter unchanged | conforms | no counter statement in `confirm` |
| A26 | api | confirm — `amount_mismatch` leaves the row `pending` | conforms | `app/services/coupon_service.py:275-277`, raise before any mutation |
| A27 | api | cancel — lapsed-but-pending is cancellable, becomes `cancelled` | conforms | `sweep_this_row=False` → `exclude`, `app/services/coupon_service.py:294-305` (deviation T05-01) |
| A28 | api | cancel — `coupon_usage_count -= 1`, floored at 0 | conforms | `_decrement`, `app/services/coupon_service.py:112-113` |
| A29 | api | `GET /reservations/{id}` — malformed uuid → `400` | conforms | `app/api/routes.py:99` → `app/api/schemas.py:78-83` |
| A30 | api | `GET /reservations/{id}` — lazy expiry applied, not side-effect-free | conforms | `app/services/coupon_service.py:308-318` |
| A31 | api | No pagination, no rate limits, no CORS | conforms | none present |
| **Data model contract v1** ||||
| D1 | data | PostgreSQL 16; `pgcrypto` for `gen_random_uuid()` | drifts — **logged, T02-01, accepted** | no `CREATE EXTENSION`; PG16 has `gen_random_uuid()` in `pg_catalog` |
| D2 | data | All money `NUMERIC(12,2)`; no float/real/double anywhere | conforms | `app/models/coupon.py:32`, migration `:34`; verified by repo-wide grep |
| D3 | data | All timestamps `TIMESTAMPTZ` | conforms | `TIMESTAMP(timezone=True)` on all six timestamp columns |
| D4 | data | Four native enum types, lower-case labels | conforms | migration `:41-50`; `values_callable` in `app/models/coupon.py:62-75` |
| D5 | data | `coupon_details` — 12 columns, types, defaults | conforms | `app/models/coupon.py:81-110` ≡ migration `:52-103` |
| D6 | data | `coupon_details` — 6 named CHECK constraints | conforms | all six names and predicates match verbatim |
| D7 | data | `uq_coupon_code_ci` on `upper(coupon_code)`, unique | conforms | migration `:106`, model `:130` |
| D8 | data | `coupon_usage` — 11 columns, types, defaults | conforms | `app/models/usage.py:59-85` ≡ migration `:108-161` |
| D9 | data | `coupon_usage` — 5 named CHECK constraints | conforms | all five match verbatim |
| D10 | data | `uq_coupon_user_active` partial unique on `(coupon_id,user_id) WHERE status IN (pending,used)` | conforms | model `:99-105`, migration `:165-171` |
| D11 | data | `ix_usage_pending_expiry` partial on `(coupon_id, expires_at) WHERE pending` | conforms | model `:106-111`, migration `:173-178` |
| D12 | data | FK `ON DELETE RESTRICT` | conforms | model `:64`, migration `:142-147` |
| D13 | data | `usage_id` **is** `reservation_id` | conforms | `app/api/schemas.py:199` |
| D14 | data | State machine: no transition out of a terminal state | conforms | every mutation is guarded by `status is PENDING`; `_expire_lapsed` filters on `PENDING` |
| D15 | data | Counter invariant maintained transactionally | conforms in the app; violated by `seed.py` — **finding 6** |
| D16 | data | Lock first, before any usage row is read, on all four paths | conforms | see the dedicated answer below |
| D17 | data | confirm/cancel/read: unlocked read for `coupon_id` → lock → **re-read under the lock** | conforms | `app/services/coupon_service.py:148-176` |
| D18 | data | Isolation `READ COMMITTED` (default) | conforms | no isolation level is set anywhere |
| D19 | data | Migration: one revision; `downgrade()` fully reverses, enums last | conforms + unlogged extra | revision is exact; `migrations/env.py` additionally drops the whole schema — **finding 3** |
| D20 | data | No `schema=` on models, no `MetaData(schema=…)` | conforms | `app/models/__init__.py:26-27`, no schema anywhere |
| **Module contract v1** ||||
| M1 | module | Package layout and per-file ownership | conforms | all 16 files present, none extra, each in its documented place |
| M2 | module | `CouponRules` frozen dataclass, five fields | conforms | `app/domain/discount.py:24-32` |
| M3 | module | `MONEY = Decimal("0.01")` | conforms | `app/domain/discount.py:16` |
| M4 | module | `compute_discount(rules, order_amount) -> Decimal`, pure | conforms | `app/domain/discount.py:47`; imports are `dataclasses` + `decimal` only |
| M5 | module | Behaviour steps 1–5 (raw → quantize `ROUND_HALF_UP` → cap → cap at order → return) | conforms | `app/domain/discount.py:65-86`; all six worked cases follow |
| M6 | module | `ValueError` if `order_amount <= 0` or type is not `discount` | conforms | `:58-63` |
| M7 | module | Accepts the contract's plain strings | drifts — **logged, T03-01, accepted** | `_label()` at `:35-44` also accepts enum members. Strictly widening; required, since T05 passes model rows |
| M8 | module | Unknown `discount_type` | drifts — **logged, T03-02, accepted** | raises `ValueError` rather than falling through to `fixed` |
| M9 | module | `CouponError` with `code` / `http_status` / `message`; 11 subclasses | conforms | `app/services/errors.py:38-119`; table matches row for row |
| M10 | module | T06 maps **any** `CouponError` generically, never enumerating subclasses | conforms | `app/api/errors.py:71-73` — one handler, three attribute reads |
| M11 | module | Five service signatures; `session` positional, rest keyword-only | conforms | `app/services/coupon_service.py:179,198,257,287,308` |
| M12 | module | The service never commits; the caller owns the boundary | conforms | no `commit()` under `app/services/`; `app/db.py:99-112` is the only boundary |
| M13 | module | `now` always injected; the service never reads the clock | conforms | no `datetime.now`/`utcnow` under `app/services/`; `app/api/routes.py:42-44` supplies it |
| M14 | module | `_expire_lapsed(session, coupon, now)` | drifts — **logged, T05-01, accepted** | gained keyword-only `exclude` + an `int` return; private helper, no shared signature changed |
| M15 | module | `list_coupons` takes no `now`, no lock, no sweep | conforms | `app/services/coupon_service.py:179-195` |
| M16 | module | `register_blueprints(app) -> None`, called by `create_app()` | conforms | `app/api/__init__.py:15-18`, `app/__init__.py:37-39` (imported inside the function) |
| M17 | module | Serialization: money `str(quantize("0.01"))`, timestamps `Z`, uuids `str()` | conforms | `app/api/schemas.py:160-167` — literally the contract's expressions |
| M18 | module | `final_amount` computed at serialization, not a column | conforms | `app/api/schemas.py:204`; absent from the model |
| **Config contract v2 (ORCH-01)** ||||
| C1 | config | Nine variables, defaults, required-ness | conforms | `app/config.py:81-110` matches the table exactly |
| C2 | config | Missing required var → hard failure naming the variable | conforms | `app/config.py:37-44`; empty string counts as missing (`:29-34`) |
| C3 | config | `COUPON_API_KEY` never falls back to a dev value | conforms | `_require`, no default |
| C4 | config | Every variable read in exactly one place; no direct `os.environ` | conforms in letter, drifts in spirit | `app/config.py:99` is the only `os.environ` read in `app/`, but `app/services/coupon_service.py:73` re-enters it per request rather than using the resolved Config — **finding 2** |
| C5 | config | `.env.example` lists every variable, is committed; `.env` gitignored | conforms | all nine present |
| C6 | config | No `docker-compose.yml`; local PG 16 at `localhost:5432`, `demo_db` | conforms — **ORCH-01, accepted** | `.env.example:8,11` |
| C7 | config | Isolation by `search_path`, `public` excluded; no hardcoded schema | conforms | `app/db.py:38-48,65`; but `app/db.py` alone does not refuse `public` — **finding 5** |
| C8 | config | Alembic `version_table_schema` per schema; refuses `public` | conforms | `migrations/env.py:59-63,90,110` |
| C9 | config | `public` out of bounds for migration, model, fixture, seed, test | conforms | `tests/conftest.py:96-100,175-178` truncates unqualified names only; `seed.py` writes `DB_SCHEMA` |
| C10 | config | Tooling: py3.12, uv, psycopg3, SQLAlchemy 2.x typed, Alembic, Flask 3, pytest | conforms | `pyproject.toml:5-17` |
| C11 | config | No dependency beyond the five + pytest; **no validation library** | conforms | `pyproject.toml:6-17`; validation is hand-written in `app/api/schemas.py` |
| C12 | config | Repo layout | conforms | as specified (`tests/test_scaffold.py` is an addition T01 noted; harmless) |
| C13 | config | Alembic `script_location = migrations`, no `sqlalchemy.url` | conforms | `alembic.ini:2,6-9` |

**Summary:** 4 logged-and-accepted deviations (D1/T02-01, M7/T03-01, M8/T03-02,
M14/T05-01) and 2 accepted contract amendments (A8/ORCH-02, C6/ORCH-01). Genuine
unresolved drift: **A22 / C4** (finding 2), **D19** (finding 3), **A10** (finding
7). Documentation-side drift where the code is correct: **A14** (below), **A15**,
**A24** (finding 9).

---

## The four mandated questions

### Q1 — Is any business rule implemented in more than one place?

**No.** Every rule has exactly one implementation site.

I checked each rule individually for a second implementation in the HTTP layer,
the models, or the migration:

| Rule | The one place it lives | Second implementation? |
|---|---|---|
| Discount arithmetic, rounding, both caps | `app/domain/discount.py:65-86` | none — `grep` for `discount_value` outside domain/models/serialization finds only column definitions |
| Coupon active / expired | `app/services/coupon_service.py:213-216` | none in `app/api/**` |
| Unsupported coupon type | `app/services/coupon_service.py:217-220` | none — the enum carries the values, the service alone rejects them |
| Per-user rule | `app/services/coupon_service.py:222-230` | `uq_coupon_user_active` is a **database backstop**, not a duplicate decision path; it is unreachable while the lock holds (T08) |
| Usage limit | `app/services/coupon_service.py:232-234` | none |
| Minimum order | `app/services/coupon_service.py:235-238` | none — `min_order_amount` is carried into `CouponRules` but `compute_discount` deliberately ignores it |
| Lazy expiry / sweep | `app/services/coupon_service.py:116-145`, called from four places | none |
| Counter movement | `app/services/coupon_service.py:113,143,252` | none |
| Locking | `app/services/coupon_service.py:102-109` | none |
| Transaction boundary | `app/db.py:99-112` | none — no `commit()` under `app/services/` or `app/api/` |
| `final_amount` | `app/api/schemas.py:204` | none — not a column, not computed in the service |

`app/api/routes.py` (105 lines) contains no conditional whatsoever beyond the
auth decorator. `app/api/schemas.py` enforces *shape*, not policy — with one
boundary case worth naming: `MAX_MONEY_INTEGER_DIGITS` at `app/api/schemas.py:37`
restates a storage constraint that also lives in the model and the migration.
That is a constant duplicated across layers, not a rule implemented twice, and it
is finding 4.

The only genuine duplication I found is non-business: the schema-identifier regex
and the `public` refusal are copied across `app/db.py:32`, `migrations/env.py:43,59`,
and `tests/conftest.py:71,96` — and the copies are not identical, which is
finding 5.

### Q2 — Does any `float`, `round()`, or JSON number touch a money value anywhere in the repo?

**No.** Verified by repo-wide grep over `app/`, `tests/`, `migrations/`, and
`seed.py` for `\bfloat\b`, `\bround\(`, `Float`, `REAL`, `double precision`:
every hit is prose in a docstring, a test that *asserts the absence* of floats
(`tests/test_schema.py:292-309`, `tests/test_api_contract.py:839-843`,
`tests/test_discount.py:389-397`), or the word "real" in an unrelated sense
("real database", "real Flask app"). There is no `float(`, no `round(`, and no
`Float`/`REAL`/`DOUBLE PRECISION` column anywhere.

The path is closed at both ends:

- **In.** `app/api/schemas.py:86-92` requires `isinstance(value, str)` before
  anything else, so a JSON number — including a JSON integer and a JSON `true`,
  which is an `int` subclass — is rejected as `400 invalid_field` and never
  reaches `Decimal`. The comment at line 88 shows this was deliberate.
- **Through.** `Decimal` from `app/api/schemas.py:98` to `compute_discount`
  (`app/domain/discount.py`, which imports only `dataclasses` and `decimal`) to
  `NUMERIC(12,2)` columns.
- **Out.** `app/api/schemas.py:160-162` emits `str(value.quantize(...))`, so every
  money field on the wire is a quoted string. `coupon_usage_limit` and
  `coupon_usage_count` (`app/api/schemas.py:185-186`) are JSON numbers, which is
  what the data-model contract requires — they are integers, not money.

One nit, unreachable today: `_money_out` (`app/api/schemas.py:162`) quantizes with
the *default* `ROUND_HALF_EVEN`, while the domain uses `ROUND_HALF_UP`. Every
money value it receives comes from a `NUMERIC(12,2)` column or from a subtraction
of two such values, so it is always already 2dp and the rounding mode never
fires. It is also exactly what the module contract prescribes. Noted, not filed.

**On ORCH-02's completeness (the brief asked me to confirm this specifically): no
other path lets an unvalidated `Decimal` reach the database.** The complete set of
`Decimal` write sites is:

1. `reserve`'s `order_amount` — validated by `_money(strictly_positive=True)`,
   so `0 < x < 10^10`.
2. `reserve`'s `discount_amount` — `compute_discount(...)`, which returns
   `min(discount, order_amount)` (`app/domain/discount.py:83`), so it is bounded
   by (1). For `percentage`, `ck_percentage_ceiling` caps `discount_value` at 100
   so the raw product cannot exceed the order either.
3. `confirm`'s `usage_amount` — validated by `_money(strictly_positive=False)`,
   and then required to equal `discount_amount`
   (`app/services/coupon_service.py:275`), so doubly bounded.
4. Coupon money columns (`discount_value`, `min_order_amount`,
   `max_discount_amount`) — **there is no API that creates or updates a coupon.**
   The only writers are `seed.py` (hard-coded literals) and `tests/conftest.py`
   (`make_coupon`). No user-supplied `Decimal` can reach them.

T07's Finding 1 is fixed and the fix is complete for every reachable path.

### Q3 — Is the coupon row locked before any usage row is read, on all four paths?

**Yes, on all four.** `_lock_coupon` (`app/services/coupon_service.py:102-109`)
issues `SELECT … FROM coupon_details WHERE coupon_id = :id FOR UPDATE` with
`populate_existing=True`, and every path calls it before touching `coupon_usage`:

| Path | Lock taken at | First `coupon_usage` read after it |
|---|---|---|
| `reserve` | `:210` (`_lock_coupon`) | `:222` (per-user check) — the sweep at `:211` is also post-lock |
| `confirm` | `:166`, via `_load_locked_reservation` from `:265` | `:171` (re-read) |
| `cancel` | `:166`, via `_load_locked_reservation` from `:294` | `:171` (re-read) |
| `get_reservation` | `:166`, via `_load_locked_reservation` from `:315` | `:171` (re-read) |

The one read that precedes the lock is `app/services/coupon_service.py:160-162`,
`SELECT coupon_usage.coupon_id WHERE usage_id = :id`. It reads a single immutable
column for the sole purpose of learning **which** coupon to lock, and its result
is used for nothing else — every decision is made from the re-read at `:171-176`,
under the lock, with `populate_existing`. That is precisely the shape the
data-model contract mandates ("read reservation (no lock) → lock its coupon →
re-read the reservation under the lock → act"), and taking the coupon lock first
on every path is also what makes deadlock between two operations on one coupon
impossible.

`list_coupons` takes no lock — correctly, and by contract (it is read-only and its
`coupon_usage_count` is explicitly advisory).

### Q4 — Does every mutation of `coupon_usage_count` happen inside the locked transaction?

**Yes for every mutation in application code.** There are exactly three sites:

| Site | Movement | Lock held? |
|---|---|---|
| `app/services/coupon_service.py:252` | `+1` on reserve | yes — locked at `:210` |
| `app/services/coupon_service.py:113` (`_decrement`) via `:303` | `-1` on cancel | yes — locked at `:166` |
| `app/services/coupon_service.py:113` via `:143` (`_expire_lapsed`) | `-len(lapsed)`, one per swept row | yes — the docstring at `:126` states the precondition and all four callers hold the lock |

`confirm` moves it by zero, as the contract requires. `list_coupons` never writes.
The sweep decrements **exactly once per swept row**: `_expire_lapsed:138` collects
the lapsed rows into a list, flips each to `EXPIRED`, and calls
`_decrement(coupon, len(lapsed))` once (`:142-143`); because the filter is
`usage_status == PENDING`, a row already `expired` is not re-counted, so a second
call over the same coupon sweeps nothing and decrements nothing. That is what
makes `get_reservation` idempotent after the first call.

Two non-application writers set the counter *at row creation*, outside any lock,
which is safe because the row does not yet exist for anyone else to contend over:
`seed.py:141` and `tests/conftest.py:262` / `make_coupon(coupon_usage_count=…)`.
The `seed.py` one leaves the invariant permanently false in the dev schema —
finding 6.

Every decrement is floored at zero (`max(0, …)`, `app/services/coupon_service.py:113`),
which is defensive rather than load-bearing; `ck_usage_count_non_negative` is the
database's own backstop.

---

## Deviation cross-check

All eight logged deviations (plus ORCH-01/ORCH-02) were checked against the code.

| Deviation | Claim | Verified in code | Verdict |
|---|---|---|---|
| **ORCH-01** | local PG, `demo_db`, schema isolation, no docker | `.env.example:8,11,16-17`; `app/db.py:38-65`; `migrations/env.py:59-63,104`; no `docker-compose.yml` in the tree | accurate |
| **ORCH-02** | money bounded to 10 integer digits, `400` not `500` | `app/api/schemas.py:37,100-105`; bound is on magnitude (`amount >= 10**10`), not string length, as claimed | accurate and complete (see Q2) |
| **T02-01** | no `CREATE EXTENSION pgcrypto` | `migrations/versions/0001_initial_schema.py:39-50` — the comment is there and no extension statement exists; `gen_random_uuid()` used at `:57,113` | accurate |
| **T03-01** | `getattr(v, "value", v)` accepts enum members | `app/domain/discount.py:35-44,61,66`; consumed by `_rules` passing raw members at `app/services/coupon_service.py:82-88` | accurate, and load-bearing |
| **T03-02** | unknown `discount_type` raises rather than falling through | `app/domain/discount.py:71-72` | accurate |
| **T05-01** | `_expire_lapsed` gains keyword-only `exclude`, used by `cancel` | `app/services/coupon_service.py:116-122,135-136`; `cancel` passes `sweep_this_row=False` (`:296`) → `exclude=reservation_id` (`:168`); the other three paths pass `True` | accurate; the reasoning is correct — without it, "always sweep" and "cancel wins the race" cannot both hold |
| **T06b-01** | fix implemented, T07's test left failing, escalated | `app/api/schemas.py:100-105` is the fix; `tests/test_e2e_errors.py::test_internal_error` has since been re-pointed by T07b | resolved by the arbitration; nothing outstanding in code |
| **T07-01** | dedicated `internal_error` test via a genuine fault | `tests/test_e2e_errors.py:359-428` | accurate |
| **T07b-01** | `init_engine` rebinding rather than a second Flask app | `tests/test_e2e_errors.py:376,387`; engine restored in `finally`; `ABSENT_SCHEMA` never created (confirmed: `\dn` lists no `coupon_test_t07b_absent`) | accurate — and its stated *reason* is itself a real finding about production code, which is **finding 1** |

### Unlogged deviations found (each is a finding in its own right)

1. **`migrations/env.py:67-81` drops the whole target schema on `downgrade base`.**
   Neither contract asks for this; the data-model contract asks only that
   `downgrade()` reverse the migration. It is destructive beyond what any
   document specifies and no deviation file records it — `plan/reports/T02.md`
   mentions it in prose only. → **finding 3**.
2. **`app/api/schemas.py:57` invents `field: "body"`.** An interface detail chosen
   at a boundary two tasks share, documented in `plan/reports/T06.md` but not
   logged. → **finding 7**.
3. **`app/services/coupon_service.py:73` reads the environment inside the service.**
   Arguably contract-permitted (the config contract does assign
   `RESERVATION_TTL_MINUTES` to `app/services`), which is why I am not calling it
   an undeclared deviation outright — but it was raised as an open question in
   `plan/DEVIATIONS.md` and never resolved either way. → **finding 2**.

Nothing else in `app/`, `migrations/`, or `seed.py` differs from the contracts in
a way that is not either listed above or in the conformance table.

---

## The two judgement calls the brief asked for

### The TTL read inside the service — hoist it

Covered in full as **finding 2**. Short version: it is not acceptable as it
stands, because it converts a correctly-configured app into a `500` on every
`reserve` whenever the `Config` was built in process rather than exported, and
because it lets the environment silently override an explicitly injected TTL. The
frozen signature is a real constraint, but it does not force an `os.environ` read
— resolving the `Config` once at startup and reading *that* respects every frozen
signature and fixes both symptoms. It also pairs naturally with finding 1's fix,
since both are "the process globals, not the injected `Config`, are the real
configuration".

### `404 not_found` — fix the contract, not the code

`app/api/errors.py:75-77` implements the contract's prose exactly: an unknown path
returns `404` with `{"error": {"code": "not_found", "message": "No such
resource."}}`. The gap is that `not_found` is missing from the error-code table
one section earlier in the same document.

**The fix belongs in `plan/contracts/api-contract.md`** — add the row
`| 404 | not_found | Unknown path |` to the error table. Reasons:

1. The code is right. The prose is normative, it is unambiguous, and it is the
   only statement in the contract about unknown paths. Changing the code to match
   the *table* would mean deleting the `not_found` handler and returning Flask's
   HTML 404 page from an API that promises the envelope on every non-2xx — a
   strictly worse outcome.
2. Removing the prose instead would delete a real behaviour the API needs.
3. It is a one-line documentation change with no consumer impact, since every
   consumer already sees `not_found` on the wire and T07 has a dedicated test for
   it.
4. It has now been reported four separate times — T01 (advisory 3), T06, T07
   (Finding 3), and ORCH-02's "what I did NOT do" — and each task correctly
   declined to edit a frozen contract. That is the process working; what is
   missing is the owner task (T01) making the amendment. This is not a code
   defect and should not be tracked as one.

Note in passing that the same document has a second prose error the code is right
about: it claims Flask's default `405` body is empty (`app/api/errors.py:84-85`
returns Flask's actual, non-empty HTML response). T07 reported this as its Finding
2. Both belong in the same one-line amendment pass.

---

## What was not reviewed

Stated plainly, so nobody mistakes this report's silence for coverage.

- **Security analysis — T10 owns it.** I did not assess the timing properties of
  `hmac.compare_digest` usage, key handling or rotation, log content at
  `app/api/errors.py:86`, or the denial-of-service surface of unbounded
  `GET /coupons`. Two things I noticed and am **deferring to T10 rather than
  duplicating**: (a) `migrations/env.py:76,80` interpolates the schema name into
  SQL with an f-string — it is validated as an identifier at `:57` first, and
  `app/db.py:43-47` does the same, so I believe both are sound, but the pattern is
  T10's to judge; (b) finding 3's `DROP SCHEMA … CASCADE` is reachable from a
  routine developer command.
- **Test-suite quality — T10 and `/test-review` own it.** I read `tests/conftest.py`
  in full and the money, locking, error-code, and invariant portions of the other
  ten files, roughly a third of the 6,504 test lines. I did not read every test,
  did not run mutation testing, and am not certifying that the 444 tests are
  *real* tests. I did confirm the two structural facts this review depends on:
  no float or `round()` anywhere, and `tests/test_api_contract.py`'s stubbed
  service layer (T06 built against a stand-in) is exercised for real by T07's
  three e2e files.
- **Documentation — T11 owns it.** I did not review `README.md`,
  `docs/api-usage.md`, or `docs/dev-setup.md`. Findings 6 and 8 touch prose but
  are about `seed.py` and `app/__init__.py`, which are in my scope.
- **T08's falsification was not re-run.** I read `tests/test_concurrency.py` and
  verified the lock exists in source (`app/services/coupon_service.py:105`), but
  I did not re-execute the lock-removal plugin, the 12-worker storm, or the
  13-run per-user race experiment. I am relying on T08's evidence, which is the
  right kind and was independently reproduced by the orchestrator.
- **Nothing was executed against the app schema.** I ran the suite once in
  `coupon_test_t09` (444 passed) and dropped that schema. I did not run
  `alembic downgrade base`, so **finding 3 is reasoned from the source, not
  observed** — I deliberately did not test a destructive path on a shared
  database. Anyone confirming it should do so in a throwaway schema.
- **No performance or load work.** No profiling, no query-plan review, no
  connection-pool sizing, no assessment of the sweep's cost on a coupon with many
  lapsed rows (it loads them as ORM objects, `app/services/coupon_service.py:138`,
  which is fine at the scales this system implies and would not be at 10^5).
- **`uv.lock`, `.gitignore`, `migrations/script.py.mako`, and `plan/**` as
  deliverables** were not reviewed.
- **I changed no code.** Nothing under `app/`, `tests/`, `migrations/`, or
  `seed.py` was edited. Every defect above is a finding, not a fix.
