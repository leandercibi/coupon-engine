# Security review — coupon-engine

**Task:** T10 · **Reviewer:** orchestrator-run-1 / security-reviewer / T10-worktree
**Date:** 2026-08-12 · **Commit reviewed:** `0b00cd2` (T07b) on `main`
**Scope of change:** none. This review changed no code. Every defect below is a
finding, not a fix.

---

## 1. Threat model

### The system as deployed today

This is **not** a networked service. `plan/deviations/ORCH-01.md` replaced the
planned Docker Postgres with the developer's own machine, and that materially
changes what "attack" means here:

| | Reality being reviewed |
|---|---|
| Database | PostgreSQL 16 (Homebrew) on `localhost:5432` |
| Role | `leander`, **no password**, local `trust` auth, and — verified — a **superuser** (`pg_roles.rolsuper = t`) |
| Database | `demo_db`, **shared with an unrelated project** that owns `public.users` and `public.alembic_version` |
| Isolation | Postgres `search_path` with `public` deliberately excluded (`app/db.py:38-48`) |
| Containers | none. There is no `docker-compose.yml` and no containerised environment |
| Secrets | `.env` is gitignored; `.env.example` is committed carrying the placeholder `COUPON_API_KEY=local-dev-key-change-me` |
| Transport | plain HTTP over loopback. Nothing in the repo terminates TLS |
| Process manager | none. There is no WSGI entrypoint, no CI, no deployment config |

So the honest framing for every finding below is: **a developer box behind a
loopback interface is not breached by a passwordless database.** Anyone who can
reach `localhost:5432` already has a shell as `leander` and does not need the
coupon engine to get at `demo_db`. What the posture does change is the **blast
radius of a bug**, and that is assessed in §9 and §12.

### In scope

- `app/**`, `migrations/**`, `seed.py`, `.env.example`, `.gitignore`,
  `alembic.ini`, `pyproject.toml`, `docs/`, `tests/**` read for security
  properties only.
- Git history searched for committed secrets (§4.4).
- The attacker model the PRD actually posits (decision **D3**, `plan/PRD.md:77`):
  a **server-to-server API behind a static `X-API-Key`**. The caller is the
  customer's own order service. No browser calls it, so there is **no CORS
  surface, no CSRF surface, no session, and no cookie**. Those are absent by
  design, not overlooked.

Given that, the questions worth spending words on are not "can an anonymous
attacker read data" (§4 shows the key is enforced everywhere). They are:

1. **Authorization** — there is no end-user authentication at all. Anyone
   holding the one service key can act as any `user_id` and, more sharply, can
   act *on any reservation*, including one it did not create (§5).
2. **Shared-database blast radius** — one bug away from another project's data,
   with superuser privileges behind the connection (§9).
3. **Lock-contention denial of service** — every reserve on a hot coupon
   serializes on one row lock, and there is no timeout anywhere (§8.1).
4. **Economic abuse** — what this system loses when it is wrong is money, not
   data (§6).

### Out of scope

- Changing code. Findings only.
- Recommending end-user authentication, rate limiting, audit logging, or a
  deployment pipeline **as findings** — all are explicit PRD non-goals, listed
  in §13 so the decision stays visible without being relitigated.
- Correctness, duplication, and general code quality — that is T09's review.
- Documentation quality — T11.
- Infrastructure the repository does not contain: no CI, no Dockerfile, no
  reverse proxy, no cloud configuration, no `docker-compose.yml` (see §14).

---

## 2. Findings at a glance

Every finding carries an attacker scenario naming access level and outcome.
Severity is stated **for the posture the system is intended for** (a
server-to-server API on a network); where the current local-dev posture changes
that, it is said explicitly.

