"""T01 verification: config parsing, engine schema isolation, session scope.

The database tests run against the developer's pre-existing local PostgreSQL —
there is no container and nothing here starts, stops, or installs a server. If
it is unreachable the tests fail loudly with the URL they tried.

Everything these tests create lives in the test schema. Nothing touches
``public``: ``demo_db`` is shared with another project.
"""

from __future__ import annotations

import ast
import os
import pathlib
import re

import pytest
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.config import Config, ConfigError
from app.db import create_engine_from_config, create_session_factory, session_scope

# Documented in plan/contracts/config-contract.md v2. Used only when the
# environment does not say otherwise, so `pytest` works from a clean checkout.
DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://leander@localhost:5432/demo_db"
DEFAULT_TEST_SCHEMA = "coupon_test"

PROBE_TABLE = "t01_scope_probe"

MINIMAL_ENV = {
    "DATABASE_URL": "postgresql+psycopg://leander@localhost:5432/demo_db",
    "COUPON_API_KEY": "unit-test-key",
}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_defaults_for_every_optional_variable():
    config = Config.from_env(MINIMAL_ENV)

    assert config.database_url == MINIMAL_ENV["DATABASE_URL"]
    assert config.coupon_api_key == "unit-test-key"
    assert config.test_database_url is None
    assert config.db_schema == "coupon"
    assert config.test_db_schema == "coupon_test"
    assert config.reservation_ttl_minutes == 15
    assert config.app_env == "development"
    assert config.log_level == "INFO"
    assert config.sql_echo is False


def test_every_variable_can_be_overridden():
    config = Config.from_env(
        MINIMAL_ENV
        | {
            "TEST_DATABASE_URL": "postgresql+psycopg://leander@localhost:5432/demo_db",
            "DB_SCHEMA": "coupon_alt",
            "TEST_DB_SCHEMA": "coupon_test_alt",
            "RESERVATION_TTL_MINUTES": "30",
            "APP_ENV": "test",
            "LOG_LEVEL": "DEBUG",
            "SQL_ECHO": "true",
        }
    )

    assert config.test_database_url.endswith("/demo_db")
    assert config.db_schema == "coupon_alt"
    assert config.test_db_schema == "coupon_test_alt"
    assert config.reservation_ttl_minutes == 30
    assert config.app_env == "test"
    assert config.log_level == "DEBUG"
    assert config.sql_echo is True


def test_schema_defaults_survive_empty_strings():
    """An empty value is absent, not a schema named ''."""
    config = Config.from_env(MINIMAL_ENV | {"DB_SCHEMA": "", "TEST_DB_SCHEMA": "  "})

    assert config.db_schema == "coupon"
    assert config.test_db_schema == "coupon_test"


@pytest.mark.parametrize(
    ("env", "missing"),
    [
        ({"COUPON_API_KEY": "k"}, "DATABASE_URL"),
        (MINIMAL_ENV | {"DATABASE_URL": ""}, "DATABASE_URL"),
        ({"DATABASE_URL": "postgresql+psycopg://x@localhost/y"}, "COUPON_API_KEY"),
        (MINIMAL_ENV | {"COUPON_API_KEY": ""}, "COUPON_API_KEY"),
    ],
)
def test_missing_or_empty_required_variable_names_the_variable(env, missing):
    with pytest.raises(ConfigError) as excinfo:
        Config.from_env(env)

    assert missing in str(excinfo.value)


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5", ""])
def test_bad_reservation_ttl_raises(value):
    if value == "":
        # empty is "absent", which is the documented default, not an error
        assert Config.from_env(MINIMAL_ENV | {"RESERVATION_TTL_MINUTES": value}).reservation_ttl_minutes == 15
        return

    with pytest.raises(ConfigError) as excinfo:
        Config.from_env(MINIMAL_ENV | {"RESERVATION_TTL_MINUTES": value})

    assert "RESERVATION_TTL_MINUTES" in str(excinfo.value)


