# PRD — Coupon Engine

**Status:** approved (all 15 grill questions answered 2026-08-12)
**Owner:** Leander Cibi
**Stack:** Flask (Python) + PostgreSQL + SQLAlchemy + Alembic
**Plan:** `plan/manifest.json` — execute with `delegate-plan`

---

## 1. Problem

An order/checkout service needs to apply coupons to a cart. Applying a coupon is
not a single moment: the customer sees a discount at checkout, and the order may
be placed seconds later — or abandoned entirely. A naive "validate and decrement"
design either oversells a limited coupon (validate without reserving) or burns a
customer's one allowed use on an abandoned cart (decrement without releasing).

The Coupon Engine is a backend service that makes coupon redemption a **two-phase
commit**: a *reserve* that holds capacity and quotes a discount, and a *confirm*
that turns the hold into a redemption — with a release path for everything in
between.

## 2. Goals

| # | Goal | Measured by |
|---|---|---|
| G1 | Quote a correct discount for a coupon + order amount | Unit tests on the calculator across percentage/fixed, min-order, and cap cases |
| G2 | Never redeem a coupon past its `coupon_usage_limit` | Two-connection concurrency test cannot oversell the last slot |
| G3 | Never let one user redeem the same coupon twice | Partial unique index rejects the second active usage row |
| G4 | Never permanently burn capacity on an abandoned checkout | Pending reservations expire after a TTL and return their slot |
| G5 | Every failure is a stable, documented machine code | Every error code in the API contract has an integration test |

## 3. Non-goals (explicitly out of scope)

- **Any frontend.** The caller is another backend service. No HTML, no JS.
- **User authentication.** `user_id` arrives in the request body and is trusted.
- **Coupon administration.** No create/update/deactivate endpoints. Coupons are
  inserted by `seed.py` and by test factories.
- **`free_shipping` and `cashback` coupon types.** The enum carries all three
  values so the schema is stable, but only `discount` computes a benefit. The
  other two return `422 unsupported_coupon_type`.
- **Stacking / combining multiple coupons on one order.** One coupon, one order.
- **Background workers, schedulers, cron.** Expiry is evaluated lazily on read.
- **Partial redemption.** Confirming an amount other than the reserved discount
  is an error, not a partial use.
- **Currency handling.** Single implicit currency; no `currency` field.
- **Refund / reversal of a confirmed redemption.**
- **Rate limiting, observability stack, CI pipeline, deployment.**

## 4. Users and flow

**Actor:** the caller's checkout/order service (server-to-server, holds an API key).

```
1. Checkout renders available coupons        →  GET  /api/v1/coupons
2. Customer picks one; checkout sends its id →  POST /api/v1/coupons/reserve
       ← 201 { reservation_id, discount_amount, final_amount, expires_at }
       ← 4xx { error: { code, message } }        (coupon not applicable)
3. Checkout shows the discount. Customer pays.
4. Order is placed                           →  POST /api/v1/coupons/confirm
       ← 200 { status: "used" }
   Customer abandons instead                 →  POST /api/v1/coupons/cancel
       ← 200 { status: "cancelled" }
   Customer does nothing                     →  reservation lapses after TTL
```

The reservation is the unit of truth. Between step 2 and step 4 the coupon's
capacity is *held*: it counts against `coupon_usage_limit` and against the
user's one-per-user allowance, but it is not yet a redemption.

## 5. Decisions (from the grill)

