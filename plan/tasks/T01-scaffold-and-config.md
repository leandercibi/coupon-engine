# T01 — Scaffold the repo, config, and local Postgres

**Role:** executor
**Depends on:** nothing — this is the sequential head of the plan
**Contracts:** `plan/contracts/config-contract.md` ← authoritative, do not deviate
(you are also the owner of all four contracts; see "Contract ratification" below)

## Objective

Turn an empty git repository into a runnable Python project: `uv`-managed
dependencies, a Flask application factory that boots, a `Config` object that
reads every environment variable in the config contract, a SQLAlchemy engine and
session helper, and a `docker-compose.yml` that brings up Postgres on port 5433.
At the end, `uv run pytest tests/test_scaffold.py -q` passes and a developer
following `docs/dev-setup.md` can get a database running from a clean checkout.

## Context

The repository is **empty** — only `.git/` and `.claude/` exist. There are no
existing patterns to follow, so the contracts are the whole specification.

You are the head of a six-phase plan. Nine tasks build on top of what you create
here, several of them in parallel. Two things you write are load-bearing for
tasks you will never see:

1. **`create_app()` must contain the `register_blueprints` call site verbatim**
   as specified in `plan/contracts/module-contract.md`. T06 writes the function
   you are importing. It does not exist yet, so `create_app()` cannot be imported
   successfully until T06 lands — that is expected and fine. Guard it so
   `tests/test_scaffold.py` can still test `Config` and `app/db.py` in isolation:
   put the import **inside** `create_app()`, not at module top level.
2. **Anything you read from `os.environ` outside `app/config.py` is a bug.**
   Every other task reads config through the `Config` object.

## In scope

- `pyproject.toml` — Python 3.12, the exact dependency set in the config
  contract (`flask`, `sqlalchemy`, `psycopg[binary]`, `alembic`, `python-dotenv`;
  dev group `pytest`). Generate `uv.lock`.
- `app/__init__.py` — `create_app(config: Config | None = None) -> Flask`.
  Loads `.env` via `python-dotenv` when present, builds `Config`, configures
  logging at `LOG_LEVEL`, calls `register_blueprints(app)` (imported inside the
  function), and returns the app.
- `app/config.py` — a `Config` dataclass with a `from_env()` classmethod
  covering every variable in the config contract, with the documented defaults.
  Required variables missing → raise a `ConfigError` naming the variable. Empty
  string counts as missing. `RESERVATION_TTL_MINUTES` must parse to a positive
  int or raise.
- `app/db.py` — `create_engine_from_config(config)`, a `SessionLocal`
  sessionmaker factory, and a `session_scope()` context manager that commits on
  clean exit and rolls back on exception. `SQL_ECHO` wires to `echo=`.
- `docker-compose.yml` — exactly the `db` service in the config contract,
  including the healthcheck and named volume.
- `.env.example` — every variable, with working local values.
- `.gitignore` — `.env`, `__pycache__/`, `.venv/`, `.pytest_cache/`, `*.pyc`.
- `docs/dev-setup.md` — clone → `uv sync` → `docker compose up -d db` → wait for
  healthy → copy `.env.example` to `.env` → run the tests. Include the command
  to create the test database.
- `tests/test_scaffold.py` — your own verification. See acceptance criteria.
- Empty `app/domain/__init__.py`, `app/models/__init__.py`,
  `app/services/__init__.py` package markers so parallel tasks do not race to
  create them. **Leave them empty** — their contents belong to other tasks.
  Do **not** create `app/api/__init__.py`; that file is T06's and creating it
  would collide.

## Contract ratification

You own all four contracts in `plan/contracts/`. They are already written and
marked `frozen`. Your job is not to rewrite them but to **ratify** them: read all
four end to end and confirm that what you built is consistent with them —
correct port, correct variable names, correct dependency list, correct
`register_blueprints` call site.

If you find a genuine contradiction between two contracts, or a contract that is
impossible to satisfy: **stop and report.** Do not fix it silently. Every
downstream task is about to build against these documents.

## Out of scope

- Any model, migration, service, route, or business logic. All owned by others.
- `app/api/**` — T06.
- `README.md` — T11 owns it. Put developer instructions in `docs/dev-setup.md`.
- `alembic.ini` and `migrations/` — T02.
- `seed.py` and `tests/conftest.py` — T04.

## Files you own

`pyproject.toml`, `uv.lock`, `app/__init__.py`, `app/config.py`, `app/db.py`,
`app/domain/__init__.py`, `app/models/__init__.py`, `app/services/__init__.py`,
`docker-compose.yml`, `.env.example`, `.gitignore`, `docs/dev-setup.md`,
`tests/test_scaffold.py`

Do not edit anything outside this set. If the work seems to require it, stop and
report instead.

## Acceptance criteria

- [ ] `uv sync` succeeds and produces a lockfile.
- [ ] `docker compose up -d db` brings up Postgres reachable on `localhost:5433`
      with database `coupon_engine`, user `coupons`.
- [ ] `Config.from_env()` returns every documented field with the documented
      defaults when optional variables are absent.
- [ ] `Config.from_env()` raises `ConfigError` naming the variable when
      `DATABASE_URL` is absent, and again when `COUPON_API_KEY` is empty.
- [ ] `RESERVATION_TTL_MINUTES=0` and `=abc` both raise `ConfigError`.
- [ ] `session_scope()` commits on clean exit and rolls back on exception —
      proven with a real connection, not a mock.
- [ ] `create_app()` imports `register_blueprints` from `app.api` **inside** the
      function body, so importing `app` does not fail before T06 lands.
- [ ] All four contracts read and ratified; any contradiction reported.

## Verify

```bash
uv run pytest tests/test_scaffold.py -q
```

## Protocol — read `plan/PROTOCOL.md` first, it governs the rest

**1. Claim before you start.** Atomically create `plan/state/T01.json`:

```bash
mkdir -p plan/state
( set -o noclobber; cat > plan/state/T01.json <<'JSON'
{"task":"T01","status":"claimed","owner":"<run>/<role>","attempt":1,
 "claimed_at":"<now>","heartbeat_at":"<now>","lease_expires_at":"<now+30m>",
 "finished_at":null,"summary":null,"report":null,"deviations":[]}
JSON
) 2>/dev/null && echo CLAIMED || echo ALREADY_CLAIMED
```

If it prints `ALREADY_CLAIMED`, **stop** — another agent owns this task. Do not
overwrite the file.

**2. Read the current truth.** `plan/DEVIATIONS.md` plus `plan/reports/` for each
dependency. The manifest alone is stale the moment a deviation is accepted.

**3. Deviate loudly.** Adding, removing, changing, or deferring anything the plan
specified → write `plan/deviations/T01-<n>.md` with what the plan said, what you
did, and **why**. If the deviation touches an interface another task consumes, or
contradicts a frozen contract: **stop and report — do not implement it.**

**4. Finish.** Run `verify`, record its exit code, write `plan/reports/T01.md`,
*then* set the terminal status in your state file — `done` only if `verify` exited
zero. `failed` or `blocked` with an honest report beats a false `done`, which is
permanent: a `done` task is never picked up again.
