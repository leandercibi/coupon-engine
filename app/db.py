"""Engine, session factory, and transaction scope.

Isolation from the rest of ``demo_db`` is done here and nowhere else: the
connection's ``search_path`` is set to the configured schema with ``public``
deliberately excluded, so an unqualified table name in a model, migration,
fixture, or test can never resolve to another project's tables.

No module in this package hardcodes a schema name — the schema always comes
from :class:`app.config.Config`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Config

__all__ = [
    "create_engine_from_config",
    "create_session_factory",
    "init_engine",
    "get_engine",
    "SessionLocal",
    "session_scope",
]

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _search_path_options(schema: str) -> str:
    """Build the libpq ``options`` string that pins the connection's search_path.

    ``public`` is intentionally absent from the path.
    """
    if not _IDENTIFIER.match(schema):
        raise ValueError(
            f"schema must be a plain SQL identifier, got {schema!r}. "
            f"It is interpolated into the connection's search_path."
        )
    return f"-csearch_path={schema}"


def create_engine_from_config(
    config: Config, *, url: str | None = None, schema: str | None = None
) -> Engine:
    """Create an Engine bound to ``url`` in ``schema``.

    ``url`` and ``schema`` default to ``config.database_url`` and
    ``config.db_schema``. The test harness passes ``config.test_database_url``
    and ``config.test_db_schema`` instead; nothing else should override them.
    """
    return create_engine(
        url or config.database_url,
        echo=config.sql_echo,
        pool_pre_ping=True,
        future=True,
        connect_args={"options": _search_path_options(schema or config.db_schema)},
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_engine(config: Config, **kwargs) -> Engine:
    """Bind the module-level engine and session factory. Returns the engine.

    ``kwargs`` are forwarded to :func:`create_engine_from_config`.
    """
    global _engine, _session_factory
    _engine = create_engine_from_config(config, **kwargs)
    _session_factory = create_session_factory(_engine)
    return _engine


def get_engine() -> Engine:
    """Return the module-level engine, building it from the environment if needed."""
    if _engine is None:
        init_engine(Config.from_env())
    assert _engine is not None
    return _engine


def SessionLocal() -> Session:  # noqa: N802 - conventional SQLAlchemy name
    """Return a new Session bound to the module-level engine."""
    get_engine()
    assert _session_factory is not None
    return _session_factory()


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session] | None = None,
) -> Iterator[Session]:
    """Yield a Session, committing on clean exit and rolling back on exception."""
    session = session_factory() if session_factory is not None else SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
