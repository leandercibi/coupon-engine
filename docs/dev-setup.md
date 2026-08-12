# Developer setup

Everything below is run from the repository root.

## Prerequisites

- **Python 3.12** and [`uv`](https://docs.astral.sh/uv/).
- **PostgreSQL 16, already installed and running on this machine.** There is no
  `docker-compose.yml` and nothing in this project starts, stops, or installs a
  database server — it is treated as a pre-existing resource. If it is down,
  commands fail loudly with the URL they tried.

The reference environment is Homebrew `postgresql@16` on `localhost:5432` with
a passwordless local-trust role `leander` owning the database `demo_db`.

Check the server is reachable:

```bash
psql postgresql://leander@localhost:5432/demo_db -c 'select version()'
# not running?
brew services start postgresql@16
```

## `demo_db` is a shared database — read this before running anything

`demo_db` also holds **another project's** `public.users` and
`public.alembic_version`. This project therefore keeps every object it owns in
its own Postgres schema:

| | Schema |
|---|---|
| Application | `coupon` (`DB_SCHEMA`) |
| Tests | `coupon_test` (`TEST_DB_SCHEMA`) |

`DATABASE_URL` and `TEST_DATABASE_URL` point at the *same* database; the schema
is the only isolation boundary.

Isolation is enforced in `app/db.py`: the engine is built with
`connect_args={"options": "-csearch_path=<schema>"}` and **`public` is excluded
from the search path**, so an unqualified table name cannot reach the other
project's tables. Consequently:

- No model, migration, fixture, seed, or test declares a `schema=` — the schema
  comes from configuration only.
- **Nothing in `public` may be created, altered, truncated, or dropped.**

Alembic keeps its own version table inside the target schema
(`version_table_schema`), so it never sees the foreign
`public.alembic_version`.

## Setup

```bash
# 1. Install dependencies into .venv and write uv.lock
uv sync

# 2. Configure the environment
cp .env.example .env
#    then set COUPON_API_KEY to something non-empty. The app refuses to boot
#    without it — there is deliberately no development default.

# 3. Create the schemas (the app schema is also created by the first Alembic
#    migration; the test harness creates the test schema)
psql postgresql://leander@localhost:5432/demo_db \
  -c 'CREATE SCHEMA IF NOT EXISTS coupon' \
  -c 'CREATE SCHEMA IF NOT EXISTS coupon_test'

# 4. Run the tests
uv run pytest -q
```

Every project command is prefixed `uv run`.

## Environment variables

All of them live in `.env.example`; `app/config.py` is the only module that
reads the environment.

| Variable | Required | Default |
|---|---|---|
| `DATABASE_URL` | yes | — |
| `COUPON_API_KEY` | yes | — |
| `TEST_DATABASE_URL` | tests only | — |
| `DB_SCHEMA` | no | `coupon` |
| `TEST_DB_SCHEMA` | no | `coupon_test` |
| `RESERVATION_TTL_MINUTES` | no | `15` |
| `APP_ENV` | no | `development` |
| `LOG_LEVEL` | no | `INFO` |
| `SQL_ECHO` | no | `false` |

A missing or empty required variable raises `ConfigError` naming the variable.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `connection refused` on port 5432 | The server is not running — `brew services start postgresql@16`. |
| `ConfigError: COUPON_API_KEY is required…` | `.env` missing or the key is empty. |
| `no schema has been selected to create in` | The configured schema does not exist yet — create it (step 3) or run the migrations. |
