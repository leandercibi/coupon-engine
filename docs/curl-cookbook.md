# curl cookbook

Every command below is **complete and paste-runnable** — real endpoint, real API
key, real seeded coupon ids, no shell variables to set up first. Every response
shown was captured from a live server, not written by hand.

For the narrative walkthrough with commentary, see
[`api-usage.md`](api-usage.md). This file is the quick reference.

---

## Start the server

```bash
uv run flask --app 'app:create_app' run --port 5055
```

Prerequisites (see [`dev-setup.md`](dev-setup.md)): PostgreSQL 16 running on
`localhost:5432` with a `demo_db` database reachable as role `leander`, then
`cp .env.example .env` and `uv run python seed.py`.

Base URL: `http://localhost:5055/api/v1` · API key: `local-dev-key-change-me`
(from `.env.example`; every endpoint requires the `X-API-Key` header).

Append `| python3 -m json.tool` (or `| jq`) to any command to pretty-print.
Add `-w '\n[HTTP %{http_code}]\n'` to see the status code.

## Seeded coupons

| Code | `coupon_id` | Type | Value | Cap | Min order | Notes |
|---|---|---|---|---|---|---|
| `SAVE20` | `2a90000e-046a-4b9c-b6c3-c9a15bf1186c` | percentage | 20% | 50.00 | 100.00 | the main happy-path coupon |
| `SAVE10UNCAPPED` | `f1cc22e7-bac9-4bd3-92fc-ee58e10b9267` | percentage | 10% | — | 0.00 | no cap |
| `FLAT25` | `b642bc69-8e48-49c5-8d4f-2297cdd5d29e` | fixed | 25.00 | — | 50.00 | fixed amount off |
| `ALWAYS5` | `70846028-1557-4921-a56e-d8ef047065cc` | fixed | 5.00 | — | 0.00 | **unlimited** uses |
| `BIGSPENDER` | `7209f7f5-3bb8-4350-b2cb-c973e7b7fad0` | percentage | 15% | 200.00 | **1000.00** | → `422` under 1000 |
| `SOLDOUT` | `d263e261-c2ec-4e0c-bc7c-0424724b9b93` | percentage | 50% | 100.00 | 0.00 | → `409 usage_limit_reached` |
| `PAUSED` | `044bd221-6ad3-412d-a6d5-a09265ac1bc3` | percentage | 25% | — | 0.00 | → `409 coupon_inactive` |
| `EXPIRED2020` | `750f15af-84d4-4f5a-a1a4-e05ede77c063` | percentage | 30% | — | 0.00 | → `409 coupon_expired` |
| `FREESHIP` | `4d1947f0-619e-419d-a062-21b6cee3d249` | free_shipping | — | — | 0.00 | → `422 unsupported_coupon_type` |
| `CASHBACK5` | `c263a22f-5ab3-4fd0-96e0-6e78142c5fb3` | cashback | — | — | 0.00 | → `422 unsupported_coupon_type` |

> **Use a fresh `user_id` each time.** A coupon is one-per-user; reusing one
> gives `409 already_used_by_user`. Substitute your own value below.

## What `user_id` is

`user_id` is **an identifier, not a name.** It is the caller's own stable id for
the end user — whatever your system uses as a primary key.

The API accepts it as an **opaque string**: `TEXT` in the database, non-empty,
maximum 128 characters, no format enforced. All of these are accepted verbatim:

| Value | Accepted | |
|---|---|---|
| `"usr_7c9a1f4e2b"` | `201` | an application id — **the form used throughout this guide** |
| `"3f8e21b4-6d5a-4c17-9e02-1a7b3c9d5e64"` | `201` | a UUID |
| `"42"` | `201` | a numeric primary key, sent as a string |
| `"alice"` | `201` | a username — accepted, but **do not do this** |

Because nothing is validated beyond length, a username *works*, which is exactly
what makes it a trap: the field silently accepts whatever you send and stores it
verbatim as the identity that per-user limits are enforced against. Send the
same stable id your system uses everywhere else. If it changes — a username
someone can edit, an email they can change — the user's redemption history
detaches from them and they can claim the same coupon again.

It is **not** a `coupon_id` or a `reservation_id`; those two are strictly UUIDs
and are rejected with `400 invalid_field` if malformed. `user_id` has no such
guard.

