# Config Contract — environment, services, tooling v1

**Status:** frozen
**Owner task:** T01
**Consumers:** T02 (alembic), T04 (fixtures + seed), T05, T06, T07, T08
**Frozen at:** 2026-08-12

## Environment variables

Loaded by `app/config.py` (T01) into a `Config` object. Every variable is read in
exactly one place; no task reads `os.environ` directly.

| Variable | Required | Default | Used by | Notes |
|---|---|---|---|---|
| `DATABASE_URL` | yes | — | app, alembic | `postgresql+psycopg://coupons:coupons@localhost:5433/coupon_engine` |
| `TEST_DATABASE_URL` | tests only | — | pytest | `postgresql+psycopg://coupons:coupons@localhost:5433/coupon_engine_test` |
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

## Local services — `docker-compose.yml` (T01)

One service. Named `db`.

| Setting | Value |
|---|---|
| Image | `postgres:16` |
| Host port | **5433** → container 5432 |
| `POSTGRES_USER` | `coupons` |
| `POSTGRES_PASSWORD` | `coupons` |
| `POSTGRES_DB` | `coupon_engine` |
| Volume | named volume `coupon_pgdata` |
| Healthcheck | `pg_isready -U coupons` — interval 2s, retries 15 |

Port 5433 is deliberate: it avoids colliding with any Postgres already running
on the developer's 5432.

The test database `coupon_engine_test` is created by the test harness (T04)
against the same server, not by compose.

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
├── docker-compose.yml    # T01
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
