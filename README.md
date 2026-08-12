# Coupon Engine

A backend service that applies coupons to an order — as a **two-phase commit**,
not a single "use the coupon" call.

The caller is another backend service (checkout/orders). There is no UI.

---

## 1. Read this first: reserve and confirm are two different things

Applying a coupon is not one moment in time. The customer sees a discount at
checkout, and the order is placed seconds later — or never. A naive design
either **oversells** a limited coupon (validate now, decrement later) or
**burns** a customer's one allowed use on a cart they abandoned (decrement now,
never release).

So redemption is split in two:

| Phase | Endpoint | What it means |
|---|---|---|
| **Reserve** | `POST /api/v1/coupons/reserve` | Quote the discount **and hold capacity**. The slot is taken but the coupon is *not* redeemed. Returns a `reservation_id`. |
| **Confirm** | `POST /api/v1/coupons/confirm` | The order was placed. The hold becomes a redemption. |
| **Cancel** | `POST /api/v1/coupons/cancel` | The order was not placed. The hold is released and the capacity returns. |
| *(nothing)* | — | The hold **lapses** on its own after `RESERVATION_TTL_MINUTES` (default 15) and the capacity returns. |

Between reserve and confirm the capacity is *held*: it counts against the
coupon's `coupon_usage_limit` and against the user's one-per-user allowance, but
it is not yet a redemption.

**The two mistakes this design exists to prevent, and the one it invites:**

- A caller that treats `reserve` as "redeem" and never calls confirm or cancel
  leaks capacity for up to the TTL.
- A caller that reserves and lets the customer sit on the checkout page for
  twenty minutes will get `409 reservation_expired` at confirm. Reserve late.

### The reservation state machine

Every reservation is one row with one of four states. `pending` is the only
non-terminal one; the three terminal states are never left.

```
                      confirm  (usage_amount == discount_amount)
                   ┌──────────────────────────────────────────►  used
                   │
   reserve         │  cancel
  ──────────►  pending ────────────────────────────────────────►  cancelled
   (201)           │
                   │  expires_at passes, and something later
                   │  touches this coupon (lazy sweep)
                   └──────────────────────────────────────────►  expired
```

| State | `coupon_usage_count` | Meaning |
|---|---|---|
| `pending` | counted | Capacity held, discount quoted, not redeemed |
| `used` | counted | Redeemed. Terminal. |
| `cancelled` | released | Explicitly released by the caller. Terminal. |
| `expired` | released | Lapsed past `expires_at`. Terminal. |

Two consequences worth internalising:

- The counter moves at **reserve** (`+1`) and at **cancel/expire** (`-1`).
  **Confirm does not change it** — the capacity was taken at reserve.
- Expiry is **lazy**. Nothing runs in the background. A lapsed reservation is
  flipped to `expired` only when the next reserve/confirm/cancel/read touches
  that coupon. Capacity is therefore only ever "wrong" while nobody is competing
  for it; the first competing reserve corrects it.

Full request/response detail, every error code, and real worked examples:
**[`docs/api-usage.md`](docs/api-usage.md)**.

---

## 2. Setup

Full instructions, environment variables and troubleshooting live in
**[`docs/dev-setup.md`](docs/dev-setup.md)**. The short version:

### Prerequisites

