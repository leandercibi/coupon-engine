# API usage guide

A caller's guide to the coupon engine. The authoritative reference is
`plan/contracts/api-contract.md`; this document is a walkthrough of it, with
real captured responses. Where the two could disagree, the contract wins.

New to the two-phase reserve/confirm model? Read
[the README's first section](../README.md) before this page — every error code
below only makes sense once you have the state machine.

---

## Before you send anything

**Base URL.** All paths are under `/api/v1`. The examples below run against a
local server on port 5056:

```bash
uv run flask --app 'app:create_app' run --port 5056
```

**Auth.** Every endpoint requires the shared key. There are no public endpoints.

```
X-API-Key: local-dev-key-change-me
```

Missing or wrong → `401 unauthenticated`. The key is checked **before** the body
is validated, so a request that is bad in both ways gets `401`.

**Content type.** Every `POST` must send `Content-Type: application/json`.
Without it you get `400 invalid_field` with `"field": "content-type"` — the
request is not parsed at all.

**Money is a string. Always.**

- On the wire, an amount is a **JSON string**: `"250.00"`, never the number
  `250.00`. Sending a JSON number is `400 invalid_field`.
- Input accepts 0–2 decimal places. Three or more is `400 invalid_field`.
- Output is always exactly 2 decimal places.
- Non-negative. `order_amount` must additionally be `> 0`.
- **At most 10 digits before the decimal point** — `"9999999999.99"` is the
  largest accepted amount. Larger is `400 invalid_field` naming the field.
- No currency symbols, no thousands separators. There is no `currency` field.

**Confirm's `usage_amount` is a checksum, not an instruction.** It must equal
the `discount_amount` the reserve returned, **exactly**. It cannot be used to
redeem a different or partial amount — a mismatch is `409 amount_mismatch` and
the reservation stays `pending` so you can retry with the right value.

**Unknown fields are rejected.** Any request field, or `GET /coupons` query
parameter, that is not documented is `400 invalid_field` naming it.

**Timestamps** are RFC 3339 UTC ending in `Z`. **Ids** are lowercase hyphenated
UUIDs, as strings.

**Error envelope.** Every non-2xx JSON response is:

```json
{ "error": { "code": "already_used_by_user", "message": "Human readable.", "field": "order_amount" } }
```

Branch on `code`. Never parse `message` — it is for humans and may change.
`field` appears **only** on `invalid_field`.

---

## The five endpoints

| Method | Path | Purpose | Success |
|---|---|---|---|
| `GET` | `/api/v1/coupons` | List active, unexpired coupons; resolve a code to an id. Optional `?code=` filter | `200 {"items": [...]}` |
| `POST` | `/api/v1/coupons/reserve` | Quote a discount and hold capacity | `201` reservation, `pending` |
| `POST` | `/api/v1/coupons/confirm` | Turn a hold into a redemption | `200` reservation, `used` |
| `POST` | `/api/v1/coupons/cancel` | Release a hold | `200` reservation, `cancelled` |
| `GET` | `/api/v1/reservations/{id}` | Read a reservation's current state | `200` reservation |

Everything below was captured against a locally running server on port 5056
seeded by `uv run python seed.py`. The output is pasted as it came back (piped
through `python3 -m json.tool` for readability, which is part of the command
shown); ids and timestamps are from that run.

---

## Walkthrough 1 — reserve → confirm

### 1. Resolve the code the customer typed into a `coupon_id`

`?code=` is an exact, **case-insensitive** match and returns 0 or 1 item.

```bash
curl -s -o /tmp/w -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' \
  'http://localhost:5056/api/v1/coupons?code=save20'; python3 -m json.tool /tmp/w
```

```
HTTP 200
{
    "items": [
        {
            "coupon_code": "SAVE20",
            "coupon_created_at": "2026-08-12T11:12:09.029465Z",
            "coupon_expiration_date": "2027-08-12T11:12:09.016159Z",
            "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
            "coupon_status": "active",
            "coupon_type": "discount",
            "coupon_usage_count": 7,
            "coupon_usage_limit": 100,
            "discount_type": "percentage",
            "discount_value": "20.00",
            "max_discount_amount": "50.00",
            "min_order_amount": "100.00"
        }
    ]
}
```

Omit `?code=` to list every coupon that is `active` **and** unexpired, ordered
`coupon_created_at DESC, coupon_id ASC`. There is no pagination.

> **`coupon_usage_count` here is advisory, not authoritative.** This endpoint
> performs no expiry sweep, so the count may still include holds that have
> already lapsed. Do not use it to decide whether a coupon has capacity — only
> `reserve` can answer that, and it answers it under a row lock.

### 2. Reserve

`discount_value` is `"20.00"` meaning 20%, `max_discount_amount` caps the
benefit at `"50.00"`, and `min_order_amount` is `"100.00"`. On a `"250.00"`
order, 20% is `62.50`, capped to `50.00`:

```bash
curl -s -o /tmp/w -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"u-doc-confirm-9001","order_amount":"250.00"}' \
  http://localhost:5056/api/v1/coupons/reserve; python3 -m json.tool /tmp/w
```

```
HTTP 201
{
    "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
    "discount_amount": "50.00",
    "expires_at": "2026-08-12T16:51:52.480128Z",
    "final_amount": "200.00",
    "order_amount": "250.00",
    "reservation_id": "ecf50e6f-8711-4b6b-9bec-8d9b0bb75299",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:36:52.480128Z",
    "usage_date": null,
    "usage_status": "pending",
    "usage_updated_at": "2026-08-12T16:36:52.480128Z",
    "user_id": "u-doc-confirm-9001"
}
```

Keep `reservation_id`, show `discount_amount` / `final_amount` to the customer,
and note `expires_at` — you have until then. The coupon is **not** redeemed yet.

### 3. Confirm, with the exact discount as `usage_amount`

```bash
curl -s -o /tmp/w2 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"ecf50e6f-8711-4b6b-9bec-8d9b0bb75299","usage_amount":"50.00"}' \
  http://localhost:5056/api/v1/coupons/confirm; python3 -m json.tool /tmp/w2
```

```
HTTP 200
{
    "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
    "discount_amount": "50.00",
    "expires_at": "2026-08-12T16:51:52.480128Z",
    "final_amount": "200.00",
    "order_amount": "250.00",
    "reservation_id": "ecf50e6f-8711-4b6b-9bec-8d9b0bb75299",
    "usage_amount": "50.00",
    "usage_created_at": "2026-08-12T16:36:52.480128Z",
    "usage_date": "2026-08-12T16:36:52.573381Z",
    "usage_status": "used",
    "usage_updated_at": "2026-08-12T16:36:52.573381Z",
    "user_id": "u-doc-confirm-9001"
}
```

`usage_status` is `used` and `usage_date` is set. `coupon_usage_count` did not
move — the capacity was taken back at step 2.

### 4. The same user cannot use it again

One use per user is hard, and it covers holds as well as redemptions:

```bash
curl -s -o /tmp/w3 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"u-doc-confirm-9001","order_amount":"250.00"}' \
  http://localhost:5056/api/v1/coupons/reserve; cat /tmp/w3
```

```
HTTP 409
{"error":{"code":"already_used_by_user","message":"This user has already used this coupon."}}
```

Reserve is **not idempotent**: two identical reserves produce one `201` and one
`409 already_used_by_user`. Never retry a reserve blindly — read the state back
with `GET /api/v1/reservations/{id}` instead.

---

## Walkthrough 2 — reserve → cancel

The customer abandoned the cart. Release the hold so the slot and the user's
allowance both come back.

### 1. Reserve

`SAVE10UNCAPPED` is 10% with no cap and no minimum; on `"180.00"` that is
`"18.00"`.

```bash
curl -s -o /tmp/x -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"f1cc22e7-bac9-4bd3-92fc-ee58e10b9267","user_id":"u-doc-cancel-9002","order_amount":"180.00"}' \
  http://localhost:5056/api/v1/coupons/reserve; python3 -m json.tool /tmp/x
```

```
HTTP 201
{
    "coupon_id": "f1cc22e7-bac9-4bd3-92fc-ee58e10b9267",
    "discount_amount": "18.00",
    "expires_at": "2026-08-12T16:52:12.158038Z",
    "final_amount": "162.00",
    "order_amount": "180.00",
    "reservation_id": "5945f232-1209-497b-8ba4-fc36496df184",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:37:12.158038Z",
    "usage_date": null,
    "usage_status": "pending",
    "usage_updated_at": "2026-08-12T16:37:12.158038Z",
    "user_id": "u-doc-cancel-9002"
}
```

### 2. Cancel

```bash
curl -s -o /tmp/x2 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"5945f232-1209-497b-8ba4-fc36496df184"}' \
  http://localhost:5056/api/v1/coupons/cancel; python3 -m json.tool /tmp/x2
```

```
HTTP 200
{
    "coupon_id": "f1cc22e7-bac9-4bd3-92fc-ee58e10b9267",
    "discount_amount": "18.00",
    "expires_at": "2026-08-12T16:52:12.158038Z",
    "final_amount": "162.00",
    "order_amount": "180.00",
    "reservation_id": "5945f232-1209-497b-8ba4-fc36496df184",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:37:12.158038Z",
    "usage_date": null,
    "usage_status": "cancelled",
    "usage_updated_at": "2026-08-12T16:37:21.674139Z",
    "user_id": "u-doc-cancel-9002"
}
```

`coupon_usage_count` was decremented, and because the per-user index only covers
`pending`/`used`, this user may now reserve the coupon again.

### 3. Cancelling twice is an error, not a no-op

```bash
curl -s -o /tmp/x3 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"5945f232-1209-497b-8ba4-fc36496df184"}' \
  http://localhost:5056/api/v1/coupons/cancel; cat /tmp/x3
```

```
HTTP 409
{"error":{"code":"reservation_not_pending","message":"This reservation is no longer pending."}}
```

Cancel and confirm are **not idempotent**. A second call on a terminal
reservation is always `409 reservation_not_pending`.

### 4. Read the reservation back

The fifth endpoint. Use it whenever you are unsure of a reservation's state —
after a timeout, a retry, or a crash.

```bash
curl -s -o /tmp/x4 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' \
  http://localhost:5056/api/v1/reservations/5945f232-1209-497b-8ba4-fc36496df184; python3 -m json.tool /tmp/x4
```

```
HTTP 200
{
    "coupon_id": "f1cc22e7-bac9-4bd3-92fc-ee58e10b9267",
    "discount_amount": "18.00",
    "expires_at": "2026-08-12T16:52:12.158038Z",
    "final_amount": "162.00",
    "order_amount": "180.00",
    "reservation_id": "5945f232-1209-497b-8ba4-fc36496df184",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:37:12.158038Z",
    "usage_date": null,
    "usage_status": "cancelled",
    "usage_updated_at": "2026-08-12T16:37:21.674139Z",
    "user_id": "u-doc-cancel-9002"
}
```

This read is safe to repeat, but it is **not side-effect-free**: it applies lazy
expiry first, so reading a lapsed `pending` reservation transitions it to
`expired` (returning the capacity) and reports `expired`.

---

## Walkthrough 3 — a rejected reserve

`BIGSPENDER` requires an order of at least `"1000.00"`.

### 1. Resolve the code

```bash
curl -s -o /tmp/y -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' \
  'http://localhost:5056/api/v1/coupons?code=BIGSPENDER'; python3 -m json.tool /tmp/y
```

```
HTTP 200
{
    "items": [
        {
            "coupon_code": "BIGSPENDER",
            "coupon_created_at": "2026-08-12T11:12:09.029465Z",
            "coupon_expiration_date": "2027-08-12T11:12:09.016159Z",
            "coupon_id": "7209f7f5-3bb8-4350-b2cb-c973e7b7fad0",
            "coupon_status": "active",
            "coupon_type": "discount",
            "coupon_usage_count": 0,
            "coupon_usage_limit": 100,
            "discount_type": "percentage",
            "discount_value": "15.00",
            "max_discount_amount": "200.00",
            "min_order_amount": "1000.00"
        }
    ]
}
```

### 2. Reserve below the minimum → `422 order_below_minimum`

```bash
curl -s -o /tmp/y2 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"7209f7f5-3bb8-4350-b2cb-c973e7b7fad0","user_id":"u-doc-reject-9003","order_amount":"250.00"}' \
  http://localhost:5056/api/v1/coupons/reserve; python3 -m json.tool /tmp/y2
```

```
HTTP 422
{
    "error": {
        "code": "order_below_minimum",
        "message": "This coupon requires an order of at least 1000.00."
    }
}
```

Nothing was held: a rejected reserve creates no row and does not move the
counter. The customer can add more to the cart and you can simply try again.

### 3. Retry above the minimum

15% of `1200.00` is `180.00`, under the `200.00` cap:

```bash
curl -s -o /tmp/y3 -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"7209f7f5-3bb8-4350-b2cb-c973e7b7fad0","user_id":"u-doc-reject-9003","order_amount":"1200.00"}' \
  http://localhost:5056/api/v1/coupons/reserve; python3 -m json.tool /tmp/y3
```

```
HTTP 201
{
    "coupon_id": "7209f7f5-3bb8-4350-b2cb-c973e7b7fad0",
    "discount_amount": "180.00",
    "expires_at": "2026-08-12T16:52:32.010842Z",
    "final_amount": "1020.00",
    "order_amount": "1200.00",
    "reservation_id": "4ec8a628-527f-451a-816e-7b089970f5ff",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:37:32.010842Z",
    "usage_date": null,
    "usage_status": "pending",
    "usage_updated_at": "2026-08-12T16:37:32.010842Z",
    "user_id": "u-doc-reject-9003"
}
```

### 4. Confirming the wrong amount → `409 amount_mismatch`

The reservation is worth `"180.00"`. Sending anything else fails, and the
reservation is left `pending`:

```bash
curl -s -o /tmp/z -w 'HTTP %{http_code}\n' \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"4ec8a628-527f-451a-816e-7b089970f5ff","usage_amount":"150.00"}' \
  http://localhost:5056/api/v1/coupons/confirm; cat /tmp/z
```

```
HTTP 409
{"error":{"code":"amount_mismatch","message":"usage_amount does not match the reserved discount."}}
```

Retry with `"180.00"` and it succeeds.

---

## How the discount is computed

`reserve` quotes the discount; you never compute it yourself.

- `discount_type: "percentage"` — `discount_value` is a percentage, so `"20.00"`
  means 20%. Rounded `ROUND_HALF_UP` to 2dp **before** any cap is applied.
- `discount_type: "fixed"` — `discount_value` is the amount itself.
- Two caps apply and the tighter one wins: `max_discount_amount` (`null` =
  uncapped) and the order total itself. `final_amount` is never negative.
- `final_amount = order_amount - discount_amount`.

## Expiry — and what to do about `reservation_expired`

A reservation carries `expires_at = now + RESERVATION_TTL_MINUTES` (default 15).
Past that moment the hold is dead: the capacity and the user's allowance return,
and confirming it fails.

Expiry is **lazy** — no background job. A lapsed row is flipped to `expired`
inside the transaction of the next operation that touches its coupon (a reserve,
confirm, cancel, or a read of a reservation). Two consequences:

- A coupon can look full on `GET /coupons` and still be reservable, because the
  first competing reserve sweeps the lapsed holds before it checks the limit.
- Between lapsing and being swept, the row may still read `pending` for a
  moment. Treat `expires_at` in the past as expired regardless of
  `usage_status`.

Captured against a server started with `RESERVATION_TTL_MINUTES=1` (port 5057),
confirming a hold about seventy seconds after reserving it:

```
$ curl -s -o /tmp/t2 -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    -H 'Content-Type: application/json' \
    -d '{"reservation_id":"15b152eb-98d0-4b26-b597-261ff68cb0c1","usage_amount":"5.00"}' \
    http://localhost:5057/api/v1/coupons/confirm; cat /tmp/t2
HTTP 409
{"error":{"code":"reservation_expired","message":"This reservation has expired."}}

$ curl -s -o /tmp/t3 -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    http://localhost:5057/api/v1/reservations/15b152eb-98d0-4b26-b597-261ff68cb0c1; python3 -m json.tool /tmp/t3
HTTP 200
{
    "coupon_id": "70846028-1557-4921-a56e-d8ef047065cc",
    "discount_amount": "5.00",
    "expires_at": "2026-08-12T16:39:27.943252Z",
    "final_amount": "55.00",
    "order_amount": "60.00",
    "reservation_id": "15b152eb-98d0-4b26-b597-261ff68cb0c1",
    "usage_amount": null,
    "usage_created_at": "2026-08-12T16:38:27.943252Z",
    "usage_date": null,
    "usage_status": "expired",
    "usage_updated_at": "2026-08-12T16:39:48.697358Z",
    "user_id": "u-doc-expire-9006"
}
```

(`RESERVATION_TTL_MINUTES` must be a positive integer; `0` is rejected at boot.)

**If confirm returns `409 reservation_expired`:** the hold is gone and there is
no way to revive it. Do not retry the confirm — it will keep failing.
**Reserve again** with the same `coupon_id`, `user_id` and `order_amount`. The
expiry released the user's allowance, so the new reserve will normally succeed
and hand you a fresh `reservation_id` and quote. Re-quote the discount to the
customer from that response rather than reusing the old numbers; the coupon may
have run out of capacity or expired in the meantime, in which case you will get
`409 usage_limit_reached` or `409 coupon_expired` and the order proceeds without
a discount.

The practical fix is to reserve **late** — as close to payment as you can — so
the TTL is never the binding constraint.

Cancelling a lapsed-but-not-yet-swept reservation is **not** an error: it
becomes `cancelled`, not `expired`. Cancel wins that race.

---

## Error reference

Every non-2xx response uses the error envelope, with the one exception noted
under "405" below. Branch on `code`.

| Status | `code` | When | What the caller should do |
|---|---|---|---|
| 400 | `invalid_field` | A field is missing, malformed, unknown, or out of range — including money sent as a JSON number, more than 2 decimal places, more than 10 integer digits, a non-UUID id, a missing `Content-Type`, or an unknown query parameter. `field` names the offender | Fix the request. This is a bug in your client — never retry unchanged |
| 401 | `unauthenticated` | `X-API-Key` missing or wrong | Fix the credential. Do not retry with the same key |
| 404 | `not_found` | The path does not exist. *(Behaviour specified in the contract's prose; see the note below the table)* | Fix the URL. A client bug |
| 404 | `coupon_not_found` | `coupon_id` does not exist | Re-resolve the code via `GET /api/v1/coupons`; the coupon may have been removed. Proceed without a discount |
| 404 | `reservation_not_found` | `reservation_id` does not exist | Do not retry. You are holding an id from another environment, or you never got a `201` — treat the reservation as nonexistent |
| 409 | `coupon_inactive` | `coupon_status` is not `active` | Not retryable. Tell the customer the coupon is not available and proceed without a discount |
| 409 | `coupon_expired` | `coupon_expiration_date <= now()` | Not retryable. Proceed without a discount |
| 409 | `usage_limit_reached` | Active usages have reached `coupon_usage_limit` | The coupon is out of capacity. A later retry *may* succeed if holds lapse, but do not block checkout on it — proceed without a discount |
| 409 | `already_used_by_user` | This `user_id` already holds a `pending` or `used` usage for this coupon | Not retryable for this user. If you believe you own that earlier hold, find it and confirm or cancel it rather than reserving again |
| 409 | `reservation_not_pending` | The reservation is already `used`, `cancelled` or `expired` | Stop. Read it with `GET /api/v1/reservations/{id}` and act on the state you find. If you know you sent the first confirm, treat this as "already confirmed" — never double-apply |
| 409 | `reservation_expired` | The hold lapsed past `expires_at` and was expired on read | Do not retry the confirm. Reserve again and re-quote — see the expiry section above |
| 409 | `amount_mismatch` | Confirm's `usage_amount` != the reserved `discount_amount` | Retry the confirm with the exact `discount_amount` from the reserve response. The reservation is still `pending`, so nothing is lost |
| 422 | `order_below_minimum` | `order_amount < min_order_amount` | Nothing was held. Tell the customer how much more they need, and reserve again once the cart grows |
| 422 | `unsupported_coupon_type` | `coupon_type` is `free_shipping` or `cashback` | Never retryable — these types are not implemented. Do not offer such coupons at checkout |
| 500 | `internal_error` | Unhandled server fault. The body carries no detail | The transaction was rolled back, so nothing was held. Retry once; if it persists, escalate. Do not assume a reservation was created |

**A note on `404 not_found`.** The API contract specifies this behaviour in its
prose ("Unknown path: `404` with the error envelope, `code: not_found`") but
omits the row from its own error-code table. It is implemented and stable; the
gap is a documentation defect in the contract, recorded in `plan/reports/T11.md`
rather than papered over here.

Captured examples of the four codes that are easiest to hit by accident:

```
$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' http://localhost:5056/api/v1/coupons; cat /tmp/z
HTTP 401
{"error":{"code":"unauthenticated","message":"A valid X-API-Key header is required."}}

$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    http://localhost:5056/api/v1/couponz; cat /tmp/z
HTTP 404
{"error":{"code":"not_found","message":"No such resource."}}

$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    -H 'Content-Type: application/json' \
    -d '{"coupon_id":"70846028-1557-4921-a56e-d8ef047065cc","user_id":"u-doc-e-1","order_amount":"12.345"}' \
    http://localhost:5056/api/v1/coupons/reserve; cat /tmp/z
HTTP 400
{"error":{"code":"invalid_field","field":"order_amount","message":"order_amount must be a non-negative amount with at most 2 decimal places."}}

$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    -H 'Content-Type: application/json' \
    -d '{"coupon_id":"70846028-1557-4921-a56e-d8ef047065cc","user_id":"u-doc-e-2","order_amount":250.00}' \
    http://localhost:5056/api/v1/coupons/reserve; cat /tmp/z
HTTP 400
{"error":{"code":"invalid_field","field":"order_amount","message":"order_amount must be a decimal string such as \"12.34\", not a number."}}
```

And the two `422`s, both of which are permanent for that coupon:

```
$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    -H 'Content-Type: application/json' \
    -d '{"coupon_id":"4d1947f0-619e-419d-a062-21b6cee3d249","user_id":"u-doc-type-9005","order_amount":"100.00"}' \
    http://localhost:5056/api/v1/coupons/reserve; cat /tmp/z
HTTP 422
{"error":{"code":"unsupported_coupon_type","message":"Coupons of type 'free_shipping' are not supported yet."}}

$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -H 'X-API-Key: local-dev-key-change-me' \
    -H 'Content-Type: application/json' \
    -d '{"coupon_id":"d263e261-c2ec-4e0c-bc7c-0424724b9b93","user_id":"u-doc-limit-9004","order_amount":"100.00"}' \
    http://localhost:5056/api/v1/coupons/reserve; cat /tmp/z
HTTP 409
{"error":{"code":"usage_limit_reached","message":"This coupon has reached its usage limit."}}
```

### `405` is the one response that is not the error envelope

An unsupported method on a known path is handled by Flask itself, so the body is
**an HTML error page** — not JSON, and not the error envelope. Do not try to
parse `error.code` out of a `405`:

```
$ curl -s -o /tmp/z -w 'HTTP %{http_code}\n' -X DELETE \
    -H 'X-API-Key: local-dev-key-change-me' http://localhost:5056/api/v1/coupons; cat /tmp/z
HTTP 405
<!doctype html>
<html lang=en>
<title>405 Method Not Allowed</title>
<h1>Method Not Allowed</h1>
<p>The method is not allowed for the requested URL.</p>
```

The API contract describes this body as "empty (Flask default)". The operative
rule — and the one the contract is really making — is that `405` is **not** the
envelope; the body itself is HTML. This wording gap is recorded in
`plan/reports/T11.md`.

---

## Retry and idempotency, in one table

Nothing in this API is idempotent. This is the whole picture:

| Call | Safe to repeat? | What a blind retry does |
|---|---|---|
| `GET /coupons` | Yes | Nothing |
| `GET /reservations/{id}` | Yes | May expire a lapsed hold on the first call; later calls return the same `expired` state |
| `reserve` | **No** | The second one gets `409 already_used_by_user` — it does not return the first reservation |
| `confirm` | **No** | The second one gets `409 reservation_not_pending` |
| `cancel` | **No** | The second one gets `409 reservation_not_pending` |

If a call times out and you do not know whether it landed, **read the state
back** rather than repeating the write. For `confirm` and `cancel` you already
have the `reservation_id`; for a `reserve` whose response you lost, the user's
one-per-user hold is the evidence — `409 already_used_by_user` on a retry means
your first reserve succeeded, and you will need the id from your own logs.
