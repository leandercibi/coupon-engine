# Deviations log

Orchestrator-collated. Subagents write one file each into `plan/deviations/`;
only the orchestrator edits this file, folding those files in and setting each
one's `status` to `accepted` or `rejected`.

**The plan plus the accepted deviations is the current truth.**
`manifest.json` alone is stale the moment anything below is accepted. Every task
reads this file before it starts — see `plan/PROTOCOL.md` §6.

| id | task | kind | severity | status | summary |
|---|---|---|---|---|---|
| [ORCH-01](deviations/ORCH-01.md) | orchestrator | changed | contract | **accepted** | Dockerised Postgres replaced by the developer's local server. `demo_db` on `localhost:5432` as `leander`, isolated in schema `coupon` (tests: `coupon_test`). No `docker-compose.yml`. Config contract → v2. |
| [T02-01](deviations/T02-01.md) | T02 | removed | internal | **accepted** | No `CREATE EXTENSION pgcrypto`. `gen_random_uuid()` is in `pg_catalog` on PG 16, so it is unnecessary — and because extensions are per-*database*, installing it into `coupon` would let `downgrade base`'s `DROP SCHEMA CASCADE` remove it from another project sharing `demo_db`. Accepted: it strictly reduces blast radius in the shared database and no other task can observe the difference. |

## ORCH-01 — read this before writing any database code

The single change every task must absorb:

| | v1 (void) | v2 (current) |
|---|---|---|
| Server | container, `postgres:16` | pre-existing local Homebrew PG 16.14 |
| Host | `localhost:5433` | `localhost:5432` |
| Role | `coupons` / `coupons` | `leander`, no password |
| App DB | `coupon_engine` | `demo_db`, schema `coupon` |
| Test DB | `coupon_engine_test` | `demo_db`, schema `coupon_test` |
| Bootstrap | `docker compose up -d db` | none — assume the server is up |

**`demo_db` is a shared database.** It holds another project's `public.users`
and `public.alembic_version`. Coupon-engine objects live only in their own
schema; `public` is out of bounds for every migration, model, fixture, seed, and
test. Isolation is enforced by `search_path` with `public` excluded — do not
hardcode `schema=` on models. Full reasoning in
[`deviations/ORCH-01.md`](deviations/ORCH-01.md).
