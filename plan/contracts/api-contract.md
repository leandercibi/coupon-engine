# API Contract — coupon-engine v1

**Status:** frozen
**Owner task:** T01
**Consumers:** T05 (service), T06 (http layer), T07 (e2e tests), T08 (concurrency tests)
**Frozen at:** 2026-08-12
**Amended at:** 2026-08-12 by the orchestrator on the user's instruction — v1
stated no upper bound on money, so a contract-valid amount could overflow
`NUMERIC(12,2)` and fault as `500`. Found by T07. See
`plan/deviations/ORCH-02.md`. Also unresolved in v1 and tracked there: the
`404 not_found` code is specified in prose but missing from the error-code table.

> Frozen means authoritative. Producer and consumer both build against this
> document, not against each other's code. See `## Amendment` before changing it.

## Conventions

- Base path: `/api/v1`
- Content type: `application/json; charset=utf-8` on request and response
- Auth: `X-API-Key: <key>` on **every** endpoint. No public endpoints.
- Timestamps: RFC 3339 UTC with `Z`, e.g. `2026-08-12T09:30:00Z`
- Ids: UUIDv4, lowercase, hyphenated, as JSON strings
- `user_id`: opaque non-empty string, max 128 chars. Trusted as sent.
- **Money: JSON strings, never numbers.** `"120.50"` — exactly 2 decimal places
  on output. On input, 0–2 decimal places accepted; more is `invalid_field`.
  Must be non-negative. No currency symbols, no thousands separators.
- **Money has a maximum: at most 10 integer digits**, i.e. `9999999999.99`. A
  larger value is `400 invalid_field` naming that field. This mirrors the
  storage type `NUMERIC(12,2)` in `data-model.md`; see the amendment note below.
- Unknown request fields are rejected with `400 invalid_field`.
- Request bodies must be JSON objects; anything else is `400 invalid_field`.

## Error envelope

Every non-2xx response:

```json
{ "error": { "code": "usage_limit_reached", "message": "Human readable.", "field": "order_amount" } }
```

`code` is a stable machine string — consumers branch on `code`, never on
`message`. `field` is present only for validation errors (`invalid_field`) and
must be omitted otherwise.

| Status | code | Meaning |
|---|---|---|
| 400 | `invalid_field` | Request failed validation (missing, malformed, unknown, or out-of-range field) |
| 401 | `unauthenticated` | `X-API-Key` missing or wrong |
| 404 | `coupon_not_found` | `coupon_id` does not exist |
| 404 | `reservation_not_found` | `reservation_id` does not exist |
| 409 | `coupon_inactive` | `coupon_status` is not `active` |
| 409 | `coupon_expired` | `coupon_expiration_date <= now()` |
| 409 | `usage_limit_reached` | Active usages have reached `coupon_usage_limit` |
| 409 | `already_used_by_user` | This `user_id` already holds a `pending` or `used` usage for this coupon |
| 409 | `reservation_not_pending` | Reservation is already `used`, `cancelled`, or `expired` |
| 409 | `reservation_expired` | Reservation's `expires_at` has passed; it was expired on read |
| 409 | `amount_mismatch` | Confirm's `usage_amount` != the reserved `discount_amount` |
| 422 | `order_below_minimum` | `order_amount < min_order_amount` |
| 422 | `unsupported_coupon_type` | `coupon_type` is `free_shipping` or `cashback` |
| 500 | `internal_error` | Unhandled server fault. Body carries no detail. |

Validation (`400`) is evaluated **before** auth is applied to the body but
**after** the API key check — a request with a bad key gets `401` regardless of
its body. Within a request, checks run in the order listed under each endpoint.

## Types