Two consequences worth knowing, both by design:

- The server **trusts `user_id` as sent** — there is no user authentication.
  Whoever holds the API key can act as any user. Enforcing that a caller is who
  they claim is the calling service's responsibility.
- Per-user uniqueness is enforced on the **exact string**. `"usr_1"` and
  `"USR_1"` are two different users.

---

## 1. List coupons

Only `active`, unexpired coupons are returned — `PAUSED` and `EXPIRED2020` never
appear.

```bash
curl -s http://localhost:5055/api/v1/coupons \
  -H 'X-API-Key: local-dev-key-change-me'
```

Filter by code:

```bash
curl -s 'http://localhost:5055/api/v1/coupons?code=SAVE20' \
  -H 'X-API-Key: local-dev-key-change-me'
```

```json
{"items": [{
  "coupon_code": "SAVE20",
  "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
  "coupon_type": "discount", "discount_type": "percentage",
  "discount_value": "20.00", "max_discount_amount": "50.00",
  "min_order_amount": "100.00", "coupon_status": "active",
  "coupon_usage_limit": 100, "coupon_usage_count": 9,
  "coupon_expiration_date": "2027-08-12T11:12:09.016159Z",
  "coupon_created_at": "2026-08-12T11:12:09.029465Z"
}]}
```

`coupon_usage_count` is **advisory** — it can be stale, and it includes pending
holds. Never use it to decide whether capacity exists; call reserve and let the
server answer under its row lock.

## 2. Reserve → `201`

20% of 250.00 is 50.00, which is exactly the cap, so `discount_amount` is
`"50.00"` and `final_amount` is `"200.00"`. The hold lasts
`RESERVATION_TTL_MINUTES` (default 15).

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' \
  -H 'Content-Type: application/json' \
  -d '{
    "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
    "user_id": "usr_7c9a1f4e2b",
    "order_amount": "250.00"
  }'
```

```json
{
  "reservation_id": "ed8a347a-02df-416c-8923-f83fdc3ba943",
  "coupon_id": "2a90000e-046a-4b9c-b6c3-c9a15bf1186c",
  "user_id": "usr_7c9a1f4e2b",
  "order_amount": "250.00",
  "discount_amount": "50.00",
  "final_amount": "200.00",
  "usage_amount": null,
  "usage_status": "pending",
  "usage_date": null,
  "expires_at": "2026-08-12T17:26:40.334102Z",
  "usage_created_at": "2026-08-12T17:11:40.334102Z",
  "usage_updated_at": "2026-08-12T17:11:40.334102Z"
}
```

**Copy the `reservation_id`** — the next three commands need it.

## 3. Read a reservation → `200`

```bash
curl -s http://localhost:5055/api/v1/reservations/ed8a347a-02df-416c-8923-f83fdc3ba943 \
  -H 'X-API-Key: local-dev-key-change-me'
```

Reading also lazily expires a hold whose `expires_at` has passed, returning it
as `expired`.

## 4. Confirm → `200`

`usage_amount` must equal the quoted `discount_amount` **exactly**. This is the
step that turns a hold into a redemption.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/confirm \
  -H 'X-API-Key: local-dev-key-change-me' \
  -H 'Content-Type: application/json' \
  -d '{
    "reservation_id": "ed8a347a-02df-416c-8923-f83fdc3ba943",
    "usage_amount": "50.00"
  }'
```

```json
{
  "reservation_id": "ed8a347a-02df-416c-8923-f83fdc3ba943",
  "usage_status": "used",
  "usage_amount": "50.00",
  "usage_date": "2026-08-12T17:11:40.464862Z",
  "discount_amount": "50.00", "final_amount": "200.00",
  "order_amount": "250.00", "user_id": "usr_7c9a1f4e2b"
}
```

## 5. Cancel → `200`

Releases the hold, returns the user's allowance, and frees global capacity.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/cancel \
  -H 'X-API-Key: local-dev-key-change-me' \
  -H 'Content-Type: application/json' \
  -d '{"reservation_id": "a38acf48-8fce-4afc-b754-91c12493aa73"}'