def test_bad_sql_echo_names_the_variable():
    with pytest.raises(ConfigError) as excinfo:
        Config.from_env(MINIMAL_ENV | {"SQL_ECHO": "perhaps"})

    assert "SQL_ECHO" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# create_app
# --------------------------------------------------------------------------- #


def _app_init_module() -> ast.Module:
    source = pathlib.Path(__file__).resolve().parents[1] / "app" / "__init__.py"
    return ast.parse(source.read_text())


def _imports_app_api(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.ImportFrom) and child.module == "app.api"
        for child in ast.walk(node)
    )


def test_register_blueprints_is_imported_inside_create_app():
    """Importing `app` must work before T06 writes app/api."""
    module = _app_init_module()
    create_app = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "create_app"
    )

    assert _imports_app_api(create_app), "create_app must import app.api in its body"
    assert not any(
        _imports_app_api(node) for node in module.body if node is not create_app
    ), "app/__init__.py must not import app.api at module level"


def test_importing_the_app_package_does_not_require_app_api():
    import app

    assert callable(app.create_app)


# --------------------------------------------------------------------------- #
# Database — engine isolation and session scope
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def db_config() -> Config:
    load_dotenv()
    schema = os.environ.get("TEST_DB_SCHEMA") or DEFAULT_TEST_SCHEMA
    assert schema != "public", "the test schema must never be public"
    assert re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", schema)
    return Config(
        database_url=os.environ.get("TEST_DATABASE_URL") or DEFAULT_TEST_DATABASE_URL,
        coupon_api_key="scaffold-test-key",
        db_schema=schema,
    )


def _autocommit(engine, *statements: str) -> None:
    with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as connection:
        for statement in statements:
            connection.execute(text(statement))


@pytest.fixture(scope="module")
def engine(db_config: Config):
    engine = create_engine_from_config(db_config)
    try:
        _autocommit(
            engine,
            f'CREATE SCHEMA IF NOT EXISTS "{db_config.db_schema}"',
            f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} (note text)",
        )
    except OperationalError as exc:  # pragma: no cover - environment failure
        pytest.fail(
            f"Cannot reach PostgreSQL at {db_config.database_url}. "
            f"This project uses the server already installed on this machine; "
            f"start it (brew services start postgresql@16) and retry. "
            f"Original error: {exc}"
        )

    yield engine

    _autocommit(engine, f"DROP TABLE IF EXISTS {PROBE_TABLE}")
    engine.dispose()


@pytest.fixture()
def sessions(engine):
    _autocommit(engine, f"TRUNCATE {PROBE_TABLE}")
    return create_session_factory(engine)


def _probe_rows(engine) -> list[str]:
    with engine.connect() as connection:
        return [row[0] for row in connection.execute(text(f"SELECT note FROM {PROBE_TABLE}"))]


def test_search_path_is_the_configured_schema_only(engine, db_config):
    with engine.connect() as connection:
        search_path = connection.execute(text("SHOW search_path")).scalar_one()
        effective = connection.execute(text("SELECT current_schemas(false)")).scalar_one()

    assert search_path == db_config.db_schema
    assert list(effective) == [db_config.db_schema]
    assert "public" not in effective, "public must never be on the search_path"


def test_unqualified_writes_land_in_the_configured_schema(engine, db_config):
    with engine.connect() as connection:
        schema = connection.execute(
            text("SELECT schemaname FROM pg_tables WHERE tablename = :t"),
            {"t": PROBE_TABLE},
        ).scalar_one()

    assert schema == db_config.db_schema


def test_session_scope_commits_on_clean_exit(engine, sessions):
    with session_scope(sessions) as session:
        session.execute(text(f"INSERT INTO {PROBE_TABLE} (note) VALUES ('committed')"))

    assert _probe_rows(engine) == ["committed"]


def test_session_scope_rolls_back_on_exception(engine, sessions):
    with pytest.raises(RuntimeError, match="boom"):
        with session_scope(sessions) as session:
            session.execute(text(f"INSERT INTO {PROBE_TABLE} (note) VALUES ('doomed')"))
            raise RuntimeError("boom")

    assert _probe_rows(engine) == []
