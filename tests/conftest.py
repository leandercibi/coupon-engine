"""The shared pytest database harness.

Read `plan/reports/T04.md` for the fixture reference; this docstring is the
short version.

**The database is real PostgreSQL.** There is no SQLite fallback and there must
never be one: `SELECT … FOR UPDATE`, `NUMERIC(12,2)`, and partial unique indexes
are the things most worth testing and SQLite has none of them.

**Isolation is by schema, not by database.** `demo_db` is shared with another
project that owns `public.users` and `public.alembic_version`. Every connection
this file opens has its `search_path` pinned to the test schema with `public`
excluded (`app.db.create_engine_from_config`), and the per-test `TRUNCATE` names
only the two coupon-engine tables *unqualified* so it can never resolve outside
that schema. Nothing here creates, alters, truncates, or drops anything in
`public`.

**No outer transaction.** `db_session` commits for real, and `second_session`
sits on a genuinely separate connection. A harness that wrapped each test in one
rollback-at-the-end transaction would be faster and would make T08's concurrency
tests impossible to write, because one connection cannot observe another's
uncommitted work. Cleanup is truncation instead.

**Time is injected, never slept.** `make_usage(expires_at=...)` takes any
datetime, past or future, so an already-lapsed reservation is created directly.
Nothing under `tests/` ever sleeps, and a test in `test_fixtures.py` enforces it.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from dotenv import load_dotenv
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session
from werkzeug.datastructures import Headers

from app import create_app
from app.config import Config
from app.db import create_session_factory, init_engine
from app.models import (
    Coupon,
    CouponStatus,
    CouponType,
    DiscountType,
    Usage,
    UsageStatus,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: The API key every test runs against. Fixed here rather than read from the
#: developer's ``.env`` so a test asserting 401 vs 200 does not depend on local
#: environment.
TEST_API_KEY = "test-api-key"

#: The two coupon-engine tables, in FK-safe truncation order.
TABLES = ("coupon_usage", "coupon_details")

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UNSET = object()


def utcnow() -> datetime:
    """Timezone-aware UTC now. Every timestamp in this schema is TIMESTAMPTZ."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Session-scoped: config, schema, engine
# --------------------------------------------------------------------------- #


def _resolve_test_schema(config: Config) -> str:
    """The schema this run targets: ``TEST_DB_SCHEMA`` or ``Config.test_db_schema``.

    Honouring the environment variable is what lets several agents run against
    this one server at once, each in a schema of its own. A hardcoded name would
    make that impossible.
    """
    schema = os.environ.get("TEST_DB_SCHEMA") or config.test_db_schema
    if not _IDENTIFIER.match(schema):
        raise RuntimeError(f"TEST_DB_SCHEMA must be a plain SQL identifier, got {schema!r}.")
    if schema == "public":
        raise RuntimeError(
            "Refusing to run tests in the 'public' schema: demo_db is shared with "
            "another project and public is out of bounds."
        )
    return schema


@pytest.fixture(scope="session")
def test_config() -> Config:
    """The `Config` the whole test session runs against.

    Built from the environment, then overridden so tests do not depend on local
    `.env` values: `app_env="test"` and a fixed `coupon_api_key`.
    """
    load_dotenv()
    config = Config.from_env()
    return dataclasses.replace(
        config,
        coupon_api_key=TEST_API_KEY,
        app_env="test",
    )


@pytest.fixture(scope="session")
def test_schema(test_config: Config) -> str:
    """The Postgres schema holding the test tables for this run."""
    return _resolve_test_schema(test_config)