```ts
type CouponType   = "discount" | "free_shipping" | "cashback"
type DiscountType = "percentage" | "fixed"
type CouponStatus = "active" | "inactive"
type UsageStatus  = "pending" | "used" | "cancelled" | "expired"

type Coupon = {
  coupon_id: string                    // uuid
  coupon_code: string
  coupon_type: CouponType
  discount_type: DiscountType
  discount_value: string               // money; for percentage, "20.00" means 20%
  min_order_amount: string             // money, "0.00" when unset
  max_discount_amount: string | null   // money; null = uncapped
  coupon_expiration_date: string       // RFC 3339
  coupon_usage_limit: number | null    // null = unlimited
  coupon_usage_count: number
  coupon_status: CouponStatus
  coupon_created_at: string            // RFC 3339
}

type Reservation = {
  reservation_id: string               // uuid
  coupon_id: string                    // uuid
  user_id: string
  order_amount: string                 // money, as quoted
  discount_amount: string              // money, what the coupon is worth on this order
  final_amount: string                 // money, order_amount - discount_amount
  usage_amount: string | null          // money; null until confirmed
  usage_status: UsageStatus
  usage_date: string | null            // RFC 3339; null until confirmed
  expires_at: string                   // RFC 3339; when a pending reservation lapses
  usage_created_at: string             // RFC 3339
  usage_updated_at: string             // RFC 3339
}
```

Optional fields are marked `?`. A field absent from these blocks must not appear
in a payload; a consumer may reject unknown fields.

---

## Endpoints

### `GET /api/v1/coupons` — list coupons

Auth: `X-API-Key` required.

Returns coupons with `coupon_status = 'active'` **and**
`coupon_expiration_date > now()`, ordered by `coupon_created_at DESC`, then
`coupon_id ASC` as a tiebreak. This is the endpoint the client uses to turn the
code the customer typed into a `coupon_id`.

Query parameters:

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | no | Exact match on `coupon_code`, case-insensitive. Returns 0 or 1 item. |

No pagination. The coupon catalogue is assumed small; if it grows, that is an
amendment, not a silent addition.

Responses:

| Status | Body | When |
|---|---|---|
| 200 | `{ "items": Coupon[] }` | Always, including the empty case |
| 400 | error `invalid_field` | Unknown query parameter |
| 401 | error `unauthenticated` | Bad/missing key |

Example — 200:

```json
{
  "items": [
    {
      "coupon_id": "1f0b2c8e-6f4a-4d1e-9b3a-8c2d5e7f1a90",
      "coupon_code": "SAVE20",
      "coupon_type": "discount",
      "discount_type": "percentage",
      "discount_value": "20.00",
      "min_order_amount": "100.00",
      "max_discount_amount": "50.00",
      "coupon_expiration_date": "2026-12-31T23:59:59Z",
      "coupon_usage_limit": 1000,
      "coupon_usage_count": 12,
      "coupon_status": "active",
      "coupon_created_at": "2026-01-05T08:00:00Z"
    }
  ]
}
```

Idempotency: read-only, always safe.
Side effects: none. **Lazy expiry is not applied here** — `coupon_usage_count`
in this response may count reservations that have lapsed but not yet been
swept. It is advisory; only `reserve` is authoritative about capacity.

---

### `POST /api/v1/coupons/reserve` — quote a discount and hold capacity

Auth: `X-API-Key` required.

Request:

```json
{ "coupon_id": "1f0b2c8e-6f4a-4d1e-9b3a-8c2d5e7f1a90", "user_id": "u-4471", "order_amount": "250.00" }
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `coupon_id` | string (uuid) | yes | Must reference an existing coupon |
| `user_id` | string | yes | Non-empty, ≤ 128 chars |
| `order_amount` | string (money) | yes | `> 0` |

**Evaluation order.** The whole endpoint runs in one transaction that takes
`SELECT … FOR UPDATE` on the coupon row before any check below. The first check
to fail wins; later checks are not evaluated.

1. Body validation → `400 invalid_field`
2. Coupon exists → `404 coupon_not_found`
3. *(lock acquired; lapsed reservations for this coupon are expired and the
   counter corrected before anything below is read)*
4. `coupon_status == 'active'` → `409 coupon_inactive`
5. `coupon_expiration_date > now()` → `409 coupon_expired`
6. `coupon_type == 'discount'` → `422 unsupported_coupon_type`
7. No `pending`/`used` usage row for `(coupon_id, user_id)` → `409 already_used_by_user`
8. `coupon_usage_limit` is null **or** `coupon_usage_count < coupon_usage_limit`
   → `409 usage_limit_reached`
9. `order_amount >= min_order_amount` → `422 order_below_minimum`
10. Compute `discount_amount` (see `plan/contracts/module-contract.md`), insert
    the `pending` usage row, `coupon_usage_count += 1`, commit.

`expires_at = now() + RESERVATION_TTL_MINUTES` (see the config contract).

Responses:

| Status | Body | When |
|---|---|---|
| 201 | `Reservation` (`usage_status: "pending"`) | Held |
| 400 | error `invalid_field` | Validation |
| 401 | error `unauthenticated` | Bad/missing key |
| 404 | error `coupon_not_found` | Unknown coupon |
| 409 | error `coupon_inactive` / `coupon_expired` / `already_used_by_user` / `usage_limit_reached` | See order above |
| 422 | error `unsupported_coupon_type` / `order_below_minimum` | See order above |

Example — 201:

```json
{
  "reservation_id": "b7d1e0a4-3c52-4f88-a0e1-9d6c4b2f7e13",
  "coupon_id": "1f0b2c8e-6f4a-4d1e-9b3a-8c2d5e7f1a90",
  "user_id": "u-4471",
  "order_amount": "250.00",
  "discount_amount": "50.00",
  "final_amount": "200.00",
  "usage_amount": null,
  "usage_status": "pending",
  "usage_date": null,
  "expires_at": "2026-08-12T09:45:00Z",
  "usage_created_at": "2026-08-12T09:30:00Z",
  "usage_updated_at": "2026-08-12T09:30:00Z"
}
```

Example — 409:

```json
{ "error": { "code": "already_used_by_user", "message": "This user has already used this coupon." } }
```

Idempotency: **none.** Two identical reserves from the same user produce one
`201` and one `409 already_used_by_user`.
Side effects: one `coupon_usage` row inserted (`pending`); `coupon_usage_count`
incremented; any lapsed reservations on this coupon transitioned to `expired`
with the counter decremented accordingly.

---

### `POST /api/v1/coupons/confirm` — turn a hold into a redemption

Auth: `X-API-Key` required.

Request:

```json
{ "reservation_id": "b7d1e0a4-3c52-4f88-a0e1-9d6c4b2f7e13", "usage_amount": "50.00" }
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `reservation_id` | string (uuid) | yes | From the reserve response |
| `usage_amount` | string (money) | yes | Must equal the reservation's `discount_amount` exactly |

**Evaluation order**, inside one transaction holding a row lock on the coupon:

1. Body validation → `400 invalid_field`
2. Reservation exists → `404 reservation_not_found`
3. `expires_at > now()` → otherwise the row is transitioned to `expired`, the
   counter decremented, and `409 reservation_expired` returned
4. `usage_status == 'pending'` → `409 reservation_not_pending`
5. `usage_amount == discount_amount` → `409 amount_mismatch` (reservation is
   left `pending`; the caller may retry with the right amount)
6. Set `usage_status = 'used'`, `usage_amount`, `usage_date = now()`. The
   counter is **not** changed — the capacity was taken at reserve.

Responses:

| Status | Body | When |
|---|---|---|
| 200 | `Reservation` (`usage_status: "used"`) | Redeemed |
| 400 | error `invalid_field` | Validation |
| 401 | error `unauthenticated` | Bad/missing key |
| 404 | error `reservation_not_found` | Unknown reservation |
| 409 | error `reservation_expired` / `reservation_not_pending` / `amount_mismatch` | See order above |

Example — 200:

