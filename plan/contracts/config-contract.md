# Config Contract — environment, services, tooling v2

**Status:** frozen
**Owner task:** T01
**Consumers:** T02 (alembic), T04 (fixtures + seed), T05, T06, T07, T08
**Frozen at:** 2026-08-12
**Amended at:** 2026-08-12 by the orchestrator on the user's instruction — v1's
dockerised Postgres replaced by the developer's existing local server. See
`plan/DEVIATIONS.md` / `plan/deviations/ORCH-01.md`. This is the authoritative
version; v1's port 5433 / `coupons` user / `docker compose` no longer apply.

## Environment variables

Loaded by `app/config.py` (T01) into a `Config` object. Every variable is read in
exactly one place; no task reads `os.environ` directly.

| Variable | Required | Default | Used by | Notes |
|---|---|---|---|---|
| `DATABASE_URL` | yes | — | app, alembic | `postgresql+psycopg://leander@localhost:5432/demo_db` |
| `TEST_DATABASE_URL` | tests only | — | pytest | `postgresql+psycopg://leander@localhost:5432/demo_db` — **same database**, isolated by schema |
| `DB_SCHEMA` | no | `coupon` | app, alembic | Postgres schema holding every coupon-engine object |
| `TEST_DB_SCHEMA` | no | `coupon_test` | pytest, alembic | Schema used by the test harness |
| `COUPON_API_KEY` | yes | — | `app/api/auth.py` | Compared with `hmac.compare_digest`. Startup fails if unset or empty. |
| `RESERVATION_TTL_MINUTES` | no | `15` | `app/services` | Positive integer. `expires_at = now() + this`. |
| `APP_ENV` | no | `development` | app | `development` \| `test` \| `production` |
| `LOG_LEVEL` | no | `INFO` | app | Standard logging level name |
| `SQL_ECHO` | no | `false` | `app/db.py` | `true` enables SQLAlchemy statement logging |

Missing a **required** variable is a hard startup failure with a clear message —
never a silent default. `COUPON_API_KEY` in particular must not fall back to a
development value; a service that boots with a guessable key is worse than one
that refuses to boot.

`.env.example` (T01) lists every variable above with safe local values and is
committed. `.env` is gitignored and never committed.

## Local services — the developer's existing Postgres

**There is no `docker-compose.yml` and no container.** The project runs against
the Postgres already installed on the developer's machine.

| Setting | Value |
|---|---|
| Server | PostgreSQL 16.14 (Homebrew, `postgresql@16`), already running |
| Host / port | `localhost:5432` |
| Role | `leander` — no password (local trust auth) |
| Database | `demo_db` (owner `leander`) |
| App schema | `coupon` |
| Test schema | `coupon_test` |

No task starts, stops, or installs a database server. It is a pre-existing
resource; assume it is up and fail loudly with a clear message if it is not.

### Why a schema, not a database

`demo_db` already contains an unrelated project's `public.users` and
`public.alembic_version`. Coupon-engine objects therefore live in their **own
Postgres schema** and must never touch `public`. Two consequences bind every
task:

- **Isolation is by `search_path`, not by hardcoded schema names.** The engine
  is built with `connect_args={"options": "-csearch_path=<schema>"}`. `public`
  is deliberately **excluded** from the path, so an unqualified table name can
  never resolve to the other project's tables. SQLAlchemy models declare **no**
  `schema=` and no `MetaData(schema=…)` — the same model code serves both the
  app schema and the test schema, selected purely by configuration.
- **Alembic gets its own version table per schema.** `version_table_schema` is
  set to the target schema, so `coupon.alembic_version` and
  `coupon_test.alembic_version` are independent and neither collides with the
  foreign `public.alembic_version`.

The schema is created by Alembic (`CREATE SCHEMA IF NOT EXISTS`) before the
first revision runs. `alembic downgrade base` drops the coupon-engine schema and
everything in it, which is what makes the "no orphaned enum types" criterion
achievable — enum types are schema-scoped and fall with it.

**`public` is out of bounds.** No migration, model, fixture, seed, or test may
create, alter, truncate, or drop anything in `public`. T04's per-test
`TRUNCATE` names only the two coupon-engine tables in the test schema. Wiping
the developer's existing `users` table is the specific accident this rule
exists to prevent.

## Tooling

| Concern | Choice |
|---|---|
| Python | 3.12 |
| Dependency/venv manager | `uv`, `pyproject.toml` + `uv.lock` |
| Driver | `psycopg` (v3), not `psycopg2` |
| ORM | SQLAlchemy 2.x, typed `Mapped[]` declarative style |
| Migrations | Alembic, `migrations/` at repo root, `script_location = migrations` |
| Web | Flask 3.x, blueprint-based |
| Tests | `pytest`, `pytest-cov` optional |

Every command in a task's `verify` field is run from the repo root and is
prefixed `uv run`.

## Runtime dependencies (T01 pins these in `pyproject.toml`)

`flask`, `sqlalchemy`, `psycopg[binary]`, `alembic`, `python-dotenv`.

Dev group: `pytest`.

No other dependency may be added without a logged deviation. In particular:
**no request-validation library** (marshmallow, pydantic, cerberus). T06 hand-writes
validation — the request bodies have at most three fields each, and a schema
library's error shape would have to be translated into this project's envelope
anyway.

## Repo layout

```
.
├── app/                  # see module-contract.md for ownership
├── migrations/           # alembic  (T02)
├── tests/                # pytest   (T03,T04,T05,T06,T07,T08 — one file each)
├── docs/
│   ├── dev-setup.md      # T01
│   └── api-usage.md      # T11
├── seed.py               # T04
├── pyproject.toml        # T01
├── alembic.ini           # T02
├── .env.example          # T01
├── .gitignore            # T01
└── README.md             # T11
```

Every test file is owned by exactly one task. No two tasks write the same test
file. The mapping is in each task's brief and in `manifest.json`'s `writes`.

## Amendment

This contract is frozen. A task that finds it wrong or insufficient **stops and
reports** — it does not implement a deviation and it does not edit this file.

Adding a dependency, changing a port, or renaming an environment variable
affects every sibling task. That is an `interface`-severity deviation at minimum
under `plan/PROTOCOL.md` §4: log it and stop.
