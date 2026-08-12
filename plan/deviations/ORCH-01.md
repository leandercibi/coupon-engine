---
id: ORCH-01
task: orchestrator
kind: changed
severity: contract
status: accepted
affects: [T01, T02, T04, T05, T06, T07, T08, T10, T11]
contracts: [config-v1]
---

## What the plan said

`plan/contracts/config-contract.md` v1, "Local services — `docker-compose.yml`":

> One service. Named `db`. Image `postgres:16`. Host port **5433** → container
> 5432. `POSTGRES_USER` `coupons`. `POSTGRES_DB` `coupon_engine`.
> The test database `coupon_engine_test` is created by the test harness (T04)
> against the same server, not by compose.

And T01's acceptance criterion:

> `docker compose up -d db` exposes Postgres on localhost:5433 with database
> `coupon_engine`

## What I did instead

Amended the contract to v2. The project now runs against the developer's
pre-existing local Postgres:

- `DATABASE_URL` = `postgresql+psycopg://leander@localhost:5432/demo_db`
- `TEST_DATABASE_URL` = the same URL — one database, isolated by schema
- New vars `DB_SCHEMA` (default `coupon`) and `TEST_DB_SCHEMA` (default
  `coupon_test`)
- `docker-compose.yml` is **removed from T01's write set** and is not created
- Isolation is by `search_path` (`-csearch_path=<schema>`, `public` excluded),
  not by hardcoded schema names in models
- Alembic uses `version_table_schema = <target schema>`

## Why

The user directed the project at their local Postgres under the `leander` role
rather than a container. Investigating which local database to use surfaced a
hazard the plan's author did not know about:

**`demo_db` and `test_db` both already contain another project's
`public.alembic_version` and `public.users`.** Running `alembic upgrade head`
against either as-is would find a foreign revision id in `alembic_version` and
fail to resolve it. Worse, T04's harness migrates and truncates its target
database on every test session — pointed at a shared `public`, that is a live
risk to the developer's existing data.

A dedicated schema resolves both: Alembic gets a private version table, and
excluding `public` from `search_path` makes it impossible for an unqualified
name in a model, fixture, or migration to reach the other project's tables.

`test_db` was rejected as the test target because it is owned by role `test`,
not `leander`, which would raise ownership errors on `CREATE TYPE`.

This is a `contract`-severity change, which PROTOCOL §4 forbids an executing
agent from making unilaterally. It was made by the orchestrator on explicit
human instruction, before any task had completed — which is the one path by
which a frozen contract legitimately changes. `status: accepted` accordingly.

## Files changed

`plan/contracts/config-contract.md` (v1 → v2)

## Impact on other tasks

- **T01** — no `docker-compose.yml`. `.env.example`, `app/config.py`,
  `app/db.py`, `docs/dev-setup.md` all target local Postgres. `Config` gains
  `db_schema` and `test_db_schema`. The engine sets `search_path` via
  `connect_args`. The `docker compose up -d db` acceptance criterion is void and
  replaced by "connects to the pre-existing local server".
- **T02** — Alembic `env.py` must `CREATE SCHEMA IF NOT EXISTS` and set
  `version_table_schema`. Models declare no `schema=`. `downgrade base` drops
  the coupon-engine schema. The "no orphaned enum types" criterion is now met by
  the schema drop.
- **T04** — creates the *schema* if absent, not the database. `TRUNCATE` names
  only the two coupon-engine tables. Must never touch `public`.
- **T05–T08** — no code change; they inherit the engine and fixtures. Each
  parallel task is given a distinct test schema by the orchestrator to avoid
  cross-talk (see below).
- **T10** — the threat-model section should note local trust auth and a
  passwordless superuser-owned role as a local-development posture.
- **T11** — `docs/dev-setup.md` and `README.md` describe local Postgres setup,
  never `docker compose`.

## What I did NOT do

`docker-compose.yml` is not created, so there is **no containerised database and
no one-command environment bootstrap**. A new developer must have PostgreSQL 16
installed and a `demo_db` database reachable as `leander` before anything runs.
`docs/dev-setup.md` (T01) must state this prerequisite plainly. No test asserts
the presence of a database server; a missing server surfaces as a connection
error at fixture setup.

The manifest's T01 `writes` array still lists `docker-compose.yml` and its
`acceptance` array still names `docker compose up -d db`. Per PROTOCOL §0 the
manifest is immutable and is **not** edited to match reality — this deviation
file plus the amended contract are the current truth.