```json
{
  "reservation_id": "b7d1e0a4-3c52-4f88-a0e1-9d6c4b2f7e13",
  "coupon_id": "1f0b2c8e-6f4a-4d1e-9b3a-8c2d5e7f1a90",
  "user_id": "u-4471",
  "order_amount": "250.00",
  "discount_amount": "50.00",
  "final_amount": "200.00",
  "usage_amount": "50.00",
  "usage_status": "used",
  "usage_date": "2026-08-12T09:32:10Z",
  "expires_at": "2026-08-12T09:45:00Z",
  "usage_created_at": "2026-08-12T09:30:00Z",
  "usage_updated_at": "2026-08-12T09:32:10Z"
}
```

Example — 409:

```json
{ "error": { "code": "amount_mismatch", "message": "usage_amount does not match the reserved discount." } }
```

Idempotency: **not idempotent.** A second confirm of the same reservation
returns `409 reservation_not_pending`. Callers treat that code as "already
confirmed" if and only if they know they sent the first one.
Side effects: the usage row moves to `used`. No counter change.

---

### `POST /api/v1/coupons/cancel` — release a hold

Auth: `X-API-Key` required.

Request:

```json
{ "reservation_id": "b7d1e0a4-3c52-4f88-a0e1-9d6c4b2f7e13" }
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `reservation_id` | string (uuid) | yes | |

**Evaluation order**, inside one transaction holding a row lock on the coupon:

1. Body validation → `400 invalid_field`
2. Reservation exists → `404 reservation_not_found`
3. `usage_status == 'pending'` → `409 reservation_not_pending`.
   Note: a *lapsed* pending reservation is cancellable — cancelling something
   that was about to expire is not an error. It becomes `cancelled`, not
   `expired`.
4. Set `usage_status = 'cancelled'`, `coupon_usage_count -= 1` (floored at 0).

Responses:

| Status | Body | When |
|---|---|---|
| 200 | `Reservation` (`usage_status: "cancelled"`) | Released |
| 400 | error `invalid_field` | Validation |
| 401 | error `unauthenticated` | Bad/missing key |
| 404 | error `reservation_not_found` | Unknown reservation |
| 409 | error `reservation_not_pending` | Already `used`, `cancelled`, or `expired` |

Idempotency: **not idempotent.** A second cancel returns
`409 reservation_not_pending`.
Side effects: `coupon_usage_count` decremented; the user's per-user allowance is
returned to them (the partial unique index only covers `pending`/`used`).

---

### `GET /api/v1/reservations/{reservation_id}` — read a reservation

Auth: `X-API-Key` required.

Path parameter `reservation_id` must be a UUID; otherwise `400 invalid_field`.

Applies lazy expiry first: a `pending` reservation past `expires_at` is
transitioned to `expired` (counter decremented) and returned as `expired`. This
endpoint is therefore **not** side-effect-free.

Responses:

| Status | Body | When |
|---|---|---|
| 200 | `Reservation` | Found |
| 400 | error `invalid_field` | Malformed uuid |
| 401 | error `unauthenticated` | Bad/missing key |
| 404 | error `reservation_not_found` | Unknown |

Idempotency: safe to repeat; the first call may expire the row, subsequent calls
return the same `expired` state.

---

## Non-endpoint agreements

- **Pagination:** none on any endpoint.
- **Sort order:** `GET /coupons` — `coupon_created_at DESC, coupon_id ASC`.
- **Rate limits:** none.
- **CORS:** none. This is a server-to-server API; no browser calls it.
- **HTTP methods:** an unsupported method on a known path returns `405` with an
  empty body (Flask default) — not the error envelope. Consumers must not rely
  on the envelope for `405`.
- **Unknown path:** `404` with the error envelope, `code: "not_found"`.
- **Content-Type:** a `POST` without `application/json` returns
  `400 invalid_field` with `field: "content-type"`.

## Amendment

This contract is frozen. A task that finds it wrong or insufficient **stops and
reports** — it does not implement a deviation and it does not edit this file.

To amend: raise it, the owner task (T01) updates this document and bumps the
version, and every consumer task is re-briefed. A silent one-sided deviation is
the failure this contract exists to prevent.
