# T10 — Security review

**Role:** security-reviewer
**Depends on:** T07 (e2e), T08 (concurrency)
**Contracts:** `plan/contracts/api-contract.md`, `plan/contracts/config-contract.md`

## Objective

Assess the implementation for security defects and produce
`reports/security-review.md`. The threat model is narrow and stated below —
your job is to be thorough inside it and explicit about what falls outside it.
You change no code.

## Context

**Threat model.** This is a server-to-server API behind a static `X-API-Key`
(PRD decision D3). There is no end-user authentication; `user_id` arrives in the
body and is trusted by design. The caller is the customer's own order service.
No browser calls it, so there is no CORS, no CSRF surface, and no session.

That means the interesting questions are **not** "can an anonymous attacker read
data" — they are:

1. **Is the API key actually enforced, everywhere, correctly?** Every route,
   including `GET /coupons`. Constant-time comparison. No fallback default key
   in `Config`. Not logged. Not echoed in an error. Not present in
   `.env.example` as a real value. Not committed anywhere in git history.
2. **Economic abuse — the real threat here.** What this system loses when it is
   wrong is money, not data. Can a
   caller with a valid key extract more discount than intended? Reserve-storm to
   deny a coupon to everyone else? Confirm a reservation it did not create?
   Reserve as an arbitrary `user_id` (yes — by design; state the consequence
   plainly and whose responsibility it is).
3. **Injection and input handling.** Any raw SQL string interpolation in the
   service, the sweep, the migration, or `seed.py`. `user_id` is free text
   flowing into SQL and into logs — check both. Length-bounded? Newline
   injection into logs?
4. **Resource exhaustion.** Unbounded `GET /coupons` (no pagination, by
   contract) — how large can that response get? Unbounded request bodies? A
   `user_id` at the 128-char limit is fine; is the limit enforced before the
   database sees it? Any unbounded loop in the sweep?
5. **Information disclosure in errors.** Does `500 internal_error` leak a stack
   trace, a SQL string, a connection string, or the API key? Does any `4xx`
   message echo unsanitized input back to the caller? Is `SQL_ECHO` off by
   default?
6. **Denial of service via the lock.** `SELECT … FOR UPDATE` on a hot coupon
   serializes every reserve for it. Is there a statement or lock timeout? What
   happens to the connection pool under a reserve storm on one coupon?
7. **Dependency and configuration hygiene.** Pinned dependencies with known
   CVEs. Debug mode off. Secrets absent from the repo. `.env` gitignored.

Read `plan/reports/T01.md` … `T08.md` and all of `plan/deviations/` first.

You run in parallel with T09 (code review) and T11 (docs). Stay off their files.

## In scope

- Full security read of `app/**`, `migrations/**`, `seed.py`, `docker-compose.yml`,
  `.env.example`, `.gitignore`, `pyproject.toml`, and `tests/**`.
- `git log -p` / `git grep` over history for committed secrets.
- `reports/security-review.md`, findings ranked `critical` / `high` / `medium` /
  `low` / `informational`, each with file, line, an **attacker scenario**
  (who, with what access, achieves what), and a suggested mitigation.
- An explicit **threat model section** restating what is in and out of scope,
  including the accepted risks that follow from PRD decision D3 — a trusted
  `user_id` is a design decision, not a finding, but its consequence must be
  written down where an operator will see it.
- An explicit statement of what you did not review and why.

## Out of scope

- **Changing any code.** Findings only.
- Recommending end-user authentication, rate limiting, or an audit log as
  *findings* — all are explicit PRD non-goals. List them in a short
  "deferred by design" section instead, so the decision is visible without being
  relitigated as a defect.
- General code quality, duplication, and correctness — T09.
- Documentation — T11.
- Infrastructure the repo does not contain: no CI, no deployment, no cloud
  configuration exists to review.

## Files you own

`reports/security-review.md`

Do not edit anything outside this file. If a fix seems urgent, write it up as a
`critical` finding; do not apply it.

## Acceptance criteria

- [ ] The report opens with the threat model, in and out of scope.
- [ ] Every route is confirmed to enforce `X-API-Key`, individually listed.
- [ ] The key comparison is confirmed constant-time, or flagged.
- [ ] Confirmed: no default/fallback API key exists in `Config`.
- [ ] Confirmed: the API key appears in no log line, no error body, and no
      committed file; `git log -p | grep` for the key pattern was run and its
      result is stated.
- [ ] Confirmed: `.env` is gitignored and no `.env` is committed.
- [ ] Every SQL construction site is checked for string interpolation; the
      result is stated per site.
- [ ] The economic-abuse section explicitly answers: can a caller obtain a
      discount larger than the coupon allows, redeem past the limit, redeem
      twice, or confirm a reservation it did not create?
- [ ] The consequence of trusting body-supplied `user_id` is written out
      plainly, with whose responsibility it is.
- [ ] `500` responses are confirmed to leak no stack trace, SQL, or connection
      string.
- [ ] `SQL_ECHO` and Flask debug are confirmed off by default.
- [ ] Lock-contention DoS is assessed, with a statement on timeouts.
- [ ] Every finding has an attacker scenario naming access level and outcome.
- [ ] A "deferred by design" section lists the PRD non-goals so they are not
      re-raised as defects.
- [ ] `reports/security-review.md` exists and is non-empty.

## Verify

```bash
test -s reports/security-review.md && grep -qi "threat model" reports/security-review.md
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T10.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T10.json <<'JSON'
{"task":"T10","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md`, every file in
`plan/deviations/`, and `plan/reports/T01.md` … `T08.md`. The manifest alone is
stale the moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T10-<n>.md` with what the plan said, what you
did, and **why**.

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T10.md`
(a summary — the findings live in `reports/security-review.md`), *then* set the
terminal status in your state file — `done` only if `verify` exited zero.
`failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
