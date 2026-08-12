# T09 — Code review of the whole implementation

**Role:** reviewer
**Depends on:** T07 (e2e), T08 (concurrency)
**Contracts:** all four in `plan/contracts/` ← the review oracle

## Objective

Read every line of application code produced by T01–T08 and produce
`reports/code-review.md`: a severity-ranked, evidence-backed list of findings
covering correctness, contract conformance, duplication, error handling, and
maintainability. You change no code.

## Context

Six tasks wrote this codebase, four of them without seeing each other's work.
The failure modes that survive a green test suite in that situation are specific,
and they are what you are hunting:

- **Logic duplicated across the seam.** T06 was told repeatedly not to implement
  business rules, and T05 not to touch HTTP. Check whether an expiry check, a
  limit check, or money arithmetic leaked across.
- **Contract drift.** Diff the implementation against all four contracts field by
  field: every error `code` and `http_status`, every response field name, every
  column, constraint, and index name, every config variable. A test written
  against the code rather than the contract will not catch this.
- **Float contamination.** Any `float`, `round()`, or JSON number touching an
  amount, anywhere, including tests.
- **Transaction correctness.** Does every write path commit exactly once? Does
  every exception roll back? Is the coupon row locked *before* any usage row is
  read on every path, including `get_reservation`? Is the reservation re-read
  under the lock?
- **The counter.** Every path that mutates `coupon_usage_count` — is each one
  inside the locked transaction, and is the sweep decrementing exactly once per
  swept row?
- **Silent deviations.** Read `plan/DEVIATIONS.md` and every file in
  `plan/deviations/`, then check the code for changes that *should* have been
  logged and were not. An undocumented interface change is a finding in its own
  right.

Read `plan/reports/T01.md` through `plan/reports/T08.md` first. They tell you
what each task believes it did; your job includes checking that belief.

You run in parallel with T10 (security) and T11 (docs). Stay off their files.

## In scope

- Full read of `app/**`, `migrations/**`, `seed.py`, and `tests/**`.
- `reports/code-review.md`, findings ranked `critical` / `high` / `medium` /
  `low`, each with: file and line, what is wrong, a concrete failure scenario
  (inputs → wrong outcome), and a suggested fix. No finding without a scenario —
  "this could be cleaner" is not a finding.
- An explicit **contract conformance table**: one row per contract, stating
  conforms / drifts, with the drift enumerated.
- An explicit statement of what you did **not** review and why.

## Out of scope

- **Changing any code.** You are a reviewer. Findings go in the report; fixes
  are the user's call after reading it.
- Security-specific analysis — T10 owns that. Note anything alarming and defer
  to T10 rather than duplicating.
- Test-suite quality judgements about whether tests are *real* — mention obvious
  tautologies, but T10 and the user's `/test-review` skill cover this in depth.
- Documentation — T11.

## Files you own

`reports/code-review.md`

Do not edit anything outside this file. If a fix seems urgent, write it up as a
`critical` finding; do not apply it.

## Acceptance criteria

- [ ] Every file under `app/` has been read; the report lists them.
- [ ] The contract conformance table covers all four contracts, row by row.
- [ ] Every finding names a file and line, and states a concrete failure
      scenario with inputs.
- [ ] The report explicitly answers: is any business rule implemented in more
      than one place?
- [ ] The report explicitly answers: does any `float`, `round()`, or JSON number
      touch a money value anywhere in the repo, including tests?
- [ ] The report explicitly answers: is the coupon row locked before any usage
      row is read, on all four write/read paths?
- [ ] The report explicitly answers: does every mutation of `coupon_usage_count`
      happen inside the locked transaction?
- [ ] Every deviation file in `plan/deviations/` is cross-checked against the
      code, and any *unlogged* deviation is reported as a finding.
- [ ] The report states what was not reviewed.
- [ ] `reports/code-review.md` exists and is non-empty.

## Verify

```bash
test -s reports/code-review.md && grep -qi "contract conformance" reports/code-review.md
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T09.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T09.json <<'JSON'
{"task":"T09","status":"claimed","owner":"<run>/<role>","attempt":1,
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
specified → write `plan/deviations/T09-<n>.md` with what the plan said, what you
did, and **why**.

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T09.md`
(a summary — the findings themselves live in `reports/code-review.md`), *then*
set the terminal status in your state file — `done` only if `verify` exited zero.
`failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
