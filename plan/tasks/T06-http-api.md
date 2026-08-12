# T06 — HTTP layer: blueprint, validation, auth, error envelope

**Role:** executor
**Depends on:** T02 (models), T03 (calculator), T04 (test harness)
**Contracts:** `plan/contracts/api-contract.md`, `plan/contracts/module-contract.md`
← authoritative, do not deviate

## Objective

Implement `app/api/`: the Flask blueprint serving all five endpoints in the API
contract, hand-written request validation, the `X-API-Key` check, response
serialization, and the mapping from `CouponError` to the JSON error envelope.
At the end, every endpoint, status code, and error code in the API contract is
reachable and tested.

## Context

**You are building in parallel with T05, which is writing the service layer at
the same moment.** You will not see its code. `plan/contracts/module-contract.md`
defines the five service functions and the `CouponError` hierarchy you call
into; treat that document as if the code already existed.

So that you are not blocked on T05: write your tests with the service layer
**patched at the module boundary** (`unittest.mock.patch` on
`app.services.coupon_service.reserve` and friends). You are testing *your* layer
— parsing, auth, status codes, envelope shape, serialization — not the business
rules. T07 runs the two layers together for real. If your tests only pass with a
real service, you have written T07's tests, not yours.

Three things the contract is strict about:

- **Money is a string, always, in both directions.** Parse with `Decimal(str)`
  and reject anything with more than 2 decimal places, a sign, a currency symbol,
  a separator, or a JSON *number* — a float never enters the system. Serialize
  with `str(value.quantize(Decimal("0.01")))`, so `50` renders `"50.00"`.
- **The error mapping is generic.** One handler: any `CouponError` becomes
  `{"error": {"code": e.code, "message": e.message}}` with `e.http_status`. Do
  not branch on subclass — adding a twelfth error to T05 must require zero change
  here.
- **`field` appears only on `invalid_field`.** Never on any other code.

`final_amount` is computed here at serialization time as
`order_amount - discount_amount`; it is not a column.

Per the config contract, **no validation library.** Three request bodies with at
most three fields each; hand-write it.

## In scope

- `app/api/__init__.py` — `register_blueprints(app) -> None`, exactly the
  signature in the module contract. T01's `create_app()` already calls it.
- `app/api/auth.py` — a decorator checking `X-API-Key` against
  `Config.coupon_api_key` with `hmac.compare_digest`; missing or wrong →
  `401 unauthenticated`. Applied to **every** route.
- `app/api/schemas.py` — request parsers and response builders. Parsers reject
  unknown fields, wrong types, missing required fields, malformed UUIDs, empty
  or over-long `user_id`, and bad money strings, each with the offending `field`
  name. Builders emit the `Coupon` and `Reservation` shapes exactly.
- `app/api/errors.py` — the generic `CouponError` handler, a `400 invalid_field`
  handler for the parsers' own exception, a `404 not_found` handler for unknown
  paths, and a `500 internal_error` handler that logs the exception and returns
  a body carrying no detail.
- `app/api/routes.py` — the blueprint at `/api/v1` with `GET /coupons`,
  `POST /coupons/reserve`, `POST /coupons/confirm`, `POST /coupons/cancel`,
  `GET /reservations/<reservation_id>`. Each route: authenticate → parse →
  open a session → call the service with `now=datetime.now(timezone.utc)` →
  commit on success, roll back on any exception → serialize.
- `tests/test_api_contract.py` — your tests, with the service patched.

## Out of scope

- **Any business rule.** No expiry check, no limit check, no discount
  arithmetic, no locking, no counter maintenance. Every one of those is T05's.
  If a rule appears in your layer it now exists in two places.
- `app/services/**` (T05), `app/domain/**` (T03), `app/models/**` (T02),
  `tests/conftest.py` (T04), `app/__init__.py` (T01).
- End-to-end tests against a real service (T07) and concurrency (T08).

## Files you own

`app/api/__init__.py`, `app/api/auth.py`, `app/api/schemas.py`,
`app/api/errors.py`, `app/api/routes.py`, `tests/test_api_contract.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] `register_blueprints(app)` matches the module contract's signature and
      registers all five routes under `/api/v1`.
- [ ] Every route returns `401 unauthenticated` with no `X-API-Key`, and again
      with a wrong one — asserted route by route, including `GET /coupons`.
- [ ] The `401` check runs **before** body validation: a garbage body with a bad
      key returns `401`, not `400`.
- [ ] A `CouponError` subclass raised by the patched service produces
      `{"error":{"code","message"}}` at its `http_status`, with **no** `field`
      key — verified for at least one 404, one 409, and one 422.
- [ ] The error handler is generic: a test raising an ad-hoc `CouponError`
      subclass unknown to `app/api/` still maps correctly.
- [ ] Validation returns `400 invalid_field` with the right `field` for: missing
      field, unknown field, malformed UUID, empty `user_id`, 129-char `user_id`,
      `order_amount` as a JSON number, `"12.345"`, `"-5.00"`, `"abc"`, and a
      non-object JSON body.
- [ ] A `POST` without `Content-Type: application/json` returns
      `400 invalid_field` with `field: "content-type"`.
- [ ] `GET /coupons?bogus=1` returns `400 invalid_field`; `?code=` filters.
- [ ] Money serializes with exactly 2 decimals: a `Decimal("50")` discount
      renders as `"50.00"`, and `Decimal("0")` as `"0.00"`.
- [ ] `final_amount` equals `order_amount - discount_amount` in every reservation
      response.
- [ ] Timestamps serialize as RFC 3339 with a `Z` suffix, never `+00:00`.
- [ ] Reserve returns `201`; confirm, cancel, and reservation-read return `200`.
- [ ] An unexpected exception from the patched service yields `500 internal_error`
      with no leaked detail in the body, and the session is rolled back.
- [ ] `grep -rn "float(" app/api/` finds nothing.

## Verify

```bash
uv run pytest tests/test_api_contract.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T06.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T06.json <<'JSON'
{"task":"T06","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T02.md`,
`plan/reports/T03.md`, and `plan/reports/T04.md`. The manifest alone is stale the
moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T06-<n>.md` with what the plan said, what you
did, and **why**. Changing a path, a status code, a field name, or an error code
contradicts the frozen API contract, and changing an assumed service signature
breaks T05 mid-flight: both are `contract`-severity. **Stop immediately, do not
implement it, do not edit the contract.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T06.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