- **Python 3.12** and [`uv`](https://docs.astral.sh/uv/).
- **PostgreSQL 16 already installed and running on this machine, with a
  reachable database `demo_db`.** There is **no `docker-compose.yml`** and
  nothing in this project starts, installs, or containerises a database. The
  server is treated as a pre-existing resource that must be up *before* any
  command here works.

The reference environment is Homebrew `postgresql@16` on `localhost:5432`, with
a passwordless local-trust role `leander` owning `demo_db`. Check it:

```bash
psql postgresql://leander@localhost:5432/demo_db -c 'select version()'
# not running?  brew services start postgresql@16
```

`demo_db` is **shared with another project** (it holds that project's
`public.users` and `public.alembic_version`). This service therefore keeps
everything it owns inside its own Postgres schema — `coupon` for the
application, `coupon_test` for the tests — and `public` is excluded from the
connection's `search_path`. Nothing in `public` may be created, altered,
truncated or dropped. See [`docs/dev-setup.md`](docs/dev-setup.md).

### Three commands to a running, seeded stack

```bash
uv sync                                    # 1. dependencies
cp .env.example .env                       #    then set COUPON_API_KEY — the app
                                           #    refuses to boot without it
uv run alembic upgrade head                # 2. create the coupon schema + tables
uv run python seed.py                      # 3. insert ten representative coupons
```

Then run the API:

```bash
uv run flask --app 'app:create_app' run --port 5055
```

`seed.py` is idempotent (it matches on `upper(coupon_code)` and leaves existing
rows alone) and prints each coupon's `coupon_id` and `coupon_code`, so you can
paste an id straight into a request.

### Tests

```bash
uv run pytest -q
```

The suite needs the **same Postgres server up** — it is not mocked. It migrates
and truncates the `coupon_test` schema (`TEST_DB_SCHEMA`) in the same `demo_db`,
never `public`, and never creates a database. To run against your own schema
instead:

```bash
TEST_DB_SCHEMA=coupon_test_mine uv run pytest -q
```

A missing database server surfaces as a connection error at fixture setup, not
as a skipped test.

---

## 3. Project layout

| Path | What lives there |
|---|---|
| `app/` | The service. `config.py` (the only module that reads the environment), `db.py` (engine, session, `search_path` isolation), `api/` (routes, auth, request schemas, error envelope), `services/` (the transactional coupon logic), `domain/` (the pure discount calculator), `models/` (SQLAlchemy tables) |
| `tests/` | pytest suite against real Postgres — unit, API-contract, end-to-end lifecycle, invariants, and the two-connection concurrency test |
| `migrations/` | Alembic environment and versions. `alembic.ini` deliberately has **no** `sqlalchemy.url`; the URL and schema come from `app/config.py` |
| `docs/` | [`dev-setup.md`](docs/dev-setup.md) (setup, env vars, troubleshooting) and [`api-usage.md`](docs/api-usage.md) (the caller's guide) |
| `plan/` | The [PRD](plan/PRD.md), the frozen contracts, per-task briefs, reports and the deviations log. `plan/contracts/api-contract.md` is the authoritative API reference |
| `seed.py` | Ten representative coupons for local use |

---

## 4. Design decisions

The reasoning behind each of these is in **[`plan/PRD.md`](plan/PRD.md)** §5.
Two of them were amended after the PRD was written; those rows say so.

| # | Decision |
|---|---|
| D1 | **Coupons are addressed by `coupon_id`, not by code.** `GET /api/v1/coupons` supplies `{coupon_id, coupon_code}` pairs so the client resolves the code the customer typed before reserving. |
| D2 | **Scope is a Flask backend plus Postgres.** Nothing else. |
| D3 | **Trusted service-to-service auth.** A static `X-API-Key` header on every endpoint; `user_id` is taken from the request body as-is. |
| D4 | **Only `coupon_type = discount` computes a benefit.** The enum carries `free_shipping` and `cashback` so the schema is stable, but both return `422 unsupported_coupon_type`. |
| D5 | **One use per user, hard.** Enforced by a partial unique index on `(coupon_id, user_id)` where `usage_status IN ('pending','used')` — so a *hold* already consumes the allowance, and cancelling gives it back. |
| D6 | **Reservations expire after `RESERVATION_TTL_MINUTES` (default 15), swept lazily.** A lapsed row is transitioned to `expired` inside the transaction of the next reserve/confirm/cancel/read touching that coupon. No worker, no cron. |
| D7 | **The counter moves at reserve, not at confirm.** `coupon_usage_count` is incremented on reserve and decremented when a reservation becomes `cancelled` or `expired`. Confirm leaves it alone. |
| D8 | **Reserve takes `SELECT … FOR UPDATE` on the coupon row** before re-checking the limit and inserting the usage row, so two concurrent reserves cannot oversell the last slot. |
| D9 | **Money is `NUMERIC(12,2)` in Postgres, decimal *strings* on the wire, `Decimal` in Python, `ROUND_HALF_UP` to 2dp.** No `float` touches an amount anywhere. **Amended** ([ORCH-02](plan/deviations/ORCH-02.md)): an amount carries at most **10 integer digits** — `9999999999.99` is the maximum, and anything larger is `400 invalid_field` naming the field rather than an overflow. |
| D10 | **Reserve returns a `reservation_id`** (the usage row's UUID primary key). Confirm, cancel and the reservation read all address it. |
| D11 | **Confirm's `usage_amount` must equal the reserved `discount_amount` exactly.** Otherwise `409 amount_mismatch`, and the reservation is left `pending` so the caller can retry with the right amount. It is a checksum, not an instruction. |
| D12 | **`POST /coupons/cancel` and `GET /reservations/{id}` are in scope.** There is deliberately no `/health`. |
| D13 | **SQLAlchemy models plus Alembic migrations.** |
| D14 | **Tests run against a real Postgres, never a mock or SQLite.** **Amended** ([ORCH-01](plan/deviations/ORCH-01.md)): the PRD's `docker-compose` database on `localhost:5433` was replaced by the developer's **pre-existing local PostgreSQL 16 on `localhost:5432`**, database `demo_db`, isolated in schema `coupon_test`. There is no `docker-compose.yml`. |
| D15 | **Coupons are inserted by `seed.py` and by pytest factory fixtures.** There is no admin API. |
| D16 | **The done bar is `uv run pytest -q` exiting 0**, including the two-connection concurrency test that proves the last slot cannot be oversold. |

---

## 5. Not implemented

Deliberate non-goals ([`plan/PRD.md`](plan/PRD.md) §3). None of these exist, and
none are hidden behind a flag:

- **No frontend.** No HTML, no JS, no browser client. The caller is a backend
  service, and there is no CORS.
- **No user authentication.** `user_id` arrives in the request body and is
  trusted as sent. The only credential is the shared `X-API-Key`.
- **No coupon administration.** No create/update/deactivate/delete endpoints.
  Coupons come from `seed.py` and test factories.
- **No `free_shipping`, no `cashback`.** The enum carries the values; only
  `discount` computes a benefit. The other two return
  `422 unsupported_coupon_type`.
- **No stacking.** One coupon per order. There is no way to combine two.
- **No partial redemption.** Confirming an amount other than the reserved
  `discount_amount` is `409 amount_mismatch`, not a partial use.
- **No refunds or reversal.** A `used` reservation is terminal — there is no way
  to un-redeem it. Cancel only works on a `pending` hold.
- **No currency handling.** A single implicit currency; there is no `currency`
  field, and sending one is `400 invalid_field`.
- **No background workers, schedulers or cron.** Expiry is evaluated lazily on
  read (D6).
- **No rate limiting, no pagination, no observability stack, no CI pipeline, no
  deployment.** This is a local development artefact.

---

## 6. Where the truth lives

`plan/contracts/api-contract.md` is the frozen, authoritative API reference —
[`docs/api-usage.md`](docs/api-usage.md) is a guide to it, not a replacement for
it. Where the two could ever disagree, the contract wins.
