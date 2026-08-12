"""T02 verification: the migration produces exactly the data-model contract.

Everything here runs against the developer's pre-existing local PostgreSQL, in a
schema of this test file's own (``coupon_test_t02`` by default). The schema is
built by running the real Alembic migration — never ``metadata.create_all()`` —
because what is under test is the migration, not the models' opinion of itself.

``public`` is never read, written, or dropped: ``demo_db`` is shared with
another project. The engine's ``search_path`` excludes it, and
``test_public_schema_is_untouched`` asserts so.
"""

from __future__ import annotations

import os
import pathlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.config import Config
from app.db import create_engine_from_config, create_session_factory
from app.models import (
    Coupon,
    CouponStatus,
    CouponType,
    DiscountType,
    Usage,
    UsageStatus,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Documented in plan/contracts/config-contract.md v2, so pytest works from a
# clean checkout.
DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://leander@localhost:5432/demo_db"

# A schema of T02's own, so a throwaway upgrade/downgrade cycle can never
# disturb the application schema or another task's test schema.
SCHEMA = os.environ.get("T02_TEST_SCHEMA") or "coupon_test_t02"
CYCLE_SCHEMA = f"{SCHEMA}_cycle"

TABLES = ("coupon_details", "coupon_usage")
ENUM_TYPES = {
    "coupon_type_enum": ["discount", "free_shipping", "cashback"],
    "discount_type_enum": ["percentage", "fixed"],
    "coupon_status_enum": ["active", "inactive"],
    "usage_status_enum": ["pending", "used", "cancelled", "expired"],
}
CHECK_CONSTRAINTS = {
    "coupon_details": {
        "ck_discount_value_positive",
        "ck_percentage_ceiling",
        "ck_min_order_non_negative",
        "ck_max_discount_positive",
        "ck_usage_limit_positive",
        "ck_usage_count_non_negative",
    },
    "coupon_usage": {
        "ck_user_id_non_empty",
        "ck_order_amount_positive",
        "ck_discount_non_negative",
        "ck_discount_within_order",
        "ck_usage_amount_set_iff_used",
    },
}


def _database_url() -> str:
    load_dotenv()
    return os.environ.get("TEST_DATABASE_URL") or DEFAULT_TEST_DATABASE_URL


def _alembic_config(schema: str) -> AlembicConfig:
    """An Alembic config targeting ``schema``, the way T04 should build one."""
    config = AlembicConfig(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["schema"] = schema
    config.attributes["url"] = _database_url()
    return config


def _engine_for(schema: str):
    return create_engine_from_config(
        Config(database_url=_database_url(), coupon_api_key="t02-test-key"),
        schema=schema,
    )


# --------------------------------------------------------------------------- #
# Introspection helpers — all scoped to one schema by name, never to public
# --------------------------------------------------------------------------- #


def _tables(engine, schema: str) -> set[str]:
    with engine.connect() as connection:
        return {
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = :s"),
                {"s": schema},
            )
        }


def _enum_labels(engine, schema: str) -> dict[str, list[str]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT t.typname, e.enumlabel
                FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                JOIN pg_enum e ON e.enumtypid = t.oid
                WHERE n.nspname = :s AND t.typtype = 'e'
                ORDER BY t.typname, e.enumsortorder
                """
            ),
            {"s": schema},
        )
        labels: dict[str, list[str]] = {}
        for type_name, label in rows:
            labels.setdefault(type_name, []).append(label)
        return labels


def _indexes(engine, schema: str) -> dict[str, str]:
    with engine.connect() as connection:
        return {
            row[0]: row[1]
            for row in connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s"
                ),
                {"s": schema},
            )
        }


def _constraints(engine, schema: str, table: str) -> dict[str, str]:
    with engine.connect() as connection:
        return {
            row[0]: row[1]
            for row in connection.execute(
                text(
                    """
                    SELECT c.conname, c.contype
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = :s AND t.relname = :t
                    """
                ),
                {"s": schema, "t": table},
            )
        }


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def engine():
    """A migrated schema, torn down completely afterwards."""
    assert SCHEMA != "public", "the test schema must never be public"
    command.upgrade(_alembic_config(SCHEMA), "head")

    engine = _engine_for(SCHEMA)
    yield engine
    engine.dispose()

    # Drops the schema and everything in it, including the enum types.
    command.downgrade(_alembic_config(SCHEMA), "base")


@pytest.fixture()
def session(engine):
    with engine.connect() as connection:
        connection.execute(text("TRUNCATE coupon_usage, coupon_details"))
        connection.commit()
    factory = create_session_factory(engine)
    session = factory()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def make_coupon(session, **overrides) -> Coupon:
    """Insert a valid coupon and return it, flushed so its id exists."""
    values = {
        "coupon_code": "SAVE20",
        "coupon_type": CouponType.DISCOUNT,
        "discount_type": DiscountType.PERCENTAGE,
        "discount_value": Decimal("20.00"),
        "coupon_expiration_date": _now() + timedelta(days=30),
    }
    values.update(overrides)
    coupon = Coupon(**values)
    session.add(coupon)
    session.flush()
    return coupon


def make_usage(session, coupon: Coupon, **overrides) -> Usage:
    values = {
        "coupon_id": coupon.coupon_id,
        "user_id": "user-1",
        "order_amount": Decimal("100.00"),
        "discount_amount": Decimal("20.00"),
        "expires_at": _now() + timedelta(minutes=15),
    }
    values.update(overrides)
    usage = Usage(**values)
    session.add(usage)
    session.flush()
    return usage


def _violates(constraint: str):
    """Assert the next block raises an IntegrityError naming ``constraint``."""
    return pytest.raises(IntegrityError, match=constraint)


# --------------------------------------------------------------------------- #
# The migration builds the contract
# --------------------------------------------------------------------------- #


def test_upgrade_creates_both_tables(engine):
    assert set(TABLES) <= _tables(engine, SCHEMA)


def test_upgrade_creates_all_four_enum_types_with_their_members(engine):
    assert _enum_labels(engine, SCHEMA) == ENUM_TYPES


def test_upgrade_creates_every_index(engine):
    indexes = _indexes(engine, SCHEMA)

    assert "upper(coupon_code)" in indexes["uq_coupon_code_ci"]
    assert "UNIQUE" in indexes["uq_coupon_code_ci"]

    assert "UNIQUE" in indexes["uq_coupon_user_active"]
    assert "coupon_id, user_id" in indexes["uq_coupon_user_active"]
    assert "WHERE" in indexes["uq_coupon_user_active"], "must be partial"

    assert "coupon_id, expires_at" in indexes["ix_usage_pending_expiry"]
    assert "WHERE" in indexes["ix_usage_pending_expiry"], "must be partial"


@pytest.mark.parametrize("table", TABLES)
def test_upgrade_creates_every_check_constraint(engine, table):
    named = {
        name for name, kind in _constraints(engine, SCHEMA, table).items() if kind == "c"
    }

    assert CHECK_CONSTRAINTS[table] <= named


def test_foreign_key_restricts_deletes(engine):
    with engine.connect() as connection:
        action = connection.execute(
            text(
                """
                SELECT c.confdeltype
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = :s AND t.relname = 'coupon_usage' AND c.contype = 'f'
                """
            ),
            {"s": SCHEMA},
        ).scalar_one()

    assert action == "r", "ON DELETE RESTRICT"


def test_no_money_column_is_a_float(engine):
    with engine.connect() as connection:
        types = {
            (row[0], row[1]): row[2]
            for row in connection.execute(
                text(
                    """
                    SELECT table_name, column_name, data_type
                    FROM information_schema.columns
                    WHERE table_schema = :s
                    """
                ),
                {"s": SCHEMA},
            )
        }

    assert "double precision" not in types.values()
    assert "real" not in types.values()
    assert types[("coupon_details", "discount_value")] == "numeric"
    assert types[("coupon_usage", "usage_amount")] == "numeric"


def test_downgrade_base_leaves_nothing_behind():
    """A full cycle in a schema of its own, so nothing else is at risk."""
    command.upgrade(_alembic_config(CYCLE_SCHEMA), "head")
    engine = _engine_for(CYCLE_SCHEMA)
    try:
        assert set(TABLES) <= _tables(engine, CYCLE_SCHEMA)
        assert _enum_labels(engine, CYCLE_SCHEMA) == ENUM_TYPES
    finally:
        engine.dispose()

    command.downgrade(_alembic_config(CYCLE_SCHEMA), "base")

    probe = _engine_for(SCHEMA)
    try:
        assert _tables(probe, CYCLE_SCHEMA) == set()
        assert _indexes(probe, CYCLE_SCHEMA) == {}
        assert _enum_labels(probe, CYCLE_SCHEMA) == {}, "no orphaned enum types"
        with probe.connect() as connection:
            remaining = connection.execute(
                text("SELECT count(*) FROM pg_namespace WHERE nspname = :s"),
                {"s": CYCLE_SCHEMA},
            ).scalar_one()
        assert remaining == 0
    finally:
        probe.dispose()


# --------------------------------------------------------------------------- #
# uq_coupon_user_active — partial, and load-bearing
# --------------------------------------------------------------------------- #


def test_two_pending_rows_for_the_same_user_and_coupon_collide(session):
    coupon = make_coupon(session)
    make_usage(session, coupon)

    with _violates("uq_coupon_user_active"):
        make_usage(session, coupon)


def test_a_used_row_still_blocks_a_new_pending_row(session):
    coupon = make_coupon(session)
    make_usage(
        session,
        coupon,
        usage_status=UsageStatus.USED,
        usage_amount=Decimal("20.00"),
        usage_date=_now(),
    )

    with _violates("uq_coupon_user_active"):
        make_usage(session, coupon)


def test_a_cancelled_row_does_not_block_a_new_pending_row(session):
    """The index is partial — this is what lets a released reservation return."""
    coupon = make_coupon(session)
    make_usage(session, coupon, usage_status=UsageStatus.CANCELLED)

    reserved = make_usage(session, coupon)
    session.commit()

    assert reserved.usage_status is UsageStatus.PENDING


def test_an_expired_row_does_not_block_a_new_pending_row(session):
    coupon = make_coupon(session)
    make_usage(session, coupon, usage_status=UsageStatus.EXPIRED)

    make_usage(session, coupon)
    session.commit()


def test_the_same_user_may_hold_reservations_on_different_coupons(session):
    first = make_coupon(session, coupon_code="SAVE20")
    second = make_coupon(session, coupon_code="SAVE30")

    make_usage(session, first)
    make_usage(session, second)
    session.commit()


# --------------------------------------------------------------------------- #
# uq_coupon_code_ci
# --------------------------------------------------------------------------- #


def test_coupon_codes_are_unique_case_insensitively(session):
    make_coupon(session, coupon_code="SAVE20")

    with _violates("uq_coupon_code_ci"):
        make_coupon(session, coupon_code="save20")


def test_coupon_code_keeps_its_original_casing(session):
    make_coupon(session, coupon_code="SaVe20")
    session.commit()

    assert session.query(Coupon).one().coupon_code == "SaVe20"


# --------------------------------------------------------------------------- #
# CHECK constraints
# --------------------------------------------------------------------------- #


def test_zero_discount_value_is_rejected(session):
    with _violates("ck_discount_value_positive"):
        make_coupon(session, discount_value=Decimal("0"))


def test_a_percentage_above_100_is_rejected(session):
    with _violates("ck_percentage_ceiling"):
        make_coupon(
            session,
            discount_type=DiscountType.PERCENTAGE,
            discount_value=Decimal("101"),
        )


def test_a_fixed_amount_above_100_is_allowed(session):
    """The ceiling applies to percentages only."""
    make_coupon(
        session, discount_type=DiscountType.FIXED, discount_value=Decimal("101.00")
    )
    session.commit()


def test_a_negative_minimum_order_is_rejected(session):
    with _violates("ck_min_order_non_negative"):
        make_coupon(session, min_order_amount=Decimal("-1"))


def test_a_zero_max_discount_is_rejected(session):
    with _violates("ck_max_discount_positive"):
        make_coupon(session, max_discount_amount=Decimal("0"))


def test_a_zero_usage_limit_is_rejected(session):
    with _violates("ck_usage_limit_positive"):
        make_coupon(session, coupon_usage_limit=0)


def test_a_negative_usage_count_is_rejected(session):
    with _violates("ck_usage_count_non_negative"):
        make_coupon(session, coupon_usage_count=-1)


def test_an_empty_user_id_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_user_id_non_empty"):
        make_usage(session, coupon, user_id="")


def test_a_zero_order_amount_is_rejected(session):
    coupon = make_coupon(session)

    # discount_amount is zeroed too, so ck_discount_within_order cannot fire
    # first and mask the constraint under test.
    with _violates("ck_order_amount_positive"):
        make_usage(
            session,
            coupon,
            order_amount=Decimal("0"),
            discount_amount=Decimal("0"),
        )


def test_a_negative_discount_amount_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_discount_non_negative"):
        make_usage(session, coupon, discount_amount=Decimal("-0.01"))


def test_a_discount_larger_than_the_order_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_discount_within_order"):
        make_usage(
            session,
            coupon,
            order_amount=Decimal("100.00"),
            discount_amount=Decimal("100.01"),
        )


def test_used_without_a_usage_amount_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_usage_amount_set_iff_used"):
        make_usage(
            session, coupon, usage_status=UsageStatus.USED, usage_date=_now()
        )


def test_used_without_a_usage_date_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_usage_amount_set_iff_used"):
        make_usage(
            session,
            coupon,
            usage_status=UsageStatus.USED,
            usage_amount=Decimal("20.00"),
        )


def test_pending_with_a_usage_amount_is_rejected(session):
    coupon = make_coupon(session)

    with _violates("ck_usage_amount_set_iff_used"):
        make_usage(session, coupon, usage_amount=Decimal("20.00"), usage_date=_now())


def test_used_with_both_set_is_accepted(session):
    coupon = make_coupon(session)

    make_usage(
        session,
        coupon,
        usage_status=UsageStatus.USED,
        usage_amount=Decimal("20.00"),
        usage_date=_now(),
    )
    session.commit()


# --------------------------------------------------------------------------- #
# Types, defaults, and referential integrity
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "amount", [Decimal("0.01"), Decimal("9999999999.99"), Decimal("1234567890.12")]
)
def test_money_round_trips_exactly(session, amount):
    coupon = make_coupon(session, discount_type=DiscountType.FIXED, discount_value=amount)
    session.commit()
    session.expunge_all()

    stored = session.get(Coupon, coupon.coupon_id).discount_value

    assert stored == amount
    assert isinstance(stored, Decimal)
    assert str(stored) == str(amount)


def test_server_defaults_are_applied(session):
    coupon = make_coupon(session)
    usage = make_usage(session, coupon)
    session.commit()
    session.refresh(coupon)
    session.refresh(usage)

    assert coupon.coupon_id is not None, "gen_random_uuid()"
    assert coupon.min_order_amount == Decimal("0.00")
    assert coupon.coupon_usage_count == 0
    assert coupon.coupon_status is CouponStatus.ACTIVE
    assert coupon.coupon_created_at.tzinfo is not None
    assert usage.usage_status is UsageStatus.PENDING
    assert usage.usage_created_at.tzinfo is not None
    assert usage.usage_updated_at.tzinfo is not None


def test_enum_columns_store_the_contract_labels(session):
    make_coupon(session, coupon_type=CouponType.CASHBACK)
    session.commit()

    stored = session.execute(
        text("SELECT coupon_type::text, discount_type::text FROM coupon_details")
    ).one()

    assert stored == ("cashback", "percentage")


def test_deleting_a_coupon_with_usage_rows_is_restricted(session):
    coupon = make_coupon(session)
    make_usage(session, coupon)
    session.commit()

    session.delete(coupon)
    with pytest.raises(IntegrityError, match="fk_coupon_usage_coupon_id"):
        session.flush()


def test_deleting_a_coupon_without_usage_rows_succeeds(session):
    coupon = make_coupon(session)
    session.commit()

    session.delete(coupon)
    session.commit()

    assert session.query(Coupon).count() == 0


# --------------------------------------------------------------------------- #
# The shared database
# --------------------------------------------------------------------------- #


def test_public_schema_is_untouched(engine):
    """demo_db is shared. Nothing of ours may ever appear in public."""
    with engine.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        }
        effective = connection.execute(
            text("SELECT current_schemas(false)")
        ).scalar_one()

    assert tables == {"alembic_version", "users"}
    assert "public" not in effective
