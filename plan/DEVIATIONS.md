# Deviations log

Orchestrator-collated. Subagents write one file each into `plan/deviations/`;
only the orchestrator edits this file, folding those files in and setting each
one's `status` to `accepted` or `rejected`.

**The plan plus the accepted deviations is the current truth.**
`manifest.json` alone is stale the moment anything below is accepted. Every task
reads this file before it starts — see `plan/PROTOCOL.md` §6.

| id | task | kind | severity | status | summary |
|---|---|---|---|---|---|
| [ORCH-01](deviations/ORCH-01.md) | orchestrator | changed | contract | **accepted** | Dockerised Postgres replaced by the developer's local server. `demo_db` on `localhost:5432` as `leander`, isolated in schema `coupon` (tests: `coupon_test`). No `docker-compose.yml`. Config contract → v2. |
| [T02-01](deviations/T02-01.md) | T02 | removed | internal | **accepted** | No `CREATE EXTENSION pgcrypto`. `gen_random_uuid()` is in `pg_catalog` on PG 16, so it is unnecessary — and because extensions are per-*database*, installing it into `coupon` would let `downgrade base`'s `DROP SCHEMA CASCADE` remove it from another project sharing `demo_db`. Accepted: it strictly reduces blast radius in the shared database and no other task can observe the difference. |

| [T03-01](deviations/T03-01.md) | T03 | added | internal | **accepted** | `compute_discount` reads `coupon_type`/`discount_type` via `getattr(v, "value", v)`, accepting an enum member as well as the contract's plain string. T02's enums are plain `enum.Enum`, so `CouponType.DISCOUNT != "discount"` — a literal reading would have rejected every coupon T05 builds from a model row. Strictly widening. |
| [T03-02](deviations/T03-02.md) | T03 | added | internal | **accepted** | An unknown `discount_type` raises `ValueError` instead of falling through to the `fixed` branch, which would have silently priced a 20% coupon as a flat 20. |

| [ORCH-02](deviations/ORCH-02.md) | orchestrator | changed | contract | **accepted** | Money gains a documented maximum of 10 integer digits (`9999999999.99`), matching `NUMERIC(12,2)`. v1 stated no bound, so contract-valid input overflowed the column and faulted as `500` instead of `400`. Found by T07, reproduced live. Fixed by **T06b**. |
| [T06b-01](deviations/T06b-01.md) | T06b | changed | interface | **accepted — arbitrated** | ORCH-02's money bound removes the fault `tests/test_e2e_errors.py::test_internal_error` (T07) used to provoke its `500`. T06b correctly implemented the fix, refused to edit another task's file, and escalated. **Orchestrator ruling:** the `400` is already covered by T06b; T07's e2e `internal_error` coverage must be *retained*, not dropped — **T07b** re-points it at a genuine non-mocked fault (a real `ProgrammingError` through the real handler). Converting the test to assert the `400` was rejected as a silent coverage loss. |
| [T07-01](deviations/T07-01.md) | T07 | added | internal | **accepted** | Added a dedicated `internal_error` test that the brief's enumeration omitted but the contract's error table includes. Triggered through a genuine fault, not a test double. |
| [T05-01](deviations/T05-01.md) | T05 | added | internal | **accepted** | `_expire_lapsed` gained a keyword-only `exclude: UUID \| None = None`; `cancel` passes the row being cancelled. Without it, "always sweep after the lock" and "cancel wins the race against expiry" cannot both hold — the sweep would expire the row before `cancel` saw it, yielding `reservation_not_pending`. Private helper, no shared signature changed. |

## Two open findings from T05 — T08 and T09 must not re-derive these

Neither is a deviation; both are consequences of the frozen contracts that the
plan's author could not have known. Recorded here so they are assessed rather
than rediscovered.

1. ~~**A per-user race that beats the coupon lock surfaces as an uncaught
   `IntegrityError` on `uq_coupon_user_active` → `500`, not `409
   already_used_by_user`.**~~ — **RESOLVED by T08, not a defect. T09 must not
   carry this as an outstanding risk.**
   T08 tested it rather than reasoning about it: two backends, one `user_id`,
   `coupon_usage_limit=10` so `UsageLimitReached` could not mask the result,
   barrier-synchronised, **run 13 times — `AlreadyUsedByUser` (`409`) every
   time, both winner orders observed, never an `IntegrityError`.** Mechanically
   it cannot be otherwise: the loser blocks on the coupon lock *before* reading
   any `coupon_usage` row, so its post-release statement takes a fresh READ
   COMMITTED snapshot and sees the winner's committed row at check 7, before any
   insert. `uq_coupon_user_active` is a genuine backstop, reachable only if the
   lock is gone.
2. **The TTL is read inside the service via `Config.from_env().reservation_ttl_minutes`.**
   The frozen five-function signature has nowhere to pass it and the config
   contract assigns the variable to `app/services`. Consequences: the service
   needs `.env` loaded (both `create_app()` and T04's harness do this), and the
   environment is re-read on every `reserve`. T09 should judge whether that is
   acceptable or wants hoisting.

Also noted by T05: `confirm` on a lapsed reservation writes the expiry and then
raises, so T06's rollback discards that transition. Harmless — the sweep is
idempotent and re-runs on the next operation touching that coupon — but T07
should not be surprised by it.

## Enum members are not strings — read before comparing

T02's enums are plain `enum.Enum` with **upper-case members** and **lower-case
stored labels**: `CouponType.DISCOUNT.value == "discount"`, and
`CouponType.DISCOUNT == "discount"` is **`False`**.

The module contract writes these values as plain strings; the data model makes
them enum members. Both are right in their own layer, and the seam between them
is where a silent bug lives. The rule for every remaining task:

- **Compare with the member** (`coupon.coupon_type is CouponType.DISCOUNT`),
  never with a string literal.
- **Serialise with `.value`** when a string must cross the API boundary.
- T03 already absorbs both forms at the domain boundary (T03-01), so
  `compute_discount` is safe either way. Nothing else is.

## ORCH-01 — read this before writing any database code

The single change every task must absorb:

| | v1 (void) | v2 (current) |
|---|---|---|
| Server | container, `postgres:16` | pre-existing local Homebrew PG 16.14 |
| Host | `localhost:5433` | `localhost:5432` |
| Role | `coupons` / `coupons` | `leander`, no password |
| App DB | `coupon_engine` | `demo_db`, schema `coupon` |
| Test DB | `coupon_engine_test` | `demo_db`, schema `coupon_test` |
| Bootstrap | `docker compose up -d db` | none — assume the server is up |

**`demo_db` is a shared database.** It holds another project's `public.users`
and `public.alembic_version`. Coupon-engine objects live only in their own
schema; `public` is out of bounds for every migration, model, fixture, seed, and
test. Isolation is enforced by `search_path` with `public` excluded — do not
hardcode `schema=` on models. Full reasoning in
[`deviations/ORCH-01.md`](deviations/ORCH-01.md).