```

```json
{"reservation_id": "a38acf48-8fce-4afc-b754-91c12493aa73",
 "usage_status": "cancelled", "usage_amount": null, "usage_date": null,
 "usage_updated_at": "2026-08-12T17:11:40.611104Z"}
```

---

## Every error, with the exact command that produces it

### `401 unauthenticated`

Auth is checked **before** body validation — a garbage body with a bad key still
returns `401`, never `400`.

```bash
# missing key
curl -s http://localhost:5055/api/v1/coupons

# wrong key
curl -s http://localhost:5055/api/v1/coupons -H 'X-API-Key: wrong-key'
```
```json
{"error":{"code":"unauthenticated","message":"A valid X-API-Key header is required."}}
```

### `404 coupon_not_found`

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"00000000-0000-0000-0000-000000000000","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"coupon_not_found","message":"No coupon exists with that id."}}
```

### `404 reservation_not_found`

```bash
curl -s http://localhost:5055/api/v1/reservations/00000000-0000-0000-0000-000000000000 \
  -H 'X-API-Key: local-dev-key-change-me'
```
```json
{"error":{"code":"reservation_not_found","message":"No reservation exists with that id."}}
```

### `404 not_found` — unknown path

```bash
curl -s http://localhost:5055/api/v1/nope -H 'X-API-Key: local-dev-key-change-me'
```
```json
{"error":{"code":"not_found","message":"No such resource."}}
```

### `409 coupon_inactive` — `PAUSED`

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"044bd221-6ad3-412d-a6d5-a09265ac1bc3","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"coupon_inactive","message":"This coupon is not active."}}
```

### `409 coupon_expired` — `EXPIRED2020`

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"750f15af-84d4-4f5a-a1a4-e05ede77c063","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"coupon_expired","message":"This coupon has expired."}}
```

### `409 usage_limit_reached` — `SOLDOUT`

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"d263e261-c2ec-4e0c-bc7c-0424724b9b93","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"usage_limit_reached","message":"This coupon has reached its usage limit."}}
```

### `409 already_used_by_user`

Reserve twice with the same `user_id` on the same coupon.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"already_used_by_user","message":"This user has already used this coupon."}}
```

### `409 reservation_not_pending`

Confirm or cancel a reservation that is already `used`, `cancelled`, or `expired`.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/confirm \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"ed8a347a-02df-416c-8923-f83fdc3ba943","usage_amount":"50.00"}'
```
```json
{"error":{"code":"reservation_not_pending","message":"This reservation is no longer pending."}}
```

### `409 amount_mismatch`

Confirming with anything other than the quoted `discount_amount`. The
reservation **stays pending**, so you can retry with the right amount.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/confirm \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"reservation_id":"ed8a347a-02df-416c-8923-f83fdc3ba943","usage_amount":"49.00"}'
```
```json
{"error":{"code":"amount_mismatch","message":"usage_amount does not match the reserved discount."}}
```

### `409 reservation_expired`

Confirming a hold whose TTL has lapsed. To see it without waiting 15 minutes,
run a server with a 1-minute TTL:

```bash
RESERVATION_TTL_MINUTES=1 uv run flask --app 'app:create_app' run --port 5056
```

### `422 order_below_minimum` — `SAVE20` requires 100.00

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":"50.00"}'
```
```json
{"error":{"code":"order_below_minimum","message":"This coupon requires an order of at least 100.00."}}
```

### `422 unsupported_coupon_type` — `FREESHIP` / `CASHBACK5`

`free_shipping` and `cashback` exist in the enum but are deliberately not
implemented.

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -H 'Content-Type: application/json' \
  -d '{"coupon_id":"4d1947f0-619e-419d-a062-21b6cee3d249","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
```
```json
{"error":{"code":"unsupported_coupon_type","message":"Coupons of type 'free_shipping' are not supported yet."}}
```

### `400 invalid_field` — every variant

Only these responses carry a `field` key. Each command differs from the valid
body in exactly one way.

