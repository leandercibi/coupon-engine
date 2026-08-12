"""Alembic environment.

Two rules govern this file, both from ``plan/deviations/ORCH-01.md``:

1. **The database URL and the target schema come from ``app.config.Config``**,
   never from ``alembic.ini`` and never hardcoded. ``demo_db`` is shared with
   another project, so the only thing keeping coupon-engine objects apart is the
   schema, and the schema is configuration.
2. **``public`` is out of bounds.** The version table is created in the target
   schema (``version_table_schema``), so ``coupon.alembic_version`` and
   ``coupon_test.alembic_version`` are independent of each other and neither
   collides with the foreign ``public.alembic_version``.

Overriding the target for one command — this is how a test harness migrates its
own schema::

    uv run alembic -x schema=coupon_test upgrade head
    uv run alembic -x schema=my_schema -x url=postgresql+psycopg://... upgrade head

or programmatically::

    cfg = alembic.config.Config("alembic.ini")
    cfg.attributes["schema"] = "coupon_test"
    alembic.command.upgrade(cfg, "head")

Otherwise the target is ``Config.db_schema`` (env var ``DB_SCHEMA``).
"""

from __future__ import annotations

import re

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import text

from app.config import Config
from app.db import create_engine_from_config
from app.models import Base

target_metadata = Base.metadata

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _resolve_target() -> tuple[Config, str, str]:
    """Return ``(config, url, schema)`` for this invocation."""
    load_dotenv()
    config = Config.from_env()

    overrides = context.get_x_argument(as_dictionary=True)
    attributes = context.config.attributes

    url = overrides.get("url") or attributes.get("url") or config.database_url
    schema = overrides.get("schema") or attributes.get("schema") or config.db_schema

    if not _IDENTIFIER.match(schema):
        raise ValueError(f"schema must be a plain SQL identifier, got {schema!r}.")
    if schema == "public":
        raise ValueError(
            "refusing to migrate into 'public': it belongs to another project "
            "in this shared database. See plan/deviations/ORCH-01.md."
        )
    return config, url, schema


def _drop_schema_if_no_revisions_remain(connection, schema: str) -> None:
    """Remove the schema once ``downgrade base`` has emptied the version table.

    Alembic's own ``alembic_version`` table would otherwise survive
    ``downgrade base``, and with it the schema. Dropping the schema is what makes
    "no tables, no indexes, no orphaned enum types" literally true — enum types
    are schema-scoped and fall with it.
    """
    remaining = connection.execute(
        text(f'SELECT count(*) FROM "{schema}".alembic_version')
    ).scalar_one()
    if remaining:
        return
    connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    connection.commit()


def run_migrations_offline() -> None:
    _, url, schema = _resolve_target()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        version_table_schema=schema,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    config, url, schema = _resolve_target()
    engine = create_engine_from_config(config, url=url, schema=schema)

    try:
        with engine.connect() as connection:
            # Must precede the version table, which lives inside this schema.
            connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            connection.commit()

            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                version_table_schema=schema,
                include_schemas=False,
            )
            with context.begin_transaction():
                context.run_migrations()

            _drop_schema_if_no_revisions_remain(connection, schema)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
