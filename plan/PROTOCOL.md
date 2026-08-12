# Execution protocol

Copied verbatim into every plan folder by `plan-breakdown`. Every agent that
touches this plan — orchestrator or subagent — obeys it. It exists so that
concurrent subagents, a resumed run, and a later reader all see one consistent
truth.

---

## 0. Who may write what

The single most important rule. Violating it corrupts the run.

| File | Written by | Never written by |
|---|---|---|
| `manifest.json` | nobody during execution — **immutable plan** | anyone |
| `PLAN.md` | the orchestrator only | subagents |
| `DEVIATIONS.md` | the orchestrator only (collated) | subagents |
| `state/<TASK>.json` | **only the agent holding that task's claim** | anyone else |
| `reports/<TASK>.md` | only that task's agent | anyone else |
| `deviations/<TASK>-<n>.md` | only that task's agent | anyone else |

Subagents write **only** their own three per-task files. One writer per file
means no lock, no lost update, no merge conflict. If a subagent feels the need
to edit `PLAN.md`, it is doing the orchestrator's job — stop and report instead.

`manifest.json` is the plan as *intended*. It is never edited to reflect what
happened; that is what `state/` and `DEVIATIONS.md` are for. Keeping intent and
outcome in separate files is what makes a deviation visible instead of silently
overwritten.

---

## 1. Claiming a task

A task is claimed by **atomically creating** `plan/state/<TASK>.json`. Creation
fails if the file already exists, so exactly one agent can ever win the claim —
this is the whole concurrency mechanism.