```bash
# more than 2 decimal places
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":"12.345"}'
{"error":{"code":"invalid_field","field":"order_amount","message":"order_amount must be a non-negative amount with at most 2 decimal places."}}

# a JSON number instead of a string
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":250.00}'
{"error":{"code":"invalid_field","field":"order_amount","message":"order_amount must be a decimal string such as \"12.34\", not a number."}}

# more than 10 integer digits (max is 9999999999.99)
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":"99999999999.99"}'
{"error":{"code":"invalid_field","field":"order_amount","message":"order_amount must be an amount with at most 10 digits before the decimal point."}}

# malformed uuid
-d '{"coupon_id":"not-a-uuid","user_id":"usr_7c9a1f4e2b","order_amount":"250.00"}'
{"error":{"code":"invalid_field","field":"coupon_id","message":"coupon_id must be a uuid."}}

# empty user_id  (also: more than 128 characters)
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"","order_amount":"250.00"}'
{"error":{"code":"invalid_field","field":"user_id","message":"user_id must not be empty."}}

# missing field
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","order_amount":"250.00"}'
{"error":{"code":"invalid_field","field":"user_id","message":"user_id is required."}}

# unknown field
-d '{"coupon_id":"2a90000e-046a-4b9c-b6c3-c9a15bf1186c","user_id":"usr_7c9a1f4e2b","order_amount":"250.00","extra":1}'
{"error":{"code":"invalid_field","field":"extra","message":"Unknown field 'extra'."}}
```

Missing `Content-Type` — note there is no `-H 'Content-Type: application/json'`:

```bash
curl -s -X POST http://localhost:5055/api/v1/coupons/reserve \
  -H 'X-API-Key: local-dev-key-change-me' -d 'x=1'
```
```json
{"error":{"code":"invalid_field","field":"content-type","message":"Content-Type must be application/json."}}
```

### `405` — wrong method

The only response that is **not** the JSON envelope: Flask returns an HTML error
page (`text/html; charset=utf-8`).

```bash
curl -s -i -X DELETE http://localhost:5055/api/v1/coupons \
  -H 'X-API-Key: local-dev-key-change-me' | head -1
```

---

## Error reference

| Status | `code` | `field`? | What the caller should do |
|---|---|---|---|
| 400 | `invalid_field` | **yes** | Fix the named field and retry |
| 401 | `unauthenticated` | no | Send a valid `X-API-Key` |
| 404 | `coupon_not_found` | no | The coupon id is wrong or deleted |
| 404 | `reservation_not_found` | no | The reservation id is wrong |
| 404 | `not_found` | no | Wrong URL path |
| 409 | `coupon_inactive` | no | Do not retry — offer another coupon |
| 409 | `coupon_expired` | no | Do not retry — offer another coupon |
| 409 | `usage_limit_reached` | no | Capacity is gone; may free up if holds lapse |
| 409 | `already_used_by_user` | no | This user has had their turn |
| 409 | `reservation_not_pending` | no | Already used/cancelled/expired — re-reserve |
| 409 | `reservation_expired` | no | The hold lapsed — re-reserve |
| 409 | `amount_mismatch` | no | Retry with the quoted `discount_amount` |
| 422 | `order_below_minimum` | no | Order too small for this coupon |
| 422 | `unsupported_coupon_type` | no | `free_shipping`/`cashback` are not implemented |
| 500 | `internal_error` | no | Server fault — safe to retry; nothing was written |

`field` appears on `invalid_field` responses and on **nothing else**.

## Rules that trip people up

- **Money is always a JSON string**, never a number. `"250.00"` — not `250.00`,
  not `250`. 0–2 decimal places on input, always exactly 2 on output.
- **Money maxes out at 10 integer digits** (`9999999999.99`), matching the
  `NUMERIC(12,2)` column. More is `400`, not `500`.
- **Confirm requires the exact quoted amount.** Not "at most", not "close
  enough" — `usage_amount` must equal `discount_amount` to the cent.
- **Timestamps are RFC 3339 with `Z`**, never `+00:00`.
- **One coupon per user, ever** — unless the reservation is cancelled or lapses.
- **`final_amount` is computed**, not stored: `order_amount - discount_amount`.

## Security note for testing

There is **no user authentication** — the API key authenticates a *service*, not
a person. Anyone holding the key can confirm, cancel, or read **any**
reservation, including one created for a different `user_id`, simply by knowing
its `reservation_id`. The caller is trusted to supply an honest `user_id`.

That is finding **SEC-01** in [`../reports/security-review.md`](../reports/security-review.md)
and it is a property of the current design, not a bug in the implementation.
Do not expose this service directly to untrusted clients.