| # | Question | Decision |
|---|---|---|
| D1 | Coupon lookup key | Client sends `coupon_id`. A `GET /api/v1/coupons` listing supplies `{coupon_id, coupon_code}` pairs, so the client resolves the code the customer typed before calling reserve. |
| D2 | Scope | Flask backend + Postgres only. |
| D3 | Auth | Trusted service-to-service. Static `X-API-Key` header on every endpoint; `user_id` taken from the body as-is. |
| D4 | Coupon types | `discount` only. Enum carries all three; the others 422. |
| D5 | Per-user limit | Hard one-use-per-user, enforced by a partial unique index on `(coupon_id, user_id)` where `usage_status IN ('pending','used')`. |
| D6 | Pending TTL | Reservations carry `expires_at` (default 15 min). Lapsed rows are transitioned to `expired` **lazily**, inside the transaction of any later reserve/confirm/cancel/read touching that coupon. No worker. |
| D7 | Counter timing | `coupon_usage_count` increments at **reserve**, and decrements when a reservation becomes `cancelled` or `expired`. Confirm does not change it. |
| D8 | Concurrency | Reserve opens a transaction and takes `SELECT … FOR UPDATE` on the coupon row before re-checking the limit and inserting the usage row. |
| D9 | Money | `NUMERIC(12,2)` in Postgres, decimal **strings** on the wire (`"120.50"`), Python `Decimal` throughout, `ROUND_HALF_UP` to 2dp. |
| D10 | Reserve handle | Reserve returns `reservation_id` (the usage row's UUID PK); confirm/cancel/status all address it. |
| D11 | Amount mismatch | Confirm's `usage_amount` must equal the reserved `discount_amount` exactly, else `409 amount_mismatch` and the reservation stays `pending`. |
| D12 | Extra endpoints | `POST /coupons/cancel` and `GET /reservations/{id}` are in. No `/health`. |
| D13 | Migrations | SQLAlchemy models + Alembic. |
| D14 | Test DB | Real Postgres via `docker-compose` on `localhost:5433`; schema applied once per session, tables truncated between tests. |
| D15 | Seeding | `seed.py` with representative coupons + pytest factory fixtures. No admin API. |
| D16 | Done bar | `uv run pytest -q` exits 0, including the two-connection concurrency test. |

## 6. Assumptions

These were not asked but had to be settled to write the contracts. Each is a
candidate for correction before execution starts.

- **A1 — `max_discount_amount` caps, it does not reject.** The brief said "if the
  discount amount is more than the `max_discount_amount`", which could mean
  either. Universal coupon semantics are to cap: a 20%-off coupon capped at ₹100
  on a ₹1000 order yields ₹100, not an error. Implemented as a cap.
- **A2 — `min_order_amount` rejects.** `order_amount < min_order_amount` →
  `422 order_below_minimum`. This one is unambiguous in the brief.
- **A3 — `coupon_usage_limit` NULL means unlimited.** Global limit checks are
  skipped when null. The per-user rule (D5) still applies.
- **A4 — `max_discount_amount` NULL means uncapped.**
- **A5 — the discount is capped at the order amount.** A ₹500 fixed coupon on a
  ₹300 order discounts ₹300, not ₹500; `final_amount` never goes negative.
- **A6 — expired means `coupon_expiration_date <= now()`** (exclusive end).
- **A7 — `user_id` is an opaque string**, not a foreign key. There is no users
  table in this service.
- **A8 — schema extensions.** The brief's `coupon_usage_table` lacked a primary
  key and any record of what was quoted. Added: `usage_id` (PK, = the
  `reservation_id`), `order_amount`, `discount_amount` (the quote), and
  `expires_at` (the TTL). `usage_status` gains `cancelled` and `expired`
  alongside `pending`/`used`. Without these, D6/D7/D10/D11 are not implementable.
- **A9 — single-node deployment.** Row locking is sufficient; no distributed lock.
- **A10 — `coupon_code` is unique and matched case-insensitively** by the listing
  endpoint's optional `?code=` filter.

## 7. Functional requirements

**FR1 — List coupons.** `GET /api/v1/coupons` returns active, unexpired coupons
with their ids and codes. Optional `?code=` filter for exact (case-insensitive)
code lookup.

**FR2 — Reserve.** `POST /api/v1/coupons/reserve` with `{coupon_id, user_id,
order_amount}`. In one transaction, under a row lock on the coupon:
expire lapsed reservations → check status, expiry, per-user, global limit,
minimum order, coupon type → compute the discount → insert a `pending` usage row
→ increment `coupon_usage_count`. Returns `201` with the quote and
`reservation_id`.

**FR3 — Confirm.** `POST /api/v1/coupons/confirm` with `{reservation_id,
usage_amount}`. Transitions `pending → used`, sets `usage_date`, leaves the
counter alone. Rejects a mismatched amount, an already-terminal reservation, or
a lapsed one.

**FR4 — Cancel.** `POST /api/v1/coupons/cancel` with `{reservation_id}`.
Transitions `pending → cancelled` and decrements the counter.

**FR5 — Read reservation.** `GET /api/v1/reservations/{reservation_id}` returns
the current state, applying lazy expiry first.

**FR6 — Errors.** Every rejection is `{"error": {"code", "message", "field"?}}`
with a stable `code`. The full table is in `plan/contracts/api-contract.md`.

**FR7 — Auth.** Every endpoint requires `X-API-Key`. Missing or wrong →
`401 unauthenticated`.

## 8. Non-functional requirements

- **Correctness under concurrency** is the headline requirement (G2, G3). The
  concurrency test is a release gate, not a nice-to-have.
- **No money loses precision.** No `float` touches an amount anywhere — wire,
  service, or database.
- **Deterministic tests.** `now()` is injectable so expiry and TTL are tested
  without sleeping.
- **Idempotency-adjacent.** Confirm and cancel on an already-terminal
  reservation return a clear `409`, never a silent double-apply.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Counter drift between `coupon_usage_count` and the real usage rows | Every mutation of the counter happens inside the same transaction as the usage-row write, under the coupon row lock. A test asserts the invariant `usage_count == count(active usage rows)` after a randomized mutation sequence. |
| Lazy expiry never fires for a coupon nobody touches again | Accepted. Capacity is only "wrong" while nobody is competing for it; the first competing reserve corrects it. Documented, not fixed. |
| `SELECT … FOR UPDATE` serializes all reserves on a hot coupon | Accepted at this scale. The lock is held for a single short transaction. |
| Contract drift between the HTTP layer and the service layer (built in parallel) | `plan/contracts/module-contract.md` is frozen before either starts; the integration phase runs both against a real database. |

## 10. Success criteria

The plan is done when `uv run pytest -q` exits 0 against a real Postgres and
covers: the discount calculator's cases, every error code in the API contract,
the full reserve → confirm and reserve → cancel and reserve → expire lifecycles,
the counter invariant, and the two-connection oversell test.
