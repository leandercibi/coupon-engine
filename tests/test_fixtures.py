"""T04 verification: the harness itself works.

This file tests `conftest.py`, not the product. No service and no endpoint is
exercised here — T05 owns the service, T06 the HTTP layer, T07 end-to-end, T08
concurrency. What is asserted is exactly the set of promises those four tasks
will build on: the schema exists and is migrated, truncation really runs between
tests, the two sessions are really two connections, and every named factory
really produces the row its name claims.
"""

from __future__ import annotations

import pathlib
from datetime import timedelta
from decimal import Decimal

import pytest
from flask import request
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.models import (
    Coupon,
    CouponStatus,
    CouponType,
    DiscountType,
    Usage,
    UsageStatus,
)
from tests.conftest import ApiClient, TABLES, TEST_API_KEY, backend_pid, utcnow

ROOT = pathlib.Path(__file__).resolve().parents[1]

# The two coupon-engine tables plus Alembic's bookkeeping table. Anything else in
# the test schema would mean the migration created something undocumented.
EXPECTED_TABLES = set(TABLES) | {"alembic_version"}


# --------------------------------------------------------------------------- #
# db_engine: the schema is created and migrated
# --------------------------------------------------------------------------- #


def test_db_engine_migrated_the_test_schema(db_engine: Engine, test_schema: str) -> None:
    with db_engine.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = :s"),
                {"s": test_schema},
            )
        }
    assert tables == EXPECTED_TABLES


def test_db_engine_ran_the_migration_to_head(db_engine: Engine) -> None:
    """The version table holds exactly the head revision Alembic knows about."""
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory

    alembic_config = AlembicConfig(str(ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(ROOT / "migrations"))
    head = ScriptDirectory.from_config(alembic_config).get_current_head()

    with db_engine.connect() as connection:
        stamped = {
            row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))
        }
    assert stamped == {head}


def test_search_path_pins_the_test_schema_and_excludes_public(
    db_engine: Engine, test_schema: str
) -> None:
    """The guard that makes an unqualified TRUNCATE safe."""
    with db_engine.connect() as connection:
        schemas = connection.execute(text("SELECT current_schemas(false)")).scalar_one()
    assert list(schemas) == [test_schema]
    assert "public" not in schemas


def test_public_schema_is_untouched(db_engine: Engine) -> None:
    """`demo_db` is shared. The other project's tables must still be exactly these."""
    with db_engine.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
            )
        }
    assert tables == {"alembic_version", "users"}


# --------------------------------------------------------------------------- #
# clean_db: truncation really runs between tests
# --------------------------------------------------------------------------- #

# The pair below is the acceptance criterion literally: two consecutive tests
# insert a coupon with the SAME code. `uq_coupon_code_ci` would reject the second
# if truncation had not run, so both passing is the proof.

DUPLICATE_CODE = "TRUNCATION-PROOF"


def test_truncation_between_tests_first(make_coupon) -> None:
    coupon = make_coupon(coupon_code=DUPLICATE_CODE)
    assert coupon.coupon_code == DUPLICATE_CODE


def test_truncation_between_tests_second(make_coupon, db_session: Session) -> None:
    coupon = make_coupon(coupon_code=DUPLICATE_CODE)
    assert coupon.coupon_code == DUPLICATE_CODE
    assert db_session.scalars(select(Coupon)).all() == [coupon]


def test_each_test_starts_with_both_tables_empty(db_session: Session) -> None:
    assert db_session.scalars(select(Coupon)).all() == []
    assert db_session.scalars(select(Usage)).all() == []


def test_truncation_removes_usage_rows_too(make_usage, db_session: Session) -> None:
    """A usage row exists here; `test_each_test_starts_with_both_tables_empty`
    passing alongside it is what shows the FK-restricted child table is cleared."""
    make_usage()
    assert len(db_session.scalars(select(Usage)).all()) == 1


