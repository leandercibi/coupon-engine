# Module Contract — internal Python boundaries v1

**Status:** frozen
**Owner task:** T01
**Consumers:** T03 (domain calculator), T05 (service layer), T06 (http layer), T07 (e2e)
**Frozen at:** 2026-08-12

> T05 and T06 are built **in parallel**. Neither reads the other's code. This
> document is the only thing they share, and it is why they can run concurrently.

## Package layout and ownership

```
app/
  __init__.py          create_app()                         — T01
  config.py            Config                               — T01
  db.py                engine, SessionLocal, session scope   — T01
  domain/
    __init__.py
    discount.py        compute_discount()                    — T03
  models/
    __init__.py        SQLAlchemy models                     — T02
  services/
    __init__.py
    errors.py          CouponError hierarchy                 — T05
    coupon_service.py  reserve/confirm/cancel/get/list       — T05
  api/
    __init__.py        register_blueprints(app)              — T06
    routes.py          Flask blueprint                       — T06
    schemas.py         request parsing + response building   — T06
    errors.py          CouponError -> HTTP envelope mapping  — T06
    auth.py            X-API-Key check                       — T06
```

A task edits only the files it owns. `app/services/errors.py` and
`app/api/errors.py` are different files with different jobs and different owners.

## Shared value types

Defined in `app/domain/discount.py` (T03) as frozen dataclasses so T03 has no
dependency on SQLAlchemy and can be unit-tested with no database.

```python
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime

@dataclass(frozen=True)
class CouponRules:
    """The subset of a coupon the calculator needs. Built from a model row by T05."""
    coupon_type: str            # "discount" | "free_shipping" | "cashback"
    discount_type: str          # "percentage" | "fixed"
    discount_value: Decimal
    min_order_amount: Decimal
    max_discount_amount: Decimal | None
```

## `app/domain/discount.py` — owned by T03

```python
MONEY = Decimal("0.01")   # quantization unit

def compute_discount(rules: CouponRules, order_amount: Decimal) -> Decimal:
    """Return the discount this coupon is worth on this order.

    Pure. No I/O, no clock, no database. Assumes the caller has already
    validated coupon status, expiry, limits, and the minimum-order rule —
    this function only does arithmetic.
    """
```

Behaviour, exactly:

1. `percentage` → `order_amount * discount_value / 100`.
   `fixed` → `discount_value`.
2. Quantize to 2dp with `ROUND_HALF_UP`.
3. If `max_discount_amount` is not None, cap: `min(discount, max_discount_amount)`.
4. Cap at the order: `min(discount, order_amount)` — the result is never more
   than the order and never negative. (PRD assumption A5.)
5. Return the quantized `Decimal`.

Raises `ValueError` if `order_amount <= 0` or `rules.coupon_type != "discount"`.
Callers must not pass an unsupported type; T05 checks that first and raises
`UnsupportedCouponType` before reaching here.

Worked cases T03 must satisfy:

| discount_type | value | order | min | max | result | why |
|---|---|---|---|---|---|---|
| percentage | 20.00 | 250.00 | 100 | 50.00 | **50.00** | 50 uncapped → capped at 50 |
| percentage | 20.00 | 200.00 | 0 | 50.00 | **40.00** | under the cap |
| percentage | 10.00 | 99.99 | 0 | null | **10.00** | 9.999 → ROUND_HALF_UP → 10.00 |
| percentage | 100.00 | 80.00 | 0 | null | **80.00** | full discount, floored at the order |
| fixed | 500.00 | 300.00 | 0 | null | **300.00** | capped at the order (A5) |
| fixed | 50.00 | 300.00 | 0 | 30.00 | **30.00** | explicit cap wins |

## `app/services/errors.py` — owned by T05

```python
class CouponError(Exception):
    code: str          # stable machine string from the API contract
    http_status: int   # the status the API contract assigns to that code
    message: str       # human readable, safe to return to the caller
```

Concrete subclasses, one per non-`400`/`401`/`500` code in the API contract:

| Class | `code` | `http_status` |
|---|---|---|
| `CouponNotFound` | `coupon_not_found` | 404 |
| `ReservationNotFound` | `reservation_not_found` | 404 |
| `CouponInactive` | `coupon_inactive` | 409 |
| `CouponExpired` | `coupon_expired` | 409 |
| `UsageLimitReached` | `usage_limit_reached` | 409 |
| `AlreadyUsedByUser` | `already_used_by_user` | 409 |
| `ReservationNotPending` | `reservation_not_pending` | 409 |
| `ReservationExpired` | `reservation_expired` | 409 |
| `AmountMismatch` | `amount_mismatch` | 409 |
| `OrderBelowMinimum` | `order_below_minimum` | 422 |
| `UnsupportedCouponType` | `unsupported_coupon_type` | 422 |

`400 invalid_field`, `401 unauthenticated`, and `500 internal_error` are raised
by the HTTP layer (T06) and never by the service — the service never sees a
malformed request.

T06 maps **any** `CouponError` generically:
`{"error": {"code": e.code, "message": e.message}}` with `e.http_status`. It must
not enumerate the subclasses; adding a subclass must not require an HTTP-layer
change.

## `app/services/coupon_service.py` — owned by T05

All functions take an explicit SQLAlchemy `Session` as the first positional
argument and everything else keyword-only. None of them commit — **the caller
owns the transaction boundary** (T06 commits on success, rolls back on any
exception). All of them take the coupon row lock described in the data-model
contract.

```python
def list_coupons(session, *, code: str | None = None) -> list[CouponRow]: ...

def reserve(session, *, coupon_id: UUID, user_id: str,
            order_amount: Decimal, now: datetime) -> UsageRow: ...

def confirm(session, *, reservation_id: UUID,
            usage_amount: Decimal, now: datetime) -> UsageRow: ...

def cancel(session, *, reservation_id: UUID, now: datetime) -> UsageRow: ...

def get_reservation(session, *, reservation_id: UUID,
                    now: datetime) -> UsageRow: ...
```

- `CouponRow` and `UsageRow` are the SQLAlchemy model instances from
  `app/models` (T02). T06 serializes them; it does not mutate them.
- **`now` is always injected**, never read from inside the service. This is what
  makes TTL and expiry testable without sleeping. T06 passes
  `datetime.now(timezone.utc)`.
- Every function raises only `CouponError` subclasses for expected failures.
  Anything else propagates and becomes `500 internal_error`.
- `list_coupons` filters to `coupon_status = 'active'` and
  `coupon_expiration_date > now()` — but takes no `now` because it delegates to
  SQL `now()`; it performs no sweep and takes no lock.

## `app/api/__init__.py` — owned by T06

```python
def register_blueprints(app) -> None:
    """Attach every /api/v1 route to the Flask app. Called by create_app()."""
```

T01's `create_app()` contains exactly this call site:

```python
from app.api import register_blueprints
register_blueprints(app)
```

T01 writes that import and call against this signature before T06 exists. T06
provides the function. Neither task edits the other's file.

## Serialization rules — owned by T06

- Money: `str(value.quantize(Decimal("0.01")))` — always 2dp, always a string.
- Timestamps: `value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")`.
- UUIDs: `str(value)`.
- `final_amount` is computed at serialization time as
  `order_amount - discount_amount`. It is **not** a database column.

## Amendment

This contract is frozen. A task that finds it wrong or insufficient **stops and
reports** — it does not implement a deviation and it does not edit this file.

Because T05 and T06 run concurrently against this document, a unilateral change
to any signature here breaks a sibling that is building at the same moment.
That is a `contract`-severity deviation under `plan/PROTOCOL.md` §4: stop
immediately, do not implement it.