| ID | Sev | Finding | Location |
|---|---|---|---|
| [SEC-01](#sec-01) | **high** | No ownership binding on `confirm` / `cancel` / read — any key holder can act on any reservation | `app/services/coupon_service.py:257,287,308`; `app/api/routes.py:71-104` |
| [SEC-02](#sec-02) | **high** | App connects as a passwordless **superuser** to a database shared with another project; schema isolation is convention, not privilege | `.env.example:8,11`; `app/db.py:60-66` |
| [SEC-03](#sec-03) | **high** | Reserve-storm with fabricated `user_id`s exhausts a coupon's usage limit for the whole TTL window | `app/services/coupon_service.py:222-234` |
| [SEC-04](#sec-04) | medium | Lock-contention DoS: no `lock_timeout`/`statement_timeout`, one global 15-connection pool — a hot-coupon storm starves *every* endpoint | `app/db.py:60-66` |
| [SEC-05](#sec-05) | medium | `order_amount` is caller-asserted and never re-verified; an uncapped percentage coupon yields an unbounded discount | `app/api/schemas.py:86-108`; `app/services/coupon_service.py:245` |
| [SEC-06](#sec-06) | medium | No `MAX_CONTENT_LENGTH` — request bodies are unbounded and fully buffered and parsed | `app/__init__.py:32` |
| [SEC-07](#sec-07) | low | `Config` is a plain dataclass, so `repr(config)` prints `coupon_api_key` in clear | `app/config.py:72-89` |
| [SEC-08](#sec-08) | low | `seed.py` prints the full `DATABASE_URL`, credentials included | `seed.py:218` |
| [SEC-09](#sec-09) | low | `DROP SCHEMA … CASCADE` fires on any online migration whose version table is empty | `migrations/env.py:67-81` |
| [SEC-10](#sec-10) | info | `400` bodies reflect attacker-supplied field and query-parameter names verbatim | `app/api/schemas.py:65,126` |
| [SEC-11](#sec-11) | info | `404` and `405` are distinguishable **without** a key — path/method enumeration | `app/api/errors.py:75-85` |
| [SEC-12](#sec-12) | info | No TLS anywhere; `X-API-Key` is a bearer credential in cleartext | repo-wide |
| [SEC-13](#sec-13) | info | `SQL_ECHO=true` would log bound parameters including `user_id` | `app/db.py:63` |
| [SEC-14](#sec-14) | info | Schema-identifier guard uses `$`, so a trailing newline passes — unexploitable, but the anchor should be `\Z` | `app/db.py:32`; `migrations/env.py:43` |

Nothing rated **critical**. There is no injection, no authentication bypass, no
secret in the repository, and no information disclosure in an error body.

---

## 3. What is genuinely well built

Stated up front so the findings are read in proportion.

- **No raw SQL anywhere in the request path.** Every statement in `app/services`
  and `app/api` is SQLAlchemy Core/ORM with bound parameters (§7).
- **Money never becomes a float.** `Decimal` end to end, JSON *numbers* rejected
  outright (`app/api/schemas.py:89-92`), and — ORCH-02/T06b — bounded at 10
  integer digits so contract-valid input can no longer overflow `NUMERIC(12,2)`
  into a `500`.
- **The row lock is real**, proven by falsification rather than assertion: T08
  monkeypatched `.with_for_update()` away and six concurrency tests went red
  (`plan/reports/T08.md`).
- **The `500` body is provably inert** — see §8.4.
- **The database enforces its own invariants.** `discount_amount <= order_amount`
  is a `CHECK` constraint (`app/models/usage.py:91-93`), not just application
  arithmetic, so a bug in `compute_discount` cannot write an over-discount row.
- **`public` is fenced off in three independent places**: `search_path`
  excludes it (`app/db.py:48`), the migration refuses to target it
  (`migrations/env.py:59-63`), and a test asserts `current_schemas(false)` does
  not contain it (`tests/test_schema.py:621-626`).

---

## 4. Authentication — the `X-API-Key` check

### 4.1 Every route, individually confirmed

`app/api/auth.py::require_api_key` is applied as a decorator directly beneath
each route decorator, so it runs **before** any body parsing. All five routes in
`app/api/routes.py`, checked one by one:

| # | Route | Method | Decorator | Line |
|---|---|---|---|---|
| 1 | `/api/v1/coupons` | GET | `@require_api_key` | `app/api/routes.py:48` |
| 2 | `/api/v1/coupons/reserve` | POST | `@require_api_key` | `app/api/routes.py:57` |
| 3 | `/api/v1/coupons/confirm` | POST | `@require_api_key` | `app/api/routes.py:72` |
| 4 | `/api/v1/coupons/cancel` | POST | `@require_api_key` | `app/api/routes.py:86` |
| 5 | `/api/v1/reservations/<reservation_id>` | GET | `@require_api_key` | `app/api/routes.py:97` |

There are **no other routes**. `app/api/__init__.py:17` registers exactly one
blueprint, and `tests/test_api_contract.py:294-308` asserts the registered rule
set is exactly those five — so a sixth, undecorated route cannot be added
silently. There is no health check, no metrics endpoint, no debug route.

Confirmed live, this run:

```
$ TEST_DB_SCHEMA=coupon_test_t10 uv run pytest tests/test_api_contract.py -q \
    -k "api_key or 401 or routes_are_registered"
15 passed, 105 deselected in 2.84s
```

Those 15 cover missing key on every route, wrong key on every route, a garbage
body with a bad key returning `401` and not `400`
(`tests/test_api_contract.py:342`), and no-key-no-body returning `401`.

### 4.2 The comparison is constant-time — confirmed

`app/api/auth.py:31-33`:

```python
if provided is None or not hmac.compare_digest(
    provided.encode("utf-8"), expected.encode("utf-8")
):
```

`hmac.compare_digest` is the correct primitive, and encoding both sides to
`bytes` first is deliberate and right: `compare_digest` raises `TypeError` on a
non-ASCII `str`, so a hostile header value like `X-API-Key: café` would
otherwise raise out of the auth decorator into the `500` handler. As written it
returns a clean `401`.

The one residual leak is **key length**, which `compare_digest` does not hide.
That is inherent to the primitive and not practically exploitable against a
high-entropy key; noted, not raised as a finding.

### 4.3 No default or fallback key — confirmed

`app/config.py:102` reads the key through `_require`, and `_require`
(`app/config.py:37-44`) raises `ConfigError` naming the variable when it is
absent **or empty or whitespace-only** (`_get`, `app/config.py:29-34`, treats
`""` as absent). The `Config` dataclass declares `coupon_api_key: str` with
**no default value** (`app/config.py:82`) — it sits above the defaulted fields,
so Python itself would reject a default being added there without reordering.
The application therefore cannot boot without an operator-supplied key. This
matches `plan/contracts/config-contract.md:23,30`, which states the requirement
explicitly.

### 4.4 The key is in no log line, no error body, and no committed file

**No log line.** The entire application contains exactly one logging call:
`current_app.logger.exception("unhandled error serving a request")`
(`app/api/errors.py:86`). It is a constant string. Nothing in `app/**` logs a
request, a header, a config object, or a `user_id`
(`grep -rn "logger\|logging\|print(" app/` returns only that line and the
`logging.basicConfig` in `app/__init__.py:30`).

**No error body.** The `401` body is a fixed string,
`"A valid X-API-Key header is required."` (`app/api/auth.py:35`) — it does not
echo the provided key, and it does not distinguish "missing" from "wrong". The
`500` body is a fixed string (§8.4). `tests/test_api_contract.py:891-898`
additionally asserts that a fabricated secret embedded in an exception message
(`"psycopg: password=hunter2 blew up"`) never appears in the response.

**No committed file.** `git history` scan — the exact commands and their exact
results:

> Note: this repository has a shell hook that abbreviates `git` output, which
> silently truncates diffs. Every command below was run through `rtk proxy` to
> get the raw bytes; a naive `git log -p | grep` here yields a **false
> negative** and must not be trusted.

```
$ rtk proxy git log -p --all > hist.txt          # 17,514 lines, all 31 commits
$ grep -nE "^\+.*COUPON_API_KEY" hist.txt | wc -l
16
```

All 16 hits inspected. Fifteen are documentation, contracts, config-reading
code, or test fixtures (`"unit-test-key"`, `"k"`, `""`). The sixteenth is the
committed placeholder, and it is the only line in history that assigns a value:

```
hist.txt:12429:+COUPON_API_KEY=local-dev-key-change-me     # .env.example
```

```
$ grep -c "local-dev-key-change-me" hist.txt
1
$ grep -rn "local-dev-key-change-me" .            # working tree
./.env.example:21:COUPON_API_KEY=local-dev-key-change-me
```

One occurrence in history, one in the working tree, both the same
`.env.example` line. `local-dev-key-change-me` is a self-labelling placeholder,
not a real credential.

```
$ rtk proxy git log --all --diff-filter=A --name-only --pretty=format: \
    | sort -u | grep -E "^\.env"
.env.example
```

**No `.env` has ever been added to the repository**, and `.gitignore:1` lists
`.env`. Confirmed.

Broader secret sweep:

```
$ grep -nEi "(password|passwd|secret|token)[\"' ]*[:=][\"' ]*[A-Za-z0-9_-]{6,}" hist.txt
5757:+    services.raises("reserve", RuntimeError("psycopg: password=hunter2 blew up"))
```

One hit, and it is the deliberate fake described above — a test asserting the
`500` body does **not** contain it (`tests/test_api_contract.py:891-898`). No
real credential exists in this repository's history.

---

## 5. Authorization — the part that matters

### <a id="sec-01"></a>SEC-01 · **high** · No ownership binding on `confirm`, `cancel`, or read

`app/services/coupon_service.py:257,287,308` — `confirm`, `cancel`, and
`get_reservation` take a `reservation_id` and nothing else. There is no
`user_id` parameter, no caller identity, and no check that the reservation
belongs to whoever is asking. The routes at `app/api/routes.py:71-104` pass
straight through. `app/api/schemas.py:140-152` shows the request bodies carry no
identity field either.

Verified live, this run, against schema `coupon_test_t10`:

```
reserve  user_id="victim"                     -> 201, reservation f33e4d42-…
confirm  {"reservation_id": "f33e4d42-…", …}  -> 200, usage_status "used"
```

The confirming request named nobody. It could not have — the endpoint has
nowhere to say who is calling.

**Attacker scenario.** *Access level:* any party holding the single
`COUPON_API_KEY` — a second internal service, a compromised staging host, a
contractor's script, or a second tenant if the key is ever shared. *Given:* one
reservation UUID, which the API returns in plaintext to whoever created it and
which leaks through logs, order records, support tickets, and error reports.
*Outcome:* that party can **confirm** a reservation it did not create (burning
the victim's per-user allowance and freezing the discount), or **cancel** it
(silently releasing the hold, so the victim's later `confirm` returns
`409 reservation_not_pending` and their checkout fails), or **read** it
(disclosing another user's `user_id` and order amount).

**What limits it.** `usage_id` defaults to `gen_random_uuid()`
(`app/models/usage.py:60`) — 122 bits of CSPRNG entropy, not enumerable, and
there is no listing endpoint for reservations. So this requires *knowing* an ID,
not guessing one. Within the PRD's single-trusted-caller model the caller
already owns every reservation, which is why this is `high` and not `critical`.

**Whose defect it is.** The implementation matches
`plan/contracts/api-contract.md:250-283,319-349` exactly; the *contract* is what
omits ownership. The mitigation is therefore a contract change, not a patch:
require `user_id` on `confirm` and `cancel` and reject a mismatch with
`404 reservation_not_found` (never `403` — that would confirm the ID exists).
Until then, the operational control is: **the API key must be issued to exactly
one caller**, and treating it as a shared internal credential converts this into
a cross-tenant vulnerability.

### 5.1 The consequence of trusting body-supplied `user_id`, stated plainly

`user_id` arrives in the `reserve` body, is validated only for type, emptiness,
and a 128-character bound (`app/api/schemas.py:111-119`), and is then written
verbatim. The service never asks where it came from.

**Therefore: any holder of the API key can act as any user.** They can consume
another person's one-per-user allowance on a coupon
(`uq_coupon_user_active`, `app/models/usage.py:99-105`), so the real user then
gets `409 already_used_by_user` and cannot use a coupon they never used. They
can mint unlimited *new* identities to take capacity (SEC-03). And every row in
`coupon_usage` attributed to a user is an **assertion by the caller**, not
evidence — this data cannot settle a dispute about who redeemed what.

**This is design decision D3 (`plan/PRD.md:77`), not a defect.** It is recorded
here because the responsibility has to land somewhere explicit:

> **The calling order service is solely responsible for authenticating the end
> user and for the truthfulness of every `user_id` it sends. The coupon engine
> performs no verification of any kind and has no way to. If the calling service
> is compromised, or exposes this API transitively to untrusted input, per-user
> coupon limits become unenforceable and the usage ledger becomes unreliable as
> a record of who did what.**

Operators need to see that sentence. It belongs in the README (T11), not only in
this report.

---

## 6. Economic abuse — the four questions, answered

### 6.1 Can a caller obtain a discount larger than the coupon allows? — **No, but see the caveat**

Relative to the coupon's own rules: no. The discount is computed **server-side**
in `app/domain/discount.py:47-86` from columns the caller cannot touch — there
is no coupon-administration endpoint (a PRD non-goal), so `discount_value`,
`max_discount_amount`, and `min_order_amount` are not attacker-reachable. The
caller's `discount_amount` in the request is ignored; it isn't a request field
at all. Four independent caps apply, in order: quantize, `max_discount_amount`,
`order_amount` itself (line 83), re-quantize. The database then enforces
`discount_amount <= order_amount` as a `CHECK`
(`app/models/usage.py:91-93`) — belt and braces.

**The caveat is SEC-05**: the *percentage base* is caller-asserted.

### <a id="sec-05"></a>SEC-05 · **medium** · `order_amount` is never verified, and an uncapped percentage coupon has no ceiling

`app/api/schemas.py:86-108` bounds `order_amount` only by shape and magnitude
(at most 10 integer digits, ORCH-02). Nothing checks it against a real order —
there is no order system here to check against. For a percentage coupon with
`max_discount_amount IS NULL`, the discount scales with it without limit.
Demonstrated live this run against a 10%-uncapped coupon:

```
POST /coupons/reserve  order_amount "9999999999.99"
  -> 201  discount_amount "1000000000.00"   final_amount "8999999999.99"
```

A one-billion-unit discount, contract-valid at every step. `seed.py:65-76` ships
exactly such a coupon (`SAVE10UNCAPPED`), so the shape is not hypothetical.

**Attacker scenario.** *Access level:* any holder of the API key, or any input
path that reaches the caller's order service and can influence the order total
it forwards. *Outcome:* a `reservation` (and, after `confirm`, a `used` ledger
row) carrying an arbitrarily large `discount_amount`. Whether that becomes money
depends entirely on how the caller consumes `final_amount` — this service moves
no money itself, which is why this is `medium` and not `high`.

**Mitigations, in order of value:** (1) give every percentage coupon a
`max_discount_amount` — a data-hygiene rule, enforceable today with a `CHECK`
that `discount_type <> 'percentage' OR max_discount_amount IS NOT NULL`;
(2) treat `final_amount` as advisory in the caller and recompute against the
authoritative order; (3) lower the money bound from 10 integer digits to
something a real order can plausibly reach.

### 6.2 Can a caller redeem past the usage limit? — **No**

`app/services/coupon_service.py:232-234` checks
`coupon_usage_count >= coupon_usage_limit` **while holding
`SELECT … FOR UPDATE` on the coupon row** (taken at line 210, before any usage
row is read), and immediately after the lazy-expiry sweep has corrected the
counter (line 211). T08 proved this by falsification, not by assertion: removing
`.with_for_update()` turns six concurrency tests red, including
`test_limit_one_two_concurrent_users_yields_exactly_one_success` and
`test_limit_three_eight_concurrent_users_yields_exactly_three_successes`
(`plan/reports/T08.md`). Serialization on the coupon row is what makes the limit
a real limit and not a check-then-act race.

### 6.3 Can a caller redeem twice? — **No**

Two independent barriers.

*The same reservation twice:* `confirm` requires `usage_status is PENDING`
(`app/services/coupon_service.py:273`) and sets it to `USED`, under the coupon
lock. Verified live:

```
confirm (first)   -> 200  usage_status "used"
confirm (again)   -> 409  {"code":"reservation_not_pending"}
```

*The same user twice on one coupon:* checked at
`app/services/coupon_service.py:222-230` against `pending` **and** `used` rows,
and backstopped by the partial unique index `uq_coupon_user_active`
(`app/models/usage.py:99-105`). T08 ran that race 13 times and got
`409 already_used_by_user` every time, never a raw `IntegrityError` — the index
is a genuine backstop reachable only if the lock is gone.

Also confirmed live: inflating `usage_amount` at confirm time is rejected —
`confirm` with `"99.00"` against a reserved `"10.00"` returns
`409 amount_mismatch` (`app/services/coupon_service.py:275-277`) and
deliberately leaves the row `pending` so a legitimate retry still works.

### 6.4 Can a caller confirm someone else's reservation? — **Yes**

**Yes.** See [SEC-01](#sec-01) — demonstrated live above. The endpoint has no
concept of who is calling, so it cannot distinguish "the creator" from "anyone
else with the ID". This is the single most important sentence in this report.

### <a id="sec-03"></a>SEC-03 · **high** · Reserve-storm: fabricated `user_id`s can exhaust a coupon

The per-user guard (`app/services/coupon_service.py:222-230`) keys on the
caller-supplied `user_id` alone. Since `user_id` is unverified (§5.1) and its
only constraint is 1–128 characters, a caller can mint unlimited distinct
identities.

**Attacker scenario.** *Access level:* any holder of the API key. *Action:*
issue `coupon_usage_limit` reserves against one coupon with fabricated
`user_id`s — no confirm needed, and each call is a single cheap request.
*Outcome:* `coupon_usage_count` reaches the limit and every genuine customer
gets `409 usage_limit_reached`. The block persists for the full
`RESERVATION_TTL_MINUTES` (default 15) and is trivially renewed by re-storming
after each sweep. A promotional campaign can be held down indefinitely at
negligible cost, and the coupon's capacity is consumed by nobody.

**Mitigation.** Genuinely hard without an identity the service can trust — which
is what D3 gave up. Practical partial controls: rate-limit reserves per coupon
at the edge (a PRD non-goal, so this is an operator control, not a code change);
shorten the TTL; alert on reserve-to-confirm ratio per coupon. Recorded so the
cost of D3 is visible, not as a demand that D3 be reversed.

---

## 7. SQL construction — every site, with its result

Enumerated by `grep -rn --include='*.py' -E 'text\(|op\.execute|conn\.execute|connection\.execute'` over `app/`, `migrations/`, `seed.py`, plus a read of every service and route function.

| # | Site | Construction | Interpolation? | Verdict |
|---|---|---|---|---|
| 1 | `app/db.py:48` `_search_path_options` | f-string `f"-csearch_path={schema}"` into libpq `options` | **yes — schema name** | **Guarded, sufficient. See analysis below.** |
| 2 | `app/services/coupon_service.py:105` `_lock_coupon` | `select(Coupon).where(...).with_for_update()` | no — bound param | Safe |
| 3 | `app/services/coupon_service.py:130-136` sweep | `select(Usage).where(...)` | no — bound params | Safe |
| 4 | `app/services/coupon_service.py:161` reservation lookup | `select(Usage.coupon_id).where(...)` | no | Safe |
| 5 | `app/services/coupon_service.py:172` re-read under lock | `select(Usage).where(...)` | no | Safe |
| 6 | `app/services/coupon_service.py:188-194` `list_coupons` | `select(Coupon).where(...)`, `func.upper(Coupon.coupon_code) == func.upper(code)` | **no** — the caller-supplied `code` is a bound parameter wrapped in `func.upper()`, not string-spliced | Safe. This is the only endpoint taking free text into a `WHERE`, and it is parameterised |
| 7 | `app/services/coupon_service.py:222-228` per-user check | `select(Usage.usage_id).where(Usage.user_id == user_id, ...)` | no — `user_id` is a bound param | Safe. Free-text `user_id` never reaches SQL as text |
| 8 | `app/models/coupon.py:82,93,101,106,109,130` | `text()` server defaults and `text("upper(coupon_code)")` index expression | no — literal constants | Safe |
| 9 | `app/models/usage.py:60,74,81,84,104,110` | `text()` defaults and partial-index predicates | no — literal constants | Safe |
| 10 | `migrations/versions/0001_initial_schema.py:41-50,106,190-193` | `op.execute("CREATE TYPE …")`, `CREATE UNIQUE INDEX …`, `DROP TYPE …` | no — string literals, no variables | Safe |
| 11 | `migrations/env.py:76` | `text(f'SELECT count(*) FROM "{schema}".alembic_version')` | **yes — schema** | Guarded (regex + `public` refusal, lines 57-63) and quoted. Sufficient |
| 12 | `migrations/env.py:80` | `text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')` | **yes — schema** | Guarded as above. Injection-safe; but see [SEC-09](#sec-09) for the *destructive* concern |
| 13 | `migrations/env.py:104` | `text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')` | **yes — schema** | Guarded as above. Sufficient |
| 14 | `seed.py:193-194` | `select(Coupon).where(func.upper(Coupon.coupon_code) == code.upper())` | no — and the value is a module constant, not input | Safe |
| 15 | `seed.py:199` | `Coupon(**values)` ORM insert | no | Safe |
| 16 | `tests/conftest.py:177` | `text(f"TRUNCATE {', '.join(TABLES)} …")` | interpolated from a **module-level constant tuple** | Safe. Test-only |
| 17 | `tests/test_concurrency.py:132,321,348,535` | `text(f"SET statement_timeout = '{...}'")` | interpolated from module constants | Safe. Test-only |

**Result: no attacker-controlled value is string-interpolated into SQL anywhere
in the application.** `user_id`, `code`, the UUIDs, and both money fields all
travel as bound parameters.

### Site 1 in detail — is the identifier guard sufficient?

```python
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

def _search_path_options(schema: str) -> str:
    if not _IDENTIFIER.match(schema):
        raise ValueError(...)
    return f"-csearch_path={schema}"
```

**Yes, it is sufficient — but it has one real weakness that happens not to
matter here, and that weakness is worth writing down.**

1. **The regex is anchored, but with Python's trailing-newline gap.** `^…$` with
   `re.match` looks airtight and mostly is. It is not quite: Python's `$` also
   matches immediately *before* a final newline, so a trailing `\n` slips
   through. Tested, not assumed:

   ```
   'coupon'        -> True
   'coupon\n'      -> True     <-- passes the guard
   'coupon\nfoo'   -> False
   'coupon\ndrop'  -> False
   'coupon;--'     -> False
   'cou pon'       -> False
   ```

   **Not exploitable, for two independent reasons.** First, the *only* string
   that slips through is one with nothing after the newline — anything following
   it is rejected — so no second `-c` option can be appended and the resulting
   `options` string is `-csearch_path=coupon` plus trailing whitespace, which
   libpq parses identically. Second, the value cannot carry a newline this far
   anyway: `Config._get` (`app/config.py:29-34`) `.strip()`s every environment
   value before it is ever seen. Only a direct `schema=` keyword argument from
   application code could present one. **Still worth fixing**: `\Z` instead of
   `$` closes the gap in both `app/db.py:32` and `migrations/env.py:43`, and it
   costs one character. A guard whose correctness depends on a second, unrelated
   `.strip()` elsewhere is a guard that will eventually be wrong.
2. **The character set admits nothing a libpq `options` string parses
   specially.** The dangerous characters in that context are whitespace (which
   would start a second `-c` option) and backslash (escaping); both are excluded.
3. **The value is not attacker-reachable.** `schema` comes from `DB_SCHEMA` /
   `TEST_DB_SCHEMA` (`app/config.py:104-105`) or from an explicit `schema=`
   kwarg used by the test harness. It is operator input, never request input.
   There is no code path from an HTTP body to this function.
4. **It fails closed.** A bad value raises `ValueError` at engine construction —
   the app does not boot, rather than booting with a broken `search_path` and
   silently resolving unqualified names against `public`. That last point is the
   real reason the guard matters here: the failure mode it prevents is not
   injection so much as **falling back into another project's schema**.

The same regex plus an explicit `public` refusal guards `migrations/env.py`
(lines 57-63), which is the stricter of the two and correct given site 12 is a
`DROP … CASCADE`.

One narrow observation, not a finding: a schema name that is a Postgres reserved
word (e.g. `user`) would pass the regex and produce an unquoted `search_path`
entry. libpq's `-csearch_path=user` would set a path Postgres resolves oddly
rather than erroring. Harmless in practice, unreachable from a request, and
`migrations/env.py` quotes its interpolations anyway.

---

## 8. Availability, resource exhaustion, and error hygiene

### <a id="sec-04"></a>8.1 SEC-04 · **medium** · Lock-contention DoS — there are no timeouts

Every `reserve` on a coupon takes `SELECT … FOR UPDATE` on that one
`coupon_details` row (`app/services/coupon_service.py:105,210`) and holds it
until the request's transaction commits at `app/api/routes.py:51`. Reserves on
one coupon are therefore **fully serialized**, by design and correctly. The
problem is what happens when they queue.

Engine configuration, read out of the live engine this run:

```
pool: QueuePool  size 5  max_overflow 10  pool_timeout 30.0s
```

`app/db.py:60-66` sets `echo`, `pool_pre_ping`, `future`, and `connect_args`
— and nothing else, so those are SQLAlchemy's defaults. **The statement on
timeouts is: there are none.** No `statement_timeout`, no `lock_timeout`, no
`idle_in_transaction_session_timeout` — not in `connect_args`, not in the URL,
not in `.env.example`, not anywhere in `app/`
(`grep -rn "timeout" app/` returns nothing). Every `statement_timeout` in this
repository is inside `tests/test_concurrency.py`, set by the test to make
blocking observable. T08 records the production behaviour exactly:
*"B queues on the real lock with no timeout"* (`plan/reports/T08.md:172`).

**Attacker scenario.** *Access level:* any holder of the API key. *Action:*
issue ~15 concurrent `reserve` calls against one popular coupon, or simply be a
flash sale. *Outcome, in three stages:* (1) all 15 pooled connections park on
the one row lock, waiting **without any bound**; (2) request 16 blocks at pool
checkout for 30 s and then raises `TimeoutError` → `500 internal_error`;
(3) because the pool is a single module-level global (`app/db.py:34-35`),
**every other endpoint is starved too** — `GET /coupons`, confirms, cancels, and
reserves on *unrelated* coupons all fail, even though only one coupon is hot.
A slow client that opens a transaction and stalls extends stage 1 indefinitely.

**Mitigation, and it is cheap.** The connection already carries libpq options
for `search_path`; timeouts belong in the same string:

```
-csearch_path=coupon -clock_timeout=3000 -cstatement_timeout=10000
```

A `lock_timeout` converts an unbounded stall into a fast, retryable failure —
but note it surfaces as `psycopg.errors.LockNotAvailable`, which today would
become a `500`; it would want a `CouponError` mapping (e.g.
`503`/`409 try_again`) to be a real improvement rather than a faster `500`.
Sizing the pool and setting `pool_timeout` explicitly rather than inheriting
defaults is the companion change. All of this is a code change and therefore
outside this task — it is written up here, not applied.

### <a id="sec-06"></a>8.2 SEC-06 · **medium** · Unbounded request bodies

Read from the live app this run: `MAX_CONTENT_LENGTH: None`. Flask sets no
limit, `app/__init__.py:32` does not set one, and there is no reverse proxy in
this repository to set one for it.

**Attacker scenario.** *Access level:* holder of the API key (the `401` path
never touches the body, so an unauthenticated caller cannot trigger the parse —
though it can still occupy a socket). *Action:* `POST /api/v1/coupons/reserve`
with `Content-Type: application/json` and a multi-gigabyte body. *Outcome:*
`request.get_json(silent=True)` (`app/api/schemas.py:55`) buffers and parses the
whole thing before any field validation runs; memory exhaustion, and the process
dies for every other caller. *Mitigation:* `app.config["MAX_CONTENT_LENGTH"]`
of a few kilobytes — the largest legitimate body here is roughly 200 bytes.

### 8.3 Unbounded `GET /coupons` — assessed, **not** a finding

There is no pagination, by contract, and `app/services/coupon_service.py:195`
materialises every active unexpired coupon into ORM objects. The response is
therefore O(active coupons) with no ceiling. It is not a finding because
**the attacker cannot grow the table**: coupon administration is a PRD non-goal,
there is no create endpoint, and rows arrive only via `seed.py` (10 rows) or
direct SQL. The response size is bounded by the operator's own data. Worth a
line in the README (T11) so nobody bulk-loads 500k coupons and is surprised;
not a security defect.

Similarly the sweep loop (`app/services/coupon_service.py:138-143`) is bounded
by the number of lapsed pending rows for **one** coupon, i.e. by
`coupon_usage_limit`, and it runs under the lock. Unbounded only for a coupon
with `coupon_usage_limit IS NULL`, where it is still bounded by real reserve
traffic within one TTL window. Acceptable.

### 8.4 `500` responses leak nothing — confirmed, not re-derived

`app/api/errors.py:79-87` catches `Exception`, logs the traceback
**server-side** via `logger.exception`, and returns a fixed envelope. T07b
verified the body end-to-end through a genuine `psycopg.errors.UndefinedTable`
(no mock, no monkeypatch — `plan/reports/T07b.md`), asserting the body is exactly:

```
{"error":{"code":"internal_error","message":"Internal server error."}}
```

and contains none of: `select`, `insert`, `coupon_details`, `coupon_usage`,
`relation`, `does not exist`, `search_path`, `schema`, either schema name, the
connection string, `postgres`, `psycopg`, `sqlalchemy`, `programmingerror`,
`traceback`, `file "`, `app/`. `tests/test_api_contract.py:891-898` adds that a
password embedded in the exception message does not survive into the body.
**Independently re-confirmed** this run: the full suite is green
(`444 passed in 6.08s`). No stack trace, no SQL, no connection string, no key.

The exact-key-set assertion (`set(error) == {"code","message"}`) matters more
than it looks: it means a future handler cannot start attaching a `detail` or
`field` key to `500`s without a test going red.

### 8.5 `SQL_ECHO` and Flask debug are off by default — confirmed

Read from the live app this run: `flask debug: False`, `sql_echo: False`.

- `SQL_ECHO` defaults to `False` in the dataclass (`app/config.py:89`) and via
  `_bool(env, "SQL_ECHO", False)` (`app/config.py:109`); `.env.example:35` ships
  `false`. It is the sole input to `echo=` at `app/db.py:63`.
- Flask debug is never set. `create_app` (`app/__init__.py:14-41`) does not
  touch `app.debug`, `DEBUG`, or `TESTING`, and there is no `app.run(...)`
  anywhere in the repository (`grep -rn "debug\|app.run" app/ docs/ .env.example`
  → no matches). The Werkzeug interactive debugger — which would expose an
  in-browser Python console and print `app.config`, including `APP_CONFIG` and
  hence the API key — is therefore **off unless an operator explicitly passes
  `--debug` to `flask run`**. That is worth one line in the README (T11):
  *never run this with `--debug`.*
- `alembic.ini` sets `sqlalchemy.engine` to `WARNING`, so migrations do not echo
  statements either.

### <a id="sec-13"></a>8.6 SEC-13 · info · What `SQL_ECHO=true` would log

Turning it on logs full statements **and bound parameters**, which includes
`user_id` and order amounts. `user_id` is caller-controlled free text and is
**not** newline-sanitised, so an attacker-chosen `user_id` containing `\n` could
forge additional lines in a log file. Verified reachable: a reserve with
`user_id = "u\n2026-01-01 ERROR fake\r\n"` returns `201` and is stored verbatim.

This is `info`, not a finding, because with `SQL_ECHO=false` — the default and
the only committed setting — **`user_id` is never written to a log at all**; the
application's single log line is a constant string. The exposure exists only
under an explicitly enabled debug setting. Worth documenting as "do not enable
`SQL_ECHO` where logs are parsed or retained".

---

## 9. <a id="sec-02"></a>SEC-02 · **high** · The shared database, and what actually contains the blast

This is the finding most specific to this deployment, so it gets the space.

**The facts, verified.** `.env.example:8,11` point both the app and the tests at
`postgresql+psycopg://leander@localhost:5432/demo_db` — no password, local
`trust` auth per ORCH-01. Queried directly: role `leander` has
`rolsuper = t`, `rolcreatedb = t`, `rolcreaterole = t`. **The application
connects to Postgres as a superuser.** The same `demo_db` holds an unrelated
project's `public.users` and `public.alembic_version`.

**What separates coupon-engine from that other project is `search_path`, and
nothing else.** `app/db.py:38-48` sets `-csearch_path=coupon` with `public`
excluded, so an unqualified `coupon_details` cannot resolve to a foreign table.
That is a good design and it is enforced in three places (§3). But it is a
**name-resolution convenience, not a privilege boundary**: there is no `GRANT`,
no `REVOKE`, and no role separation behind it. A schema-qualified statement
reaches `public.users` immediately, and a superuser connection can additionally
`COPY … FROM PROGRAM` (shell execution as the Postgres OS user), read arbitrary
files with `pg_read_file`, and drop any database on the server.

**Attacker scenario.** *Access level:* today, none — this requires either a SQL
injection (none exists, §7) or the ability to run code in the app process, and
anyone with a shell on this machine is already `leander` and needs no help from
the coupon engine. *Outcome if that ever changes:* the very first SQL-capable
defect on a networked deployment is not "coupon data leaked" but "the database
server and the host are compromised, plus a second project's user table".

**So the honest severity is two-valued.** As a local dev box: `informational` —
this is a normal Homebrew Postgres setup and calling it a breach would be
theatre. As the posture this code would carry into a network: `high`, and
deployment-blocking. The gap between those two numbers is exactly what §12 is
for.

**Mitigation for any non-loopback deployment:** a dedicated non-superuser role
owning only the `coupon` schema, with `GRANT`s limited to the two tables, a
password (or client cert / IAM auth), `scram-sha-256` in `pg_hba.conf`, and
`REVOKE ALL ON SCHEMA public FROM that_role`. Then `search_path` becomes a
convenience *on top of* a real boundary rather than in place of one. A private
database rather than a shared one is strictly better still.

---

## 10. Remaining findings

### <a id="sec-07"></a>SEC-07 · low · `repr(Config)` prints the API key in clear

`app/config.py:72-89` declares `@dataclass(frozen=True)` with `coupon_api_key`
as an ordinary field, so the generated `__repr__` includes its value. Confirmed
live: `repr(config)` contains the key. The object is also stashed at
`app.config["APP_CONFIG"]` (`app/__init__.py:33`), so anything that dumps Flask
config dumps the key with it.

**Attacker scenario.** *Access level:* anyone who can read the application's
logs, a crash report, a CI job's output, or — worst case — a Werkzeug debug page
(§8.5), which renders `app.config` in the browser. *Outcome:* the service
credential in plaintext, which grants every capability in §5 and §6. No code
path today prints it: the one log call is a constant string, and debug is off.
This is a latent hazard rather than a live leak, hence `low`.

**Mitigation:** `coupon_api_key: str = field(repr=False)` — one line, and it
closes the whole class of accident. A test asserting
`config.coupon_api_key not in repr(config)` would keep it closed.

### <a id="sec-08"></a>SEC-08 · low · `seed.py` prints the connection string

`seed.py:218`: `print(f"Seeding schema {config.db_schema!r} of {config.database_url}")`.
Today the URL carries no password (trust auth), so nothing sensitive is
disclosed. The moment a password is added — which is exactly what §9 recommends
— this prints it to stdout, into terminal scrollback, and into any CI log that
ever runs the seeder.

**Attacker scenario.** *Access level:* anyone reading build output or a shared
terminal. *Outcome:* database credentials. *Mitigation:* print the database and
host only, or redact the userinfo component (SQLAlchemy's
`URL.render_as_string(hide_password=True)` does this properly).

### <a id="sec-09"></a>SEC-09 · low · `DROP SCHEMA … CASCADE` on an emptied version table

`migrations/env.py:116` calls `_drop_schema_if_no_revisions_remain` on **every**
online migration run, not only on `downgrade base`. It drops the entire target
schema whenever `alembic_version` is empty (lines 75-81). After a normal
`upgrade head` the table has a row, so the drop does not fire — the intended
path is safe.

**Attacker scenario.** *Access level:* a developer or an automation script, not
a remote attacker — this is a footgun, not an exploit. *Trigger:* pointing
`DB_SCHEMA` at a schema that already contains an empty `alembic_version` (a
half-finished downgrade, a manually created schema, a restore) and running any
alembic command. *Outcome:* silent, irreversible destruction of every table,
index, and enum in that schema. *What saves you:* the `public` refusal at lines
59-63 — verified present and correct — so the foreign project's data is never
the victim. *Mitigation:* run the drop only when the invocation actually was a
`downgrade base`, rather than inferring it from an empty table.

### <a id="sec-10"></a>SEC-10 · info · `400` bodies reflect caller-supplied names

`app/api/schemas.py:65` and `:126` echo unknown field and query-parameter names
into both `message` and `field`. Verified live:

```
POST … {"<script>alert(1)</script>\n\nfake log line": "y"}
  -> 400 {"error":{"code":"invalid_field",
          "field":"<script>alert(1)</script>\n\nfake log line",
          "message":"Unknown field '<script>alert(1)</script>\\n\\nfake log line'."}}
```

**Assessed as not exploitable.** The response is `application/json;
charset=utf-8`, `jsonify` escapes control characters correctly (note the `\\n`
above — the newline is escaped, not literal), no browser consumes this API
(PRD non-goal: any frontend), and the reflection is 1:1 so it amplifies nothing.
The only real consideration is downstream: if the *caller* renders this
`message` into an HTML page or writes it unescaped into a log, the injection
lands there. Worth one line in T11's guide: **treat `message` as untrusted
text.** Length is bounded only by SEC-06.

### <a id="sec-11"></a>SEC-11 · info · `404`/`405` are distinguishable without a key

Error handlers are registered on the app, not the blueprint
(`app/api/errors.py:60-66`), and routing happens before the view's auth
decorator. So, with no key at all: an unknown path returns
`404 {"error":{"code":"not_found",…}}` while a wrong method on a **known** path
returns Flask's default `405` HTML page. Verified live. An unauthenticated
prober can therefore map which paths and methods exist without ever holding the
key.

This discloses only the API surface, which `plan/contracts/api-contract.md`
documents publicly anyway, and the `405` HTML body is explicitly contract-
sanctioned (`api-contract.md:388-390`). Recorded for completeness, not for
remediation.

### <a id="sec-14"></a>SEC-14 · info · The identifier guard's anchor is `$`, not `\Z`

`app/db.py:32` and `migrations/env.py:43` both use
`re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")`. Python's `$` matches before a final
newline, so `"coupon\n"` passes. Full analysis, including why it is not
exploitable and why it should still be fixed, is in §7 under "Site 1 in detail".

**Attacker scenario:** none reachable. The value is operator configuration,
never request input; environment values are `.strip()`ped before they reach the
regex; and the only string that slips through cannot append a second libpq
option. Recorded because the guard is load-bearing (it is what keeps
`search_path` from silently falling back to `public`) and its correctness
currently leans on an unrelated `.strip()` in another module.

### <a id="sec-12"></a>SEC-12 · info · No TLS

`X-API-Key` is a bearer credential: whoever observes it can use it. Nothing in
this repository terminates TLS, and there is no reverse-proxy configuration to
review. Over loopback this is a non-issue. Over any network it is the first
thing to fix, alongside §9 — see §12.

---

## 11. Dependency and configuration hygiene

`pyproject.toml` pins with compatible-release ranges rather than exact versions:
`flask>=3.0,<4`, `sqlalchemy>=2.0,<3`, `psycopg[binary]>=3.1,<4`,
`alembic>=1.13,<2`, `python-dotenv>=1.0,<2`, `pytest>=8.0,<9`. A `uv.lock` is
committed, so builds are reproducible in practice even though the ranges are
open.

The dependency set is small, mainstream, and current-major throughout, and there
is no unpinned transitive surface beyond what `uv.lock` fixes. **I did not run a
CVE scan** — there is no lockfile-auditing tool configured in this repository
and adding one is out of scope for a review that changes nothing. That is stated
as a gap, not as a clean bill of health: a `uv pip audit` / `pip-audit` run
against `uv.lock` is the obvious follow-up and belongs in the CI that the PRD
defers.

`.gitignore` covers `.env`, `__pycache__/`, `.venv/`, `.pytest_cache/`, `*.pyc`
— adequate. `alembic.ini` deliberately carries **no** `sqlalchemy.url`, so there
is no second place for a connection string to be committed. Confirmed: no
credential file, no key material, no `.pem`, no service-account JSON anywhere in
the tree or in history (§4.4).

---

## 12. Before this faces a network

The single most useful list in this report. None of it is a defect *today*;
all of it is a precondition for this ceasing to be a local-development posture.

1. **Replace the superuser trust connection** with a dedicated non-superuser
   role, password or IAM authenticated, `scram-sha-256`, granted only the two
   tables in the `coupon` schema and `REVOKE`d from `public` (SEC-02).
2. **Give coupon-engine its own database.** Schema isolation inside a database
   shared with another project is a convention; a separate database is a
   boundary (SEC-02).
3. **Terminate TLS** in front of the app and never send `X-API-Key` in the clear
   (SEC-12).
4. **Rotate the key off `local-dev-key-change-me`** and issue it to exactly one
   caller — SEC-01 is a cross-tenant vulnerability the moment the key is shared.
5. **Set `lock_timeout` and `statement_timeout`** on the connection, size the
   pool deliberately, and map the resulting lock errors to a retryable response
   (SEC-04).
6. **Set `MAX_CONTENT_LENGTH`** (SEC-06).
7. **`field(repr=False)` on `coupon_api_key`** (SEC-07).
8. **Never run with `flask --debug`** — the Werkzeug console renders
   `app.config`, and the API key is in it (§8.5, SEC-07).
9. **Decide the ownership question** behind SEC-01: either bind reservations to
   a `user_id` the caller must re-present, or accept in writing that the key
   holder may act on every reservation.
10. **Give every percentage coupon a `max_discount_amount`** (SEC-05).

---

## 13. Deferred by design — PRD non-goals, not defects

These are recorded so they are not re-raised as findings by a later reviewer.
Each is an explicit decision in `plan/PRD.md` §3, and several have security
consequences that are accepted knowingly.

| Non-goal | Security consequence, accepted |
|---|---|
| **User authentication** (D3, PRD:77) | `user_id` is caller-asserted. §5.1 and SEC-01/SEC-03 all descend from this. The mitigation is contractual, not technical |
| **Rate limiting** | SEC-03 and SEC-04 have no in-process throttle. An edge control is the intended answer |
| **Audit log** | The `coupon_usage` table is the only record, and it records caller assertions, not verified facts |
| **Observability stack** | No metrics, so lock contention and reserve storms are not detectable from inside the service |
| **CI pipeline** | No automated dependency scanning (§11) and no gate on any of these tests |
| **Deployment** | No TLS, no process manager, no WSGI entrypoint, no secret manager. SEC-12 and much of §12 exist because of this |
| **Any frontend** | Why there is no CORS policy, no CSRF token, and no session — correctly absent. SEC-10 is inert for the same reason |
| **Coupon administration** | No create/update endpoints, which is why §8.3 is not exploitable and why coupon rules are not attacker-reachable (§6.1). A *security benefit* of a non-goal |
| **`free_shipping` / `cashback`** | Rejected with `422` at `coupon_service.py:217-220`. No unreachable benefit-calculation code to attack |
| **Stacking, partial redemption, refunds, currency** | Each removes a class of arithmetic abuse by simply not existing |
| **Background workers / cron** | Expiry is lazy and runs under the coupon lock, so there is no unauthenticated scheduled job to attack — but capacity is only reclaimed when someone touches the coupon |

---

## 14. What I did not review, and why

- **`docker-compose.yml`** — the T10 brief lists it in scope. It **does not
  exist**: ORCH-01 removed containerisation entirely. Nothing to review.
- **CI, deployment, reverse proxy, cloud configuration, secret management** —
  none exist in this repository. Explicit PRD non-goals.
- **The other project sharing `demo_db`** — out of scope and off limits. I
  deliberately did **not** read `public.users`; the blast-radius analysis in §9
  rests on role privileges (`pg_roles`) and on `app/db.py`, not on that project's
  data.
- **`pg_hba.conf` and the host's Postgres configuration** — outside the
  repository. I took ORCH-01's statement of local `trust` auth as given and
  verified only what is queryable: the role is a passwordless superuser.
- **A CVE scan of `uv.lock`** — no auditing tool is configured and adding one
  would change the repository (§11). Flagged as a gap.
- **Correctness, duplication, style, and the two open questions carried in
  `plan/DEVIATIONS.md`** (the per-request `Config.from_env()` in
  `_reservation_ttl`, and the sweep-then-raise in `confirm`) — T09's review.
  Neither has a security consequence I could find: the former re-reads
  `os.environ`, which is process-local and not attacker-influenced; the latter
  is rolled back and the sweep is idempotent.
- **Load and stress testing** — SEC-04's numbers are read from the engine's
  actual pool configuration and from T08's lock proof, not from a load test.
  The mechanism is certain; the exact request rate at which it bites is not
  measured.

---

## 15. Method

Read: `plan/PROTOCOL.md`, `plan/PRD.md` §3, `plan/DEVIATIONS.md`, all nine files
in `plan/deviations/` (ORCH-01 and ORCH-02 in full), all ten reports in
`plan/reports/`, `plan/contracts/api-contract.md` (amended) and
`config-contract.md` (v2), and every file in `app/`, `migrations/`, plus
`seed.py`, `.env.example`, `.gitignore`, `alembic.ini`, `pyproject.toml`,
`docs/dev-setup.md`.

Ran: the full test suite (`444 passed in 6.08s`) and the auth subset
(`15 passed`), both with `TEST_DB_SCHEMA=coupon_test_t10`, which was dropped
afterwards. `public` and the `coupon` schema were never written to. Live probes
for §5, §6, §8 and §10 ran through the Flask test client against
`coupon_test_t10` only, from a scratchpad script outside the repository — **no
file under `app/`, `tests/`, `migrations/`, `seed.py`, or any config file was
modified.** The git-history scan used `rtk proxy` to defeat this environment's
output-abbreviating git hook, which would otherwise have produced a false
negative.