# --------------------------------------------------------------------------- #
# db_session / second_session: two genuinely independent connections
# --------------------------------------------------------------------------- #


def test_sessions_are_on_different_connections(
    db_session: Session, second_session: Session
) -> None:
    assert backend_pid(db_session) != backend_pid(second_session)


def test_committed_row_crosses_to_the_second_session(
    db_session: Session, second_session: Session, make_coupon
) -> None:
    coupon = make_coupon(coupon_code="COMMITTED")
    # The second session may already be inside a transaction that started before
    # the commit; end it so the next statement sees the current snapshot. This is
    # ordinary READ COMMITTED behaviour, not a harness quirk.
    second_session.rollback()
    found = second_session.get(Coupon, coupon.coupon_id)
    assert found is not None
    assert found.coupon_code == "COMMITTED"


def test_uncommitted_row_does_not_cross(
    db_session: Session, second_session: Session
) -> None:
    db_session.add(
        Coupon(
            coupon_code="UNCOMMITTED",
            coupon_type=CouponType.DISCOUNT,
            discount_type=DiscountType.PERCENTAGE,
            discount_value=Decimal("10.00"),
            min_order_amount=Decimal("0.00"),
            max_discount_amount=None,
            coupon_expiration_date=utcnow() + timedelta(days=1),
            coupon_usage_limit=None,
            coupon_usage_count=0,
            coupon_status=CouponStatus.ACTIVE,
        )
    )
    db_session.flush()  # sent to the server, deliberately NOT committed

    second_session.rollback()
    assert second_session.scalars(select(Coupon)).all() == []

    # …and it is visible on its own connection, so the flush really happened.
    assert len(db_session.scalars(select(Coupon)).all()) == 1


def test_db_session_commits_for_real(db_session: Session, second_session: Session) -> None:
    """No outer transaction: a commit here is durable, not rolled back at teardown.

    Proven from the other connection, which cannot see uncommitted work.
    """
    db_session.execute(
        text(
            "INSERT INTO coupon_details (coupon_code, coupon_type, discount_type, "
            "discount_value, coupon_expiration_date) "
            "VALUES ('DURABLE', 'discount', 'fixed', 5, now() + interval '1 day')"
        )
    )
    db_session.commit()

    second_session.rollback()
    codes = second_session.execute(text("SELECT coupon_code FROM coupon_details")).scalars().all()
    assert codes == ["DURABLE"]


def test_second_session_can_take_a_row_lock_the_first_cannot(
    db_session: Session, second_session: Session, make_coupon
) -> None:
    """`FOR UPDATE` contends across the two sessions — the reason T08 needs them.

    `second_session` holds the lock; `db_session`'s `NOWAIT` acquisition must
    fail rather than silently succeed, which it would if both shared a connection.
    """
    from sqlalchemy.exc import OperationalError

    coupon = make_coupon(coupon_code="LOCKED")
    second_session.rollback()
    second_session.execute(
        text("SELECT coupon_id FROM coupon_details WHERE coupon_id = :i FOR UPDATE"),
        {"i": coupon.coupon_id},
    )

    with pytest.raises(OperationalError):
        db_session.execute(
            text(
                "SELECT coupon_id FROM coupon_details WHERE coupon_id = :i "
                "FOR UPDATE NOWAIT"
            ),
            {"i": coupon.coupon_id},
        )


# --------------------------------------------------------------------------- #
# make_coupon defaults
# --------------------------------------------------------------------------- #


def test_make_coupon_defaults(make_coupon) -> None:
    coupon = make_coupon()

    assert coupon.coupon_id is not None
    assert coupon.coupon_status is CouponStatus.ACTIVE
    assert coupon.coupon_type is CouponType.DISCOUNT
    assert coupon.discount_type is DiscountType.PERCENTAGE
    assert coupon.discount_value == Decimal("20.00")
    assert coupon.min_order_amount == Decimal("100.00")
    assert coupon.max_discount_amount == Decimal("50.00")
    assert coupon.coupon_usage_limit == 10
    assert coupon.coupon_usage_count == 0
    assert coupon.coupon_expiration_date > utcnow()
    assert coupon.coupon_created_at is not None


