# T08 — Concurrency tests: prove the coupon cannot be oversold

**Role:** test-engineer
**Depends on:** T05 (service), T06 (http layer)
**Contracts:** `plan/contracts/data-model.md` (locking rules, counter invariant),
`plan/contracts/api-contract.md` (error codes) ← authoritative

## Objective

Prove the two headline guarantees of this system under real concurrency, using
two genuinely separate database connections: a coupon with one remaining use
cannot be redeemed twice, and a user cannot hold two active usages of the same
coupon. If `SELECT … FOR UPDATE` is missing or the partial unique index is
wrong, these tests must fail.

## Context

This is the highest-value test in the plan (PRD goals G2 and G3) and the whole
reason PRD decision D14 chose real Postgres over SQLite. Every other test would
still pass with a broken lock.

Two facts about the harness matter:

- T04's `second_session` fixture gives you a Session on a **separate
  connection**. A single-connection test cannot observe a lock; it will pass
  vacuously. Read `plan/reports/T04.md` for the exact fixture names before you
  start.
- The service does not commit — the caller owns the transaction (see
  `plan/contracts/module-contract.md`). To exercise the lock you must drive the
  transaction boundaries yourself: open both, let A reserve without committing,
  then have B attempt to reserve and observe that it **blocks** until A commits
  or rolls back.

Design the tests to be **deterministic, not timing-based**. Two shapes work:

1. **Serialized-observation.** Connection A begins, reserves (uncommitted).
   Connection B attempts to reserve in a thread with `statement_timeout` set to a
   short value; assert B blocks (times out) while A holds the lock — that alone
   proves the lock exists. Then commit A, retry B, and assert B gets
   `UsageLimitReached`.
2. **Thread barrier.** Two threads, each with its own session, synchronized on a
   `threading.Barrier` so they enter `reserve` together. Assert exactly one
   succeeds and one raises, and that the final counter equals the limit.

Prefer both: shape 1 proves the lock is *taken*, shape 2 proves the *outcome* is
correct. Neither may use `sleep` as a synchronization mechanism — a barrier or a
`statement_timeout` is deterministic; a sleep is a flaky test in waiting.

Threads sharing SQLAlchemy sessions is a classic footgun: **each thread creates
and owns its own session and engine connection.** Never pass one session across
a thread boundary.

You run in parallel with T07. You own `tests/test_concurrency.py`; T07 owns
`tests/test_e2e_*.py`. Do not touch those.

## In scope

`tests/test_concurrency.py`, covering:

- **Lock is taken.** With A holding an uncommitted reserve on a coupon, B's
  reserve on the same coupon blocks. Proven via a short `statement_timeout` on
  B's connection producing a lock-timeout error, not a successful insert.
- **No oversell, N=2.** A coupon with `coupon_usage_limit=1` and count 0; two
  different users reserve concurrently. Exactly one succeeds; the other raises
  `UsageLimitReached`. Final `coupon_usage_count == 1` and exactly one usage row
  exists.
- **No oversell, N=8.** `coupon_usage_limit=3`, eight distinct users through a
  barrier. Exactly 3 succeed, 5 raise `UsageLimitReached`, final count is 3.
- **No double-use by one user.** The *same* `user_id` reserves the same coupon
  concurrently from two connections. Exactly one succeeds; the other raises —
  either `AlreadyUsedByUser` from the check or an `IntegrityError`-derived
  failure from `uq_coupon_user_active`. Assert on the outcome (one row), and
  document in your report which path fired.
- **Different coupons do not block each other.** Two reserves on two different
  coupons proceed concurrently without serializing — proves the lock is
  row-level, not table-level.
- **Concurrent confirm and cancel of the same reservation.** Exactly one wins;
  the other raises `ReservationNotPending`. The row is never both.
- **Counter invariant after a concurrent storm.** After all of the above, assert
  `coupon_usage_count == count(usage WHERE status IN ('pending','used'))` for
  every coupon touched.

## Out of scope

- **Fixing bugs in `app/`.** You own no application code. A failure is a finding:
  log a deviation naming the task at fault and report. Do not patch
  `app/services/` — that would overwrite another task's work.
- Single-threaded behaviour, error-code coverage, and lifecycle tests — T07's.
- Load or performance testing. This is a correctness test; it does not measure
  throughput.
- Distributed locking. PRD assumption A9 is a single node.

## Files you own

`tests/test_concurrency.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] Every concurrent scenario uses **two or more distinct database
      connections**; asserted explicitly (e.g. differing backend PIDs from
      `SELECT pg_backend_pid()`).
- [ ] No `time.sleep` is used for synchronization anywhere in the file.
- [ ] The lock-is-taken test fails (does not time out) if `FOR UPDATE` is
      removed — state in your report how you satisfied yourself of this.
- [ ] `limit=1`, two concurrent users → exactly 1 success, 1
      `UsageLimitReached`, final count 1, exactly 1 usage row.
- [ ] `limit=3`, eight concurrent users → exactly 3 successes, 5
      `UsageLimitReached`, final count 3.
- [ ] Same user, two concurrent reserves → exactly one active usage row; the
      report names which mechanism rejected the loser.
- [ ] Two different coupons reserve concurrently without blocking each other.
- [ ] Concurrent confirm vs cancel → one wins, the other raises
      `ReservationNotPending`; the row's final status is exactly one of `used`
      or `cancelled`.
- [ ] The counter invariant holds for every coupon at the end of every test.
- [ ] The suite passes 5 consecutive runs with no flake
      (`for i in 1 2 3 4 5; do uv run pytest tests/test_concurrency.py -q || exit 1; done`).

## Verify

```bash
uv run pytest tests/test_concurrency.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T08.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T08.json <<'JSON'
{"task":"T08","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/T04.md`
(the fixture list, especially `second_session`), `plan/reports/T05.md`, and
`plan/reports/T06.md`. The manifest alone is stale the moment a deviation is
accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T08-<n>.md` with what the plan said, what you
did, and **why**. Descoping a scenario because it is hard to make deterministic
is a `removed` deviation and must be logged with what is now unproven — this
suite is a release gate, and a quietly dropped scenario reads as a passing
guarantee that was never tested.

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T08.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
