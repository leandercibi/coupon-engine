# Data Model Contract — coupon-engine v1

**Status:** frozen
**Owner task:** T01
**Consumers:** T02 (models + migration), T04 (seed + fixtures), T05 (service layer)
**Frozen at:** 2026-08-12

> Frozen means authoritative. The migration in T02 must produce exactly this
> schema; T04 and T05 build against it without reading T02's code.

## Engine

PostgreSQL 16. Extension `pgcrypto` enabled for `gen_random_uuid()`.

All money columns are `NUMERIC(12,2)`. No `float`, `real`, or `double precision`
appears anywhere in this schema. All timestamps are `TIMESTAMPTZ` and are stored
in UTC.

## Enums

Native Postgres enum types, created by the migration:

```sql
CREATE TYPE coupon_type_enum   AS ENUM ('discount', 'free_shipping', 'cashback');
CREATE TYPE discount_type_enum AS ENUM ('percentage', 'fixed');
CREATE TYPE coupon_status_enum AS ENUM ('active', 'inactive');
CREATE TYPE usage_status_enum  AS ENUM ('pending', 'used', 'cancelled', 'expired');
```

`free_shipping` and `cashback` exist in the type but are rejected at the
application layer with `422 unsupported_coupon_type` (see the API contract).
The enum carries them so the schema does not need a migration when they are
implemented.

## Table `coupon_details`

```sql
CREATE TABLE coupon_details (
  coupon_id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  coupon_code            TEXT NOT NULL,
  coupon_type            coupon_type_enum   NOT NULL,
  discount_type          discount_type_enum NOT NULL,
  discount_value         NUMERIC(12,2) NOT NULL,
  min_order_amount       NUMERIC(12,2) NOT NULL DEFAULT 0,
  max_discount_amount    NUMERIC(12,2),
  coupon_expiration_date TIMESTAMPTZ NOT NULL,
  coupon_usage_limit     INTEGER,
  coupon_usage_count     INTEGER NOT NULL DEFAULT 0,
  coupon_status          coupon_status_enum NOT NULL DEFAULT 'active',
  coupon_created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

  CONSTRAINT ck_discount_value_positive   CHECK (discount_value > 0),
  CONSTRAINT ck_percentage_ceiling        CHECK (discount_type <> 'percentage' OR discount_value <= 100),
  CONSTRAINT ck_min_order_non_negative    CHECK (min_order_amount >= 0),
  CONSTRAINT ck_max_discount_positive     CHECK (max_discount_amount IS NULL OR max_discount_amount > 0),
  CONSTRAINT ck_usage_limit_positive      CHECK (coupon_usage_limit IS NULL OR coupon_usage_limit > 0),
  CONSTRAINT ck_usage_count_non_negative  CHECK (coupon_usage_count >= 0)
);

CREATE UNIQUE INDEX uq_coupon_code_ci ON coupon_details (upper(coupon_code));
```

| Column | Meaning |
|---|---|
| `coupon_code` | Human-typed code. Unique case-insensitively (`uq_coupon_code_ci`). Stored with its original casing. |
| `discount_value` | For `percentage`, a percent: `20.00` means 20%. For `fixed`, a money amount. |
| `min_order_amount` | Orders strictly below this are rejected `422 order_below_minimum`. `0` means no minimum. |
| `max_discount_amount` | **Cap**, not a rejection threshold. `NULL` = uncapped. See PRD assumption A1. |
| `coupon_usage_limit` | Total active usages allowed across all users. `NULL` = unlimited. |
| `coupon_usage_count` | Denormalized count of `pending` + `used` usage rows. Maintained transactionally — see the invariant below. |

`coupon_usage_limit` and `coupon_usage_count` are `INTEGER`, not money, and are
never serialized as strings.

## Table `coupon_usage`