def test_make_coupon_default_expiry_is_about_a_year_out(make_coupon) -> None:
    coupon = make_coupon()
    assert timedelta(days=364) < coupon.coupon_expiration_date - utcnow() < timedelta(days=366)


def test_make_coupon_money_columns_are_decimal_not_float(make_coupon) -> None:
    coupon = make_coupon(discount_value=Decimal("33.33"))
    assert isinstance(coupon.discount_value, Decimal)
    assert str(coupon.discount_value) == "33.33"


def test_make_coupon_codes_are_unique_by_default(make_coupon, db_session: Session) -> None:
    """Calling the factory repeatedly must not trip `uq_coupon_code_ci`."""
    codes = {make_coupon().coupon_code for _ in range(3)}
    assert len(codes) == 3
    assert len(db_session.scalars(select(Coupon)).all()) == 3


def test_make_coupon_overrides_win(make_coupon) -> None:
    coupon = make_coupon(
        coupon_code="OVERRIDDEN",
        discount_type=DiscountType.FIXED,
        discount_value=Decimal("7.50"),
        min_order_amount=Decimal("0.00"),
        coupon_usage_limit=None,
    )
    assert coupon.coupon_code == "OVERRIDDEN"
    assert coupon.discount_type is DiscountType.FIXED
    assert coupon.discount_value == Decimal("7.50")
    assert coupon.min_order_amount == Decimal("0.00")
    assert coupon.coupon_usage_limit is None


def test_make_coupon_row_is_committed(make_coupon, second_session: Session) -> None:
    coupon = make_coupon(coupon_code="PERSISTED")
    second_session.rollback()
    assert second_session.get(Coupon, coupon.coupon_id) is not None


# --------------------------------------------------------------------------- #
# Named coupon fixtures — asserted field by field
# --------------------------------------------------------------------------- #


def test_expired_coupon(expired_coupon: Coupon) -> None:
    assert expired_coupon.coupon_expiration_date < utcnow()
    # Expired and nothing else: every other reason to reject must be absent, or a
    # test using this fixture could pass for the wrong reason.
    assert expired_coupon.coupon_status is CouponStatus.ACTIVE
    assert expired_coupon.coupon_type is CouponType.DISCOUNT
    assert expired_coupon.coupon_usage_count < expired_coupon.coupon_usage_limit


def test_inactive_coupon(inactive_coupon: Coupon) -> None:
    assert inactive_coupon.coupon_status is CouponStatus.INACTIVE
    assert inactive_coupon.coupon_expiration_date > utcnow()
    assert inactive_coupon.coupon_usage_count < inactive_coupon.coupon_usage_limit


def test_exhausted_coupon(exhausted_coupon: Coupon) -> None:
    assert exhausted_coupon.coupon_usage_limit == 10
    assert exhausted_coupon.coupon_usage_count == 10
    assert exhausted_coupon.coupon_usage_count == exhausted_coupon.coupon_usage_limit
    assert exhausted_coupon.coupon_status is CouponStatus.ACTIVE
    assert exhausted_coupon.coupon_expiration_date > utcnow()


def test_unlimited_coupon(unlimited_coupon: Coupon) -> None:
    assert unlimited_coupon.coupon_usage_limit is None
    assert unlimited_coupon.coupon_usage_count == 0
    assert unlimited_coupon.coupon_status is CouponStatus.ACTIVE
    assert unlimited_coupon.coupon_expiration_date > utcnow()


