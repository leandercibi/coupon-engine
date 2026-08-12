# Plan — Coupon Engine

> Execute with: `delegate-plan` on `plan/manifest.json`

**Status:** `ready` — all 15 grill questions answered, four contracts frozen.
**Goal:** A Flask + Postgres coupon engine that quotes discounts and holds
capacity via a two-phase reserve/confirm flow, correct under concurrency, with a
fully tested API contract.

**Shape:** 11 tasks · 6 phases · max width 3 · 4 frozen contracts

Full requirements and reasoning: [`plan/PRD.md`](PRD.md).
Execution rules every agent obeys: [`plan/PROTOCOL.md`](PROTOCOL.md).

---

## The idea in one paragraph

Applying a coupon is not one moment. The customer sees a discount at checkout and
the order lands seconds later — or never. So redemption is split in two: a
**reserve** that locks the coupon row, validates every rule, quotes a discount,
and holds capacity in a `pending` usage row; and a **confirm** that turns that
hold into a redemption. Holds that are never confirmed are released by an
explicit cancel or by lapsing after a TTL, and the released capacity returns to
the coupon. Everything hard about this system is in that gap.

## In scope

- Flask backend + PostgreSQL. SQLAlchemy models, Alembic migration.
- Five endpoints: list coupons, reserve, confirm, cancel, read reservation.
- `discount` coupons only, `percentage` and `fixed`, with a cap and a minimum.
- Row-locked, concurrency-safe capacity accounting with lazy expiry.
- Static `X-API-Key` service-to-service auth.
- Full pytest suite against real Postgres, including a two-connection
  oversell test.
- Seed script, developer setup docs, API usage guide.

## Out of scope

Frontend · user authentication · coupon admin CRUD · `free_shipping` and
`cashback` benefits (enum only, 422 at runtime) · coupon stacking · partial
redemption · refunds · background workers · rate limiting · CI · deployment.