```bash
TASK=T02
mkdir -p plan/state
( set -o noclobber
  cat > "plan/state/$TASK.json" <<'JSON'
{
  "task": "T02",
  "status": "claimed",
  "owner": "<run id> / <agent role> / <pid or session id>",
  "attempt": 1,
  "claimed_at": "2026-08-12T10:04:11Z",
  "heartbeat_at": "2026-08-12T10:04:11Z",
  "lease_expires_at": "2026-08-12T10:34:11Z",
  "finished_at": null,
  "summary": null,
  "report": null,
  "deviations": []
}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

`set -o noclobber` makes `>` an `O_EXCL` create — atomic on every POSIX
filesystem. Run it in a subshell so the option does not leak.

**If it prints `ALREADY_CLAIMED`: stop. Do not start the task.** Read the file,
report who holds it, and move on. Never delete or overwrite another agent's
claim — only the orchestrator may break a lease, and only per §3.

Portable fallback where `noclobber` is unavailable: `mkdir plan/state/$TASK.lock`
is also atomic and fails if the directory exists. Create the lock first, then
write the JSON.

## 2. Holding a task

While working:

- **Heartbeat.** Every ~5 minutes, update `heartbeat_at` and push
  `lease_expires_at` out by the lease window (default 30 min). A task that stops
  heartbeating is presumed dead and becomes reclaimable.
- Keep `status: "claimed"`. You own the file; rewrite it whole each time.

On finishing, write the terminal status **last**, after the report and any
deviation files exist on disk:

```json
{
  "task": "T02",
  "status": "done",
  "owner": "…",
  "attempt": 1,
  "claimed_at": "…",
  "heartbeat_at": "…",
  "lease_expires_at": "…",
  "finished_at": "2026-08-12T10:41:02Z",
  "summary": "Booking endpoints implemented; 12 tests added.",
  "report": "plan/reports/T02.md",
  "verify_command": "uv run pytest tests/test_booking_api.py -q",
  "verify_exit_code": 0,
  "deviations": ["plan/deviations/T02-01.md"]
}
```

Terminal statuses:

| status | Meaning | Auto-retryable |
|---|---|---|
| `done` | Acceptance criteria met **and** `verify` exited zero | no — never re-run |
| `failed` | Attempted, did not succeed. Say why in the report. | yes |
| `blocked` | Cannot proceed without a human decision — contract conflict, missing credential, ambiguous requirement | **no** — needs a person |

**`done` requires that you actually ran `verify` and it exited zero.** Record
the command and its exit code. Writing `done` without running it is the failure
this field exists to catch. If `verify` fails, the status is `failed`, however
finished the work feels.

Never write `done` because you are out of budget or context. `failed` with an
honest report is worth more than a false `done` — a false `done` is permanent,
because §3 never re-runs it.

## 3. Resuming — what gets picked up again

Before dispatching anything, the orchestrator reads every `plan/state/*.json`
and applies this table. This is what makes a resumed run safe.

| State on disk | Action |
|---|---|
| no file | **Available.** Dispatch. |
| `done` | **Skip permanently.** Never re-dispatch, never re-verify by re-running the task. |
| `claimed`, lease valid | **Skip.** Another agent is live on it. |
| `claimed`, lease expired | Presumed dead. Orchestrator **only**: bump `attempt`, set `status: "failed"`, note `"lease_broken_at"`, then re-dispatch. |
| `failed`, `attempt` < max (default 2) | Re-dispatch with the previous failure appended to the brief. |
| `failed`, `attempt` >= max | **Stop.** Escalate to the user. |
| `blocked` | **Never auto-dispatch.** Surface to the user and wait. |

A phase is complete when every task in it is `done`. Any `failed` or `blocked`
task gates the next phase.

Only the orchestrator breaks a lease, and it records that it did so. A subagent
that finds an expired lease reports it and stops — two agents both deciding a
lease is stale is exactly the race this avoids.

## 4. Deviating from the plan

The plan is a hypothesis written before the code was read. Deviating is often
correct. Deviating **silently** never is — the next agent is working from
`manifest.json` and will build against something that no longer exists.

Log a deviation whenever you:

- **add** something the plan did not ask for
- **remove** or descope something the plan asked for
- **change** how something works versus what the brief described
- **defer** something to a follow-up

Not a deviation: ordinary implementation choices the brief left open. If the
brief did not specify it, choosing is your job, not a deviation.

### Severity decides whether you may continue

| severity | Meaning | What you do |
|---|---|---|
| `internal` | Effects stop at files you own. Nobody else can observe it. | Log it. **Continue.** |
| `interface` | Changes something another task reads — a signature, a shape, a filename, a config key. | Log it. **Stop.** Report and wait. |
| `contract` | Contradicts a frozen doc in `plan/contracts/`. | Log it. **Stop immediately.** Do not implement the deviation and do not edit the contract. |

An `interface` or `contract` deviation implemented unilaterally is the single
most expensive failure in a parallel run: siblings keep building against the old
shape and every one of them is wrong. Stopping costs one phase. Not stopping
costs the phase plus every downstream task.

### Write one file per deviation

`plan/deviations/<TASK>-<seq>.md`. One file per deviation, never appended to a
shared file — that is what keeps concurrent agents from clobbering each other.

```markdown
---
id: T02-01
task: T02
kind: added | removed | changed | deferred
severity: internal | interface | contract
status: proposed
affects: [T03]
contracts: [api-v1]
---

## What the plan said
Quote the brief or manifest line. Be exact.

## What I did instead
Precisely what exists now.

## Why
The reasoning. What you found that the plan's author did not know. This is the
part a future agent actually needs — "it seemed cleaner" is not a reason.

## Files changed
`app/services/booking.py`, `app/api/routes.py`

## Impact on other tasks
What T03 must now do differently. If none, say "none" — do not leave it blank.

## What I did NOT do
For `removed` / `deferred`: state plainly what is now missing, so nobody
assumes it exists. Note whether tests still cover the reduced scope, or whether
a test now asserts nothing because its subject is gone.
```

Then list the file in your state JSON's `deviations` array, and summarise it in
your report. `status` stays `proposed` — only the orchestrator sets `accepted`
or `rejected`.

## 5. Reporting

Write `plan/reports/<TASK>.md` **before** setting a terminal status:

- What changed, and which files.
- The `verify` command run, and its exit code — pasted, not summarised.
- Every deviation, with a link to its file.
- What the next phase must know.
- If `failed` or `blocked`: exactly what stopped you and what you tried. A
  truthful blocker is more useful than an invented workaround.

## 6. Reading before you start

Before beginning a task, read — in this order:

1. Your own brief, and every contract it cites.
2. `plan/DEVIATIONS.md` — the accepted deviations so far. **The plan plus the
   accepted deviations is the current truth; `manifest.json` alone is not.**
3. `plan/reports/<dep>.md` for each of your `deps`.

A task that builds against `manifest.json` while ignoring `DEVIATIONS.md` will
build against a world that no longer exists.