def test_fixed_coupon(fixed_coupon: Coupon) -> None:
    assert fixed_coupon.discount_type is DiscountType.FIXED
    assert fixed_coupon.discount_value == Decimal("25.00")
    assert fixed_coupon.max_discount_amount is None
    assert fixed_coupon.coupon_type is CouponType.DISCOUNT
    assert fixed_coupon.coupon_status is CouponStatus.ACTIVE
    assert fixed_coupon.coupon_expiration_date > utcnow()


def test_free_shipping_coupon(free_shipping_coupon: Coupon) -> None:
    assert free_shipping_coupon.coupon_type is CouponType.FREE_SHIPPING
    assert free_shipping_coupon.coupon_status is CouponStatus.ACTIVE
    assert free_shipping_coupon.coupon_expiration_date > utcnow()


def test_no_minimum_coupon(no_minimum_coupon: Coupon) -> None:
    assert no_minimum_coupon.min_order_amount == Decimal("0.00")
    assert no_minimum_coupon.coupon_status is CouponStatus.ACTIVE
    assert no_minimum_coupon.coupon_expiration_date > utcnow()


def test_uncapped_coupon(uncapped_coupon: Coupon) -> None:
    assert uncapped_coupon.max_discount_amount is None
    assert uncapped_coupon.discount_type is DiscountType.PERCENTAGE
    assert uncapped_coupon.discount_value == Decimal("20.00")
    assert uncapped_coupon.coupon_status is CouponStatus.ACTIVE
    assert uncapped_coupon.coupon_expiration_date > utcnow()


def test_named_fixtures_have_distinct_codes(
    expired_coupon: Coupon,
    inactive_coupon: Coupon,
    exhausted_coupon: Coupon,
    unlimited_coupon: Coupon,
    fixed_coupon: Coupon,
    free_shipping_coupon: Coupon,
    no_minimum_coupon: Coupon,
    uncapped_coupon: Coupon,
) -> None:
    """All eight can be requested by one test without colliding on `uq_coupon_code_ci`."""
    coupons = [
        expired_coupon,
        inactive_coupon,
        exhausted_coupon,
        unlimited_coupon,
        fixed_coupon,
        free_shipping_coupon,
        no_minimum_coupon,
        uncapped_coupon,
    ]
    assert len({c.coupon_code for c in coupons}) == 8
    assert len({c.coupon_id for c in coupons}) == 8


# --------------------------------------------------------------------------- #
# make_usage
# --------------------------------------------------------------------------- #


def test_make_usage_defaults(make_usage) -> None:
    usage = make_usage()

    assert usage.usage_id is not None
    assert usage.coupon_id is not None
    assert usage.user_id == "test-user"
    assert usage.order_amount == Decimal("200.00")
    assert usage.discount_amount == Decimal("40.00")
    assert usage.usage_status is UsageStatus.PENDING
    assert usage.usage_amount is None
    assert usage.usage_date is None
    assert usage.expires_at > utcnow()


def test_make_usage_creates_its_own_coupon(make_usage, db_session: Session) -> None:
    usage = make_usage()
    coupon = db_session.get(Coupon, usage.coupon_id)
    assert coupon is not None


def test_make_usage_accepts_an_explicit_coupon(make_usage, expired_coupon: Coupon) -> None:
    usage = make_usage(expired_coupon)
    assert usage.coupon_id == expired_coupon.coupon_id


def test_make_usage_past_expiry_is_pending_and_already_lapsed(make_usage) -> None:
    """The acceptance criterion: a lapsed pending row without sleeping."""
    usage = make_usage(expires_at=utcnow() - timedelta(minutes=1))
    assert usage.usage_status is UsageStatus.PENDING
    assert usage.expires_at < utcnow()


def test_make_usage_used_status_satisfies_the_iff_constraint(make_usage) -> None:
    usage = make_usage(usage_status=UsageStatus.USED)
    assert usage.usage_status is UsageStatus.USED
    assert usage.usage_amount == Decimal("40.00")
    assert usage.usage_date is not None