The full list with reasoning is [PRD §3](PRD.md#3-non-goals-explicitly-out-of-scope).

## Assumptions

The plan is `ready`, not `assumed` — every question that changed the design was
asked and answered. But ten smaller points had to be settled to write the
contracts, and each is worth a glance before execution starts. They are listed in
[PRD §6](PRD.md#6-assumptions). The two most consequential:

- **A1** — `max_discount_amount` **caps** the discount rather than rejecting the
  order. The brief's wording admitted both readings; capping is the universal
  coupon semantic.
- **A8** — `coupon_usage` gains `usage_id` (the `reservation_id`),
  `order_amount`, `discount_amount`, and `expires_at`, and `usage_status` gains
  `cancelled` and `expired`. Without these, the two-phase flow you specified is
  not implementable.

## Contracts

Authored and frozen before any task runs. A task that finds one wrong **stops and
raises** — it never amends unilaterally.

| id | Document | Owner | Consumers | What it fixes |
|---|---|---|---|---|
| `api-v1` | [`contracts/api-contract.md`](contracts/api-contract.md) | T01 | T05–T11 | Every endpoint, field, status, and error code; check ordering; money-as-string |
| `data-model-v1` | [`contracts/data-model.md`](contracts/data-model.md) | T01 | T02, T04, T05, T07–T09 | Both tables, all constraints and indexes, the state machine, locking rules, counter invariant |
| `module-v1` | [`contracts/module-contract.md`](contracts/module-contract.md) | T01 | T03, T05–T07, T09 | Package ownership, `compute_discount`, the five service signatures, the `CouponError` hierarchy, `register_blueprints` |
| `config-v1` | [`contracts/config-contract.md`](contracts/config-contract.md) | T01 | T02, T04–T06, T10 | Env vars, docker-compose, tooling, the pinned dependency set, repo layout |

`module-v1` is the load-bearing one: **T05 and T06 are built concurrently and
never see each other's code.** That document is the entire interface between
them.

## Phase map

| # | Phase | Mode | Tasks | Why it is its own phase |
|---|---|---|---|---|
| 1 | foundation | sequential | T01 | Nothing can be imported until the package, config, and engine exist |
| 2 | data | sequential | T02 | Migration before code — everything downstream queries these tables |
| 3 | groundwork | parallel | T03, T04 | Pure calculator ∥ test harness. Disjoint writes, no data dependency |
| 4 | build | parallel | T05, T06 | Service ∥ HTTP, decoupled by `module-v1` |
| 5 | integrate | parallel | T07, T08 | E2E ∥ concurrency. First time the parallel halves run together |
| 6 | harden | parallel | T09, T10, T11 | Code review ∥ security review ∥ docs. Read-mostly, disjoint outputs |

## Tasks

| id | Title | Role | Deps | Owns | Verify |
|---|---|---|---|---|---|
| [T01](tasks/T01-scaffold-and-config.md) | Scaffold repo, config, Postgres | executor | — | `pyproject.toml`, `app/{__init__,config,db}.py`, `docker-compose.yml`, `docs/dev-setup.md` | `pytest tests/test_scaffold.py` |
| [T02](tasks/T02-schema-and-models.md) | Models + Alembic migration | executor | T01 | `app/models/**`, `migrations/**`, `alembic.ini` | `alembic upgrade head && pytest tests/test_schema.py` |
| [T03](tasks/T03-discount-calculator.md) | Pure discount calculator | executor | T02 | `app/domain/discount.py` | `pytest tests/test_discount.py` |
| [T04](tasks/T04-seed-and-test-harness.md) | Seed + pytest DB harness | test-engineer | T02 | `tests/conftest.py`, `seed.py` | `pytest tests/test_fixtures.py && python seed.py` ×2 |
| [T05](tasks/T05-coupon-service.md) | Service: reserve/confirm/cancel/expiry/locking | executor | T02, T03, T04 | `app/services/**` | `pytest tests/test_coupon_service.py` |
| [T06](tasks/T06-http-api.md) | HTTP: blueprint, validation, auth, envelope | executor | T02, T03, T04 | `app/api/**` | `pytest tests/test_api_contract.py` |
| [T07](tasks/T07-end-to-end-tests.md) | End-to-end tests, nothing mocked | test-engineer | T05, T06 | `tests/test_e2e_*.py` | `pytest tests/test_e2e_*.py` |
| [T08](tasks/T08-concurrency-tests.md) | Two-connection oversell tests | test-engineer | T05, T06 | `tests/test_concurrency.py` | `pytest tests/test_concurrency.py` |
| [T09](tasks/T09-code-review.md) | Code review | reviewer | T07, T08 | `reports/code-review.md` | file non-empty + conformance table |
| [T10](tasks/T10-security-review.md) | Security review | security-reviewer | T07, T08 | `reports/security-review.md` | file non-empty + threat model |
| [T11](tasks/T11-docs-and-api-guide.md) | README + API usage guide | writer | T07, T08 | `README.md`, `docs/api-usage.md` | links resolve, both non-empty |

## Write-set disjointness (parallel phases)

| Phase | Task | Write set | Intersects? |
|---|---|---|---|
| 3 | T03 | `app/domain/discount.py`, `tests/test_discount.py` | — |
| 3 | T04 | `tests/conftest.py`, `tests/test_fixtures.py`, `seed.py` | none |
| 4 | T05 | `app/services/{errors,coupon_service}.py`, `tests/test_coupon_service.py` | — |
| 4 | T06 | `app/api/**`, `tests/test_api_contract.py` | none |
| 5 | T07 | `tests/test_e2e_{lifecycle,errors,invariants}.py` | — |
| 5 | T08 | `tests/test_concurrency.py` | none |
| 6 | T09 | `reports/code-review.md` | — |
| 6 | T10 | `reports/security-review.md` | none |
| 6 | T11 | `README.md`, `docs/api-usage.md` | none |

`app/domain/__init__.py`, `app/models/__init__.py`, and `app/services/__init__.py`
are created **empty by T01** precisely so no two parallel tasks race to create
them. `app/api/__init__.py` is not — it is real code owned by T06.

## Status

Status lives in `plan/state/<TASK>.json`, one file per task, written only by the
agent holding that task's claim. This checklist mirrors the manifest and is
maintained by the orchestrator only.

- [x] T01 — scaffold and config — `done`, verify exit 0 (19 passed), merged to `main`
- [x] T02 — schema and models — `done`, verify exit 0 (38 passed), merged to `main`
- [x] T03 — discount calculator — `done`, verify exit 0 (76 passed), merged to `main`
- [x] T04 — seed and test harness — `done`, verify exit 0 (43 passed, 1 skipped pending T06), merged to `main`
- [x] T05 — coupon service — `done`, verify exit 0 (87 passed), merged to `main`
- [x] T06 — HTTP API — `done`, verify exit 0 (108 passed), merged to `main`. Signature diff vs T05: exact match.
- [x] T07 — end-to-end tests — `done`, verify exit 0 (52 passed), merged. 1 real defect found (money magnitude → 500).
- [x] T08 — concurrency tests — `done`, verify exit 0 (8 passed, 25 runs no flake), merged. Lock proven by falsification.
- [x] T09 — code review — `done`, verify exit 0. 2 HIGH, 2 MEDIUM, 5 LOW findings; both HIGH reproduced by the orchestrator.
- [x] T10 — security review — `done`, verify exit 0. 3 high, 3 medium, 3 low, 5 info. SEC-01 reproduced by the orchestrator.
- [x] T11 — docs — `done`, verify exit 0. All links resolve; examples captured live on a fresh server.

### Orchestrator-inserted tasks (not in `manifest.json`)

- [x] **T06b** — bound money at 10 integer digits (ORCH-02). Fix merged and
      verified. Its state file reads `blocked`, which is its **honest record**:
      it hit an `interface` collision with T07 and escalated rather than editing
      another task's file. **Resolved by orchestrator arbitration → T07b.** Left
      as written; PROTOCOL §0 says a task's state file is its own.
- [x] **T07b** — re-pointed `test_internal_error` at a genuine `ProgrammingError`
      after ORCH-02 removed its old trigger. `done`, suite green at 444.

### Bookkeeping gaps (orchestrator-recorded, not back-filled)

- `plan/state/T11.json` omits `verify_command` and `verify_exit_code`, which
  PROTOCOL §2 requires. T11 reported exit 0 in its handoff and the orchestrator
  **re-ran the verify independently — exit 0**. Recorded rather than edited: a
  task's state file is written only by that task.

## Definition of done

`uv run pytest -q` exits 0 against a real Postgres, covering the calculator's
cases, every error code in the API contract, the reserve → confirm / cancel /
expire lifecycles, the counter invariant, and the two-connection oversell test.
Reviews and docs delivered. Deviations collated into
[`DEVIATIONS.md`](DEVIATIONS.md).