```sql
CREATE TABLE coupon_usage (
  usage_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  coupon_id         UUID NOT NULL REFERENCES coupon_details(coupon_id) ON DELETE RESTRICT,
  user_id           TEXT NOT NULL,
  order_amount      NUMERIC(12,2) NOT NULL,
  discount_amount   NUMERIC(12,2) NOT NULL,
  usage_amount      NUMERIC(12,2),
  usage_status      usage_status_enum NOT NULL DEFAULT 'pending',
  usage_date        TIMESTAMPTZ,
  expires_at        TIMESTAMPTZ NOT NULL,
  usage_created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  usage_updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

  CONSTRAINT ck_user_id_non_empty       CHECK (length(user_id) BETWEEN 1 AND 128),
  CONSTRAINT ck_order_amount_positive   CHECK (order_amount > 0),
  CONSTRAINT ck_discount_non_negative   CHECK (discount_amount >= 0),
  CONSTRAINT ck_discount_within_order   CHECK (discount_amount <= order_amount),
  CONSTRAINT ck_usage_amount_set_iff_used
    CHECK ((usage_status = 'used') = (usage_amount IS NOT NULL AND usage_date IS NOT NULL))
);

-- The per-user rule (PRD D5): a user may hold at most one non-terminal or
-- redeemed usage per coupon. Cancelled and expired rows are excluded, which is
-- what lets a released reservation return the user's allowance.
CREATE UNIQUE INDEX uq_coupon_user_active
  ON coupon_usage (coupon_id, user_id)
  WHERE usage_status IN ('pending', 'used');

CREATE INDEX ix_usage_pending_expiry
  ON coupon_usage (coupon_id, expires_at)
  WHERE usage_status = 'pending';
```

`usage_id` **is** the `reservation_id` exposed by the API. There is no separate
identifier.

`ix_usage_pending_expiry` exists specifically to make lazy expiry cheap: the
sweep is `WHERE coupon_id = $1 AND usage_status = 'pending' AND expires_at <= now()`.

### `usage_status` state machine

```
                    confirm (amount matches)
  pending  ──────────────────────────────────►  used        (terminal)
     │
     ├── cancel ──────────────────────────────►  cancelled   (terminal)
     │
     └── lazy sweep, expires_at <= now() ─────►  expired     (terminal)
```

No transition out of a terminal state. Any attempt returns
`409 reservation_not_pending`. A `pending` row past `expires_at` that receives a
`cancel` becomes `cancelled` (not `expired`) — cancel wins the race.

## Counter invariant

At the end of every committed transaction:

```sql
coupon_details.coupon_usage_count
  = (SELECT count(*) FROM coupon_usage
     WHERE coupon_id = coupon_details.coupon_id
       AND usage_status IN ('pending', 'used'))
```

This invariant is a **test assertion**, not a database constraint. T05 owns
keeping it true; T07 owns asserting it after mutation sequences.

Between transactions the invariant may be *stale but not wrong*: lapsed pending
rows still count until a sweep runs. The sweep runs inside every reserve,
confirm, cancel, and reservation read for the affected coupon, so any operation
that could be affected by the staleness corrects it first.

## Transaction and locking rules

Every write path follows this shape:

```sql
BEGIN;
  SELECT * FROM coupon_details WHERE coupon_id = $1 FOR UPDATE;   -- serialize
  -- sweep lapsed pending rows for this coupon, adjust the counter
  -- run the checks in the API contract's documented order
  -- insert/update the usage row, adjust the counter
COMMIT;
```

The coupon row lock is taken **first**, before reading any usage row, on every
path — reserve, confirm, cancel, and reservation read. Taking it consistently
first is what prevents deadlock between two operations on the same coupon.

For confirm / cancel / read, the `coupon_id` is resolved from the reservation
before the lock is taken, so the order is: read reservation (no lock) → lock its
coupon → re-read the reservation under the lock → act. The re-read is required;
the first read is only to find the coupon.

Isolation level: default `READ COMMITTED`. The explicit row lock makes a higher
level unnecessary.

## Migration requirements

- Alembic, one initial revision creating extension, enums, tables, indexes, and
  constraints in that order.
- `downgrade()` must fully reverse it, dropping enums last.
- The migration must be runnable against an empty database and must be
  idempotent to re-run only in the sense that `alembic upgrade head` twice is a
  no-op the second time (Alembic handles this).

## Amendment

This contract is frozen. A task that finds it wrong or insufficient **stops and
reports** — it does not implement a deviation and it does not edit this file.

To amend: raise it, the owner task (T01) updates this document and bumps the
version, and every consumer task is re-briefed. Adding a column to satisfy a
task's convenience without amending here is exactly the failure this document
prevents.