def test_make_usage_terminal_states(make_usage) -> None:
    for status in (UsageStatus.CANCELLED, UsageStatus.EXPIRED):
        usage = make_usage(user_id=f"user-{status.value}", usage_status=status)
        assert usage.usage_status is status
        assert usage.usage_amount is None
        assert usage.usage_date is None


def test_make_usage_does_not_touch_the_coupon_counter(
    make_usage, make_coupon, db_session: Session
) -> None:
    """Documented behaviour: the counter invariant is T05's, not the factory's."""
    coupon = make_coupon()
    make_usage(coupon)
    db_session.refresh(coupon)
    assert coupon.coupon_usage_count == 0


def test_make_usage_respects_the_partial_unique_index(make_usage, make_coupon) -> None:
    """Two `pending` rows for one (coupon, user) are rejected by the database."""
    from sqlalchemy.exc import IntegrityError

    coupon = make_coupon()
    make_usage(coupon, user_id="dup")
    with pytest.raises(IntegrityError):
        make_usage(coupon, user_id="dup")


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


@pytest.fixture
def echo_client():
    """A throwaway Flask app using `ApiClient`, echoing back the received headers.

    The real `client` fixture goes through `create_app`, which cannot be built
    until T06 lands `app.api`. `ApiClient` is T04's own code, so it is tested
    here against a stub — that keeps the header contract T06 and T07 rely on
    verified now rather than after the fact.
    """
    from flask import Flask, jsonify

    stub = Flask("t04-echo")
    stub.test_client_class = ApiClient

    @stub.route("/echo", methods=["GET", "POST"])
    def echo():
        return jsonify({"api_key": request.headers.get("X-API-Key")})

    with stub.test_client() as test_client:
        yield test_client


def test_api_client_sends_the_key_by_default(echo_client) -> None:
    assert echo_client.get("/echo").get_json() == {"api_key": TEST_API_KEY}
    assert echo_client.post("/echo").get_json() == {"api_key": TEST_API_KEY}


def test_api_client_omits_the_key_when_asked(echo_client) -> None:
    """The documented way to test 401: `api_key=None` drops the header entirely."""
    assert echo_client.get("/echo", api_key=None).get_json() == {"api_key": None}
    assert echo_client.post("/echo", api_key=None).get_json() == {"api_key": None}


def test_api_client_sends_a_wrong_key_when_asked(echo_client) -> None:
    assert echo_client.get("/echo", api_key="nope").get_json() == {"api_key": "nope"}


def test_explicit_header_beats_the_default(echo_client) -> None:
    response = echo_client.get("/echo", headers={"X-API-Key": "explicit"})
    assert response.get_json() == {"api_key": "explicit"}


def test_anon_client_class_sends_no_key(echo_client) -> None:
    echo_client.default_api_key = None
    assert echo_client.get("/echo").get_json() == {"api_key": None}


def test_real_client_fixtures_carry_the_right_defaults(client, anon_client) -> None:
    """Skips until T06 lands `app.api`; asserts the wiring the moment it does."""
    assert client.default_api_key == TEST_API_KEY
    assert anon_client.default_api_key is None


def test_test_config_uses_the_fixed_api_key(test_config) -> None:
    """`client`'s default key and the app's configured key are the same value."""
    assert test_config.coupon_api_key == TEST_API_KEY
    assert test_config.app_env == "test"


# --------------------------------------------------------------------------- #
# The suite never sleeps
# --------------------------------------------------------------------------- #


def test_no_sleeping_anywhere_in_tests() -> None:
    """Time is injected. A sleeping test is slow, flaky, and hides a design gap."""
    # Assembled at runtime so this test does not report itself.
    needles = ("time." + "sleep", "asyncio." + "sleep")
    offenders = [
        path.name
        for path in (ROOT / "tests").rglob("*.py")
        if any(needle in path.read_text() for needle in needles)
    ]
    assert offenders == []