@pytest.fixture(scope="session")
def db_engine(test_config: Config, test_schema: str) -> Iterator[Engine]:
    """The one Engine for the session, with the test schema migrated to head.

    Creating the *schema* — not the database — is Alembic's job: `migrations/env.py`
    runs `CREATE SCHEMA IF NOT EXISTS` before the version table, so pointing it at
    an absent schema is enough to build one. `alembic_version` lives inside the
    target schema, so this run's migration state never collides with the app
    schema's or with the foreign `public.alembic_version`.

    This also binds `app.db`'s module-level engine, so a Flask app under test and
    the fixtures below share one engine and one schema rather than two views of
    the database that could disagree.
    """
    url = test_config.test_database_url or test_config.database_url

    alembic_config = AlembicConfig(str(ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(ROOT / "migrations"))
    alembic_config.attributes["schema"] = test_schema
    alembic_config.attributes["url"] = url
    command.upgrade(alembic_config, "head")

    engine = init_engine(test_config, url=url, schema=test_schema)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def session_factory(db_engine: Engine):
    """`sessionmaker` bound to `db_engine`. Prefer `db_session` / `second_session`."""
    return create_session_factory(db_engine)


# --------------------------------------------------------------------------- #
# Per-test cleanup
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def clean_db(db_engine: Engine) -> None:
    """Empty both coupon-engine tables before every test.

    Truncation, not rollback: see the module docstring. The table names are
    deliberately unqualified — the connection's `search_path` is the test schema
    and excludes `public`, so this statement cannot reach another project's
    tables even if the schema were misconfigured to something unexpected.
    """
    with db_engine.begin() as connection:
        connection.execute(
            text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        )


# --------------------------------------------------------------------------- #
# Sessions — two, on separate connections
# --------------------------------------------------------------------------- #


def _pinned_session(factory) -> Session:
    """A Session that has already checked a connection out of the pool.

    Checking out eagerly is what guarantees `db_session` and `second_session` end
    up on *different* backends: a lazily-bound second session would otherwise be
    handed the same pooled connection whenever the first had not used it yet.
    """
    session = factory()
    session.connection()
    return session


@pytest.fixture
def db_session(session_factory, clean_db: None) -> Iterator[Session]:
    """The primary Session. Commits normally; not wrapped in an outer transaction."""
    session = _pinned_session(session_factory)
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def second_session(session_factory, db_session: Session) -> Iterator[Session]:
    """A second Session on a **separate connection**, for concurrency tests.

    Depends on `db_session` so the two are always checked out together and
    therefore always distinct backends. Use it to prove that a committed row
    crosses between connections and an uncommitted one does not, and to make two
    `SELECT … FOR UPDATE` statements genuinely contend.
    """
    session = _pinned_session(session_factory)
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def backend_pid(session: Session) -> int:
    """The Postgres backend PID serving `session` — proof of connection identity."""
    return session.execute(text("SELECT pg_backend_pid()")).scalar_one()


# --------------------------------------------------------------------------- #
# Factories
# --------------------------------------------------------------------------- #


@pytest.fixture
def make_coupon(db_session: Session) -> Callable[..., Coupon]:
    """Factory: `make_coupon(**overrides) -> Coupon`, committed and refreshed.

    Defaults are the ordinary happy-path coupon: `active`, `discount` /
    `percentage`, 20%, minimum order 100, cap 50, expiring a year out, usage
    limit 10, usage count 0. Any column may be overridden by keyword.

    `coupon_code` defaults to a value unique within the test (`TEST-COUPON-1`,
    `TEST-COUPON-2`, …) so calling the factory twice never trips
    `uq_coupon_code_ci`. Read it back off the returned row rather than assuming it.
    """
    counter = 0

    def _make(**overrides) -> Coupon:
        nonlocal counter
        counter += 1
        values = {
            "coupon_code": f"TEST-COUPON-{counter}",
            "coupon_type": CouponType.DISCOUNT,
            "discount_type": DiscountType.PERCENTAGE,
            "discount_value": Decimal("20.00"),
            "min_order_amount": Decimal("100.00"),
            "max_discount_amount": Decimal("50.00"),
            "coupon_expiration_date": utcnow() + timedelta(days=365),
            "coupon_usage_limit": 10,
            "coupon_usage_count": 0,
            "coupon_status": CouponStatus.ACTIVE,
        }
        values.update(overrides)
        coupon = Coupon(**values)
        db_session.add(coupon)
        db_session.commit()
        db_session.refresh(coupon)
        return coupon

    return _make


@pytest.fixture
def make_usage(db_session: Session, make_coupon) -> Callable[..., Usage]:
    """Factory: `make_usage(coupon=None, **overrides) -> Usage`, committed and refreshed.

    Defaults to a `pending` reservation on a fresh default coupon: order 200.00,
    discount 40.00, `user_id="test-user"`, expiring 15 minutes out.

    Pass `expires_at=` any datetime to control lapse directly — an already-lapsed
    pending row is `make_usage(expires_at=utcnow() - timedelta(minutes=1))`. Never
    sleep to make a reservation expire.

    One convenience, because `ck_usage_amount_set_iff_used` rejects the obvious
    shorthand: when `usage_status=UsageStatus.USED` is passed without
    `usage_amount` / `usage_date`, they are filled in from `order_amount` and
    "now" so the row satisfies the constraint. Pass them explicitly to control them.

    This factory does **not** touch `coupon_details.coupon_usage_count` — the
    counter invariant belongs to the service layer (T05). Set the count you want
    via `make_coupon(coupon_usage_count=N)`.
    """

    def _make(coupon: Coupon | None = None, **overrides) -> Usage:
        if coupon is None:
            coupon = overrides.pop("coupon_id", None) or make_coupon()
        coupon_id = coupon if not isinstance(coupon, Coupon) else coupon.coupon_id

        values = {
            "coupon_id": coupon_id,
            "user_id": "test-user",
            "order_amount": Decimal("200.00"),
            "discount_amount": Decimal("40.00"),
            "usage_status": UsageStatus.PENDING,
            "expires_at": utcnow() + timedelta(minutes=15),
        }
        values.update(overrides)

        if values["usage_status"] is UsageStatus.USED:
            values.setdefault("usage_amount", values["discount_amount"])
            values.setdefault("usage_date", utcnow())

        usage = Usage(**values)
        db_session.add(usage)
        db_session.commit()
        db_session.refresh(usage)
        return usage

    return _make


# --------------------------------------------------------------------------- #
# Named coupons — one committed row each, in the state the name claims
# --------------------------------------------------------------------------- #


@pytest.fixture
def expired_coupon(make_coupon) -> Coupon:
    """Default coupon whose `coupon_expiration_date` is a day in the past."""
    return make_coupon(
        coupon_code="EXPIRED",
        coupon_expiration_date=utcnow() - timedelta(days=1),
    )


@pytest.fixture
def inactive_coupon(make_coupon) -> Coupon:
    """Default coupon with `coupon_status=CouponStatus.INACTIVE`. Not expired."""
    return make_coupon(coupon_code="INACTIVE", coupon_status=CouponStatus.INACTIVE)


@pytest.fixture
def exhausted_coupon(make_coupon) -> Coupon:
    """Active, unexpired coupon with `coupon_usage_count == coupon_usage_limit` (10).

    No `coupon_usage` rows are created — only the denormalized counter is at the
    limit, which is what the reserve path actually reads.
    """
    return make_coupon(
        coupon_code="EXHAUSTED", coupon_usage_limit=10, coupon_usage_count=10
    )


@pytest.fixture
def unlimited_coupon(make_coupon) -> Coupon:
    """Default coupon with `coupon_usage_limit=None` — no global usage cap."""
    return make_coupon(coupon_code="UNLIMITED", coupon_usage_limit=None)


@pytest.fixture
def fixed_coupon(make_coupon) -> Coupon:
    """`discount_type=FIXED`, `discount_value=25.00`, `max_discount_amount=None`.

    The cap is dropped because capping a fixed amount is meaningless — a fixed
    coupon's discount is already its own ceiling.
    """
    return make_coupon(
        coupon_code="FIXED25",
        discount_type=DiscountType.FIXED,
        discount_value=Decimal("25.00"),
        max_discount_amount=None,
    )


@pytest.fixture
def free_shipping_coupon(make_coupon) -> Coupon:
    """`coupon_type=FREE_SHIPPING` — valid in the schema, rejected by the app.

    Exists so T06/T07 can exercise `422 unsupported_coupon_type`.
    """
    return make_coupon(coupon_code="FREESHIP", coupon_type=CouponType.FREE_SHIPPING)


@pytest.fixture
def no_minimum_coupon(make_coupon) -> Coupon:
    """Default coupon with `min_order_amount=0` — any positive order qualifies."""
    return make_coupon(coupon_code="NOMINIMUM", min_order_amount=Decimal("0.00"))


@pytest.fixture
def uncapped_coupon(make_coupon) -> Coupon:
    """Default percentage coupon with `max_discount_amount=None` — uncapped."""
    return make_coupon(coupon_code="UNCAPPED", max_discount_amount=None)


# --------------------------------------------------------------------------- #
# Flask app and client
# --------------------------------------------------------------------------- #


class ApiClient(FlaskClient):
    """Test client that sends `X-API-Key: TEST_API_KEY` on every request.

    Per-request override, on any verb::

        client.post("/coupons/validate", json={})                 # key sent
        client.post("/coupons/validate", json={}, api_key=None)   # header OMITTED
        client.post("/coupons/validate", json={}, api_key="nope") # wrong key sent

    An explicit `X-API-Key` in `headers=` always wins over both.
    """

    default_api_key: str | None = TEST_API_KEY

    def open(self, *args, **kwargs):
        api_key = kwargs.pop("api_key", _UNSET)
        if api_key is _UNSET:
            api_key = self.default_api_key
        headers = Headers(kwargs.get("headers") or {})
        if api_key is not None and "X-API-Key" not in headers:
            headers["X-API-Key"] = api_key
        kwargs["headers"] = headers
        return super().open(*args, **kwargs)


@pytest.fixture
def app(test_config: Config, db_engine: Engine) -> Flask:
    """The Flask app under test, wired to the test schema.

    `db_engine` is depended on so `app.db`'s module-level engine is already bound
    to the migrated test schema before any request runs.
    """
    try:
        flask_app = create_app(test_config)
    except ImportError as exc:  # pragma: no cover - disappears when T06 lands
        pytest.skip(f"the HTTP layer (app.api, owned by T06) is not implemented yet: {exc}")
    flask_app.config["TESTING"] = True
    flask_app.test_client_class = ApiClient
    return flask_app


@pytest.fixture
def client(app: Flask) -> Iterator[ApiClient]:
    """Test client that authenticates by default. See `ApiClient` to omit the key."""
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def anon_client(app: Flask) -> Iterator[ApiClient]:
    """Test client that sends **no** `X-API-Key` at all — for asserting 401."""
    with app.test_client() as test_client:
        test_client.default_api_key = None
        yield test_client
