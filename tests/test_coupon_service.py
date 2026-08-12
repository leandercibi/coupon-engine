"""Service-level tests against a real database. No Flask, no HTTP.

Everything here uses T04's fixtures (see ``plan/reports/T04.md``): ``db_session``
commits for real, ``clean_db`` truncates between tests, and ``make_coupon`` /
``make_usage`` build rows. Time is always injected — there is no ``sleep``
anywhere and a lapsed reservation is made by handing a past ``expires_at`` or a
past ``now``.

The service does not commit, so each test commits where it wants durability,
exactly as T06 will.
"""

from __future__ import annotations

import inspect
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.config import Config
from app.domain.discount import CouponRules, compute_discount
from app.models import Coupon, CouponStatus, CouponType, DiscountType, Usage, UsageStatus
from app.services import coupon_service, errors
from app.services.coupon_service import (
    cancel,
    confirm,
    get_reservation,
    list_coupons,
    reserve,
)
from app.services.errors import (
    AlreadyUsedByUser,
    AmountMismatch,
    CouponError,
    CouponExpired,
    CouponInactive,
    CouponNotFound,
    OrderBelowMinimum,
    ReservationExpired,
    ReservationNotFound,
    ReservationNotPending,
    UnsupportedCouponType,
    UsageLimitReached,
)
from tests.conftest import utcnow

SERVICES_DIR = Path(__file__).resolve().parents[1] / "app" / "services"


def configured_ttl() -> timedelta:
    """The TTL the service will use. Read lazily: ``.env`` is loaded by a fixture."""
    return timedelta(minutes=Config.from_env().reservation_ttl_minutes)


def active_usage_count(session, coupon: Coupon) -> int:
    """count(usage WHERE status IN ('pending','used')) — the invariant's right side."""
    return session.execute(
        select(func.count())
        .select_from(Usage)
        .where(
            Usage.coupon_id == coupon.coupon_id,
            Usage.usage_status.in_((UsageStatus.PENDING, UsageStatus.USED)),
        )
    ).scalar_one()


def assert_counter_invariant(session, coupon: Coupon) -> None:
    session.refresh(coupon)
    assert coupon.coupon_usage_count == active_usage_count(session, coupon)


# --------------------------------------------------------------------------
# The error hierarchy
# --------------------------------------------------------------------------

ERROR_TABLE = [
    ("CouponNotFound", "coupon_not_found", 404),
    ("ReservationNotFound", "reservation_not_found", 404),
    ("CouponInactive", "coupon_inactive", 409),
    ("CouponExpired", "coupon_expired", 409),
    ("UsageLimitReached", "usage_limit_reached", 409),
    ("AlreadyUsedByUser", "already_used_by_user", 409),
    ("ReservationNotPending", "reservation_not_pending", 409),
    ("ReservationExpired", "reservation_expired", 409),
    ("AmountMismatch", "amount_mismatch", 409),
    ("OrderBelowMinimum", "order_below_minimum", 422),
    ("UnsupportedCouponType", "unsupported_coupon_type", 422),
]


@pytest.mark.parametrize(("name", "code", "http_status"), ERROR_TABLE)
def test_error_class_matches_the_contract(name, code, http_status):
    cls = getattr(errors, name)
    assert issubclass(cls, CouponError)
    assert cls.code == code
    assert cls.http_status == http_status
    instance = cls()
    assert instance.code == code
    assert instance.http_status == http_status
    assert isinstance(instance.message, str) and instance.message


def test_the_contract_lists_eleven_subclasses_and_so_do_we():
    assert len(ERROR_TABLE) == 11
    defined = {
        name
        for name, obj in vars(errors).items()
        if isinstance(obj, type) and issubclass(obj, CouponError) and obj is not CouponError
    }
    assert defined == {name for name, _, _ in ERROR_TABLE}


def test_codes_and_statuses_are_unique_per_class():
    codes = [code for _, code, _ in ERROR_TABLE]
    assert len(set(codes)) == len(codes)


def test_a_custom_message_overrides_the_default_but_not_the_code():
    err = OrderBelowMinimum("This coupon requires an order of at least 100.00.")
    assert err.message == "This coupon requires an order of at least 100.00."
    assert err.code == "order_below_minimum"
    assert str(err) == err.message


# --------------------------------------------------------------------------
# Signatures — T06 is building against these right now
# --------------------------------------------------------------------------

EXPECTED_SIGNATURES = {
    list_coupons: ["session", "code"],
    reserve: ["session", "coupon_id", "user_id", "order_amount", "now"],
    confirm: ["session", "reservation_id", "usage_amount", "now"],
    cancel: ["session", "reservation_id", "now"],
    get_reservation: ["session", "reservation_id", "now"],
}


@pytest.mark.parametrize(("func_", "names"), list(EXPECTED_SIGNATURES.items()))
def test_signature_matches_the_module_contract(func_, names):
    params = list(inspect.signature(func_).parameters.values())
    assert [p.name for p in params] == names
    assert params[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params[1:])


def test_only_list_coupons_omits_now():
    assert "now" not in inspect.signature(list_coupons).parameters
    for func_ in (reserve, confirm, cancel, get_reservation):
        assert "now" in inspect.signature(func_).parameters


def test_the_public_surface_is_exactly_five_functions():
    assert set(coupon_service.__all__) == {
        "list_coupons",
        "reserve",
        "confirm",
        "cancel",
        "get_reservation",
    }


# --------------------------------------------------------------------------
# reserve — the happy path
# --------------------------------------------------------------------------


def test_reserve_returns_a_pending_row_with_the_computed_discount(db_session, make_coupon):
    coupon = make_coupon(discount_value=Decimal("20.00"), max_discount_amount=Decimal("50.00"))
    now = utcnow()

    usage = reserve(
        db_session,
        coupon_id=coupon.coupon_id,
        user_id="u-1",
        order_amount=Decimal("250.00"),
        now=now,
    )
    db_session.commit()

    assert usage.usage_status is UsageStatus.PENDING
    assert usage.coupon_id == coupon.coupon_id
    assert usage.user_id == "u-1"
    assert usage.order_amount == Decimal("250.00")
    assert usage.discount_amount == Decimal("50.00")  # 20% of 250 capped at 50
    assert usage.usage_amount is None
    assert usage.usage_date is None
    assert isinstance(usage.usage_id, UUID)


def test_reserve_sets_expires_at_to_now_plus_the_configured_ttl(db_session, make_coupon):
    coupon = make_coupon()
    now = utcnow()

    usage = reserve(
        db_session, coupon_id=coupon.coupon_id, user_id="u-1",
        order_amount=Decimal("200.00"), now=now,
    )
    db_session.commit()

    ttl = configured_ttl()
    assert usage.expires_at == now + ttl
    assert ttl == timedelta(minutes=15)  # the documented default, not an accident


def test_reserve_increments_the_counter_by_exactly_one(db_session, make_coupon):
    coupon = make_coupon(coupon_usage_count=3)

    reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
            order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)

    assert coupon.coupon_usage_count == 4


def test_reserve_delegates_every_amount_to_compute_discount(db_session, make_coupon):
    coupon = make_coupon(
        discount_type=DiscountType.PERCENTAGE,
        discount_value=Decimal("10.00"),
        max_discount_amount=None,
        min_order_amount=Decimal("0.00"),
    )
    order = Decimal("99.99")
    expected = compute_discount(
        CouponRules(
            coupon_type=coupon.coupon_type,
            discount_type=coupon.discount_type,
            discount_value=coupon.discount_value,
            min_order_amount=coupon.min_order_amount,
            max_discount_amount=coupon.max_discount_amount,
        ),
        order,
    )

    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                    order_amount=order, now=utcnow())
    db_session.commit()

    assert usage.discount_amount == expected == Decimal("10.00")


def test_reserve_on_a_fixed_coupon(db_session, fixed_coupon):
    usage = reserve(db_session, coupon_id=fixed_coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    assert usage.discount_amount == Decimal("25.00")


def test_reserve_at_exactly_the_minimum_is_allowed(db_session, make_coupon):
    coupon = make_coupon(min_order_amount=Decimal("100.00"))
    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("100.00"), now=utcnow())
    db_session.commit()
    assert usage.usage_status is UsageStatus.PENDING


# --------------------------------------------------------------------------
# reserve — the failure paths
# --------------------------------------------------------------------------


def test_reserve_unknown_coupon(db_session):
    with pytest.raises(CouponNotFound):
        reserve(db_session, coupon_id=uuid4(), user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_reserve_inactive_coupon(db_session, inactive_coupon):
    with pytest.raises(CouponInactive):
        reserve(db_session, coupon_id=inactive_coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_reserve_expired_coupon(db_session, expired_coupon):
    with pytest.raises(CouponExpired):
        reserve(db_session, coupon_id=expired_coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_reserve_at_the_exact_expiry_instant_is_expired(db_session, make_coupon):
    expiry = utcnow()
    coupon = make_coupon(coupon_expiration_date=expiry)
    with pytest.raises(CouponExpired):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=expiry)


def test_reserve_free_shipping_coupon(db_session, free_shipping_coupon):
    with pytest.raises(UnsupportedCouponType):
        reserve(db_session, coupon_id=free_shipping_coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_reserve_cashback_coupon(db_session, make_coupon):
    coupon = make_coupon(coupon_type=CouponType.CASHBACK)
    with pytest.raises(UnsupportedCouponType):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_reserve_twice_by_the_same_user(db_session, make_coupon):
    coupon = make_coupon()
    now = utcnow()
    reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
            order_amount=Decimal("200.00"), now=now)
    db_session.commit()

    with pytest.raises(AlreadyUsedByUser):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=now)


def test_a_used_row_also_blocks_the_same_user(db_session, make_coupon, make_usage):
    coupon = make_coupon(coupon_usage_count=1)
    make_usage(coupon, user_id="u-1", usage_status=UsageStatus.USED)
    with pytest.raises(AlreadyUsedByUser):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_a_different_user_is_not_blocked(db_session, make_coupon, make_usage):
    coupon = make_coupon(coupon_usage_count=1)
    make_usage(coupon, user_id="u-1")
    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-2",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    assert usage.usage_status is UsageStatus.PENDING


def test_reserve_when_the_limit_is_reached(db_session, exhausted_coupon):
    with pytest.raises(UsageLimitReached):
        reserve(db_session, coupon_id=exhausted_coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("200.00"), now=utcnow())


def test_an_unlimited_coupon_never_reaches_a_limit(db_session, unlimited_coupon):
    unlimited_coupon.coupon_usage_count = 9999
    db_session.commit()

    usage = reserve(db_session, coupon_id=unlimited_coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()

    assert usage.usage_status is UsageStatus.PENDING
    assert unlimited_coupon.coupon_usage_limit is None


def test_reserve_below_the_minimum(db_session, make_coupon):
    coupon = make_coupon(min_order_amount=Decimal("100.00"))
    with pytest.raises(OrderBelowMinimum):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("99.99"), now=utcnow())


def test_a_zero_minimum_accepts_the_smallest_order(db_session, no_minimum_coupon):
    usage = reserve(db_session, coupon_id=no_minimum_coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("0.01"), now=utcnow())
    db_session.commit()
    assert usage.order_amount == Decimal("0.01")


def test_a_failed_reserve_leaves_the_counter_alone(db_session, make_coupon):
    coupon = make_coupon(min_order_amount=Decimal("100.00"), coupon_usage_count=2)
    with pytest.raises(OrderBelowMinimum):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())
    db_session.rollback()
    db_session.refresh(coupon)
    assert coupon.coupon_usage_count == 2


# --------------------------------------------------------------------------
# reserve — check ordering, peeled off one condition at a time
# --------------------------------------------------------------------------


def _peelable(make_coupon, make_usage, **overrides) -> Coupon:
    """A coupon violating several conditions at once, plus a usage row for u-1."""
    coupon = make_coupon(coupon_usage_count=1, **overrides)
    make_usage(coupon, user_id="u-1")
    return coupon


def test_inactive_wins_over_expired_and_already_used(db_session, make_coupon, make_usage):
    coupon = _peelable(
        make_coupon, make_usage,
        coupon_status=CouponStatus.INACTIVE,
        coupon_expiration_date=utcnow() - timedelta(days=1),
        coupon_type=CouponType.FREE_SHIPPING,
    )
    with pytest.raises(CouponInactive):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())


def test_expired_wins_once_inactive_is_removed(db_session, make_coupon, make_usage):
    coupon = _peelable(
        make_coupon, make_usage,
        coupon_expiration_date=utcnow() - timedelta(days=1),
        coupon_type=CouponType.FREE_SHIPPING,
    )
    with pytest.raises(CouponExpired):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())


def test_unsupported_type_wins_once_expiry_is_removed(db_session, make_coupon, make_usage):
    coupon = _peelable(make_coupon, make_usage, coupon_type=CouponType.FREE_SHIPPING)
    with pytest.raises(UnsupportedCouponType):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())


def test_already_used_wins_once_the_type_is_supported(db_session, make_coupon, make_usage):
    coupon = _peelable(make_coupon, make_usage, coupon_usage_limit=1)
    with pytest.raises(AlreadyUsedByUser):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())


def test_limit_wins_over_the_minimum(db_session, make_coupon):
    coupon = make_coupon(
        coupon_usage_limit=1, coupon_usage_count=1, min_order_amount=Decimal("100.00")
    )
    with pytest.raises(UsageLimitReached):
        reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                order_amount=Decimal("1.00"), now=utcnow())


def test_a_missing_coupon_wins_over_everything(db_session):
    with pytest.raises(CouponNotFound):
        reserve(db_session, coupon_id=uuid4(), user_id="", order_amount=Decimal("-5"),
                now=utcnow())


# --------------------------------------------------------------------------
# confirm
# --------------------------------------------------------------------------


def _reserved(db_session, coupon, user_id="u-1", now=None, order=Decimal("200.00")) -> Usage:
    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id=user_id,
                    order_amount=order, now=now or utcnow())
    db_session.commit()
    return usage


def test_confirm_with_the_matching_amount(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    before = coupon.coupon_usage_count
    now = utcnow()

    confirmed = confirm(db_session, reservation_id=usage.usage_id,
                        usage_amount=usage.discount_amount, now=now)
    db_session.commit()
    db_session.refresh(coupon)

    assert confirmed.usage_status is UsageStatus.USED
    assert confirmed.usage_amount == usage.discount_amount
    assert confirmed.usage_date == now
    assert confirmed.usage_updated_at == now
    assert coupon.coupon_usage_count == before  # confirm never moves the counter


def test_confirm_accepts_an_equal_amount_written_at_a_different_scale(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    assert usage.discount_amount == Decimal("40.00")

    confirmed = confirm(db_session, reservation_id=usage.usage_id,
                        usage_amount=Decimal("40"), now=utcnow())
    db_session.commit()
    assert confirmed.usage_status is UsageStatus.USED


def test_confirm_with_a_mismatched_amount_leaves_it_pending(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)

    with pytest.raises(AmountMismatch):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=Decimal("39.99"), now=utcnow())
    db_session.rollback()

    db_session.refresh(usage)
    db_session.refresh(coupon)
    assert usage.usage_status is UsageStatus.PENDING
    assert usage.usage_amount is None
    assert coupon.coupon_usage_count == 1


def test_confirm_can_be_retried_with_the_right_amount(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    with pytest.raises(AmountMismatch):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=Decimal("1.00"), now=utcnow())
    db_session.rollback()

    confirmed = confirm(db_session, reservation_id=usage.usage_id,
                        usage_amount=Decimal("40.00"), now=utcnow())
    db_session.commit()
    assert confirmed.usage_status is UsageStatus.USED


def test_confirm_on_a_lapsed_reservation(db_session, make_coupon):
    coupon = make_coupon()
    past = utcnow() - timedelta(hours=1)
    usage = _reserved(db_session, coupon, now=past)  # expires 45 minutes ago
    assert coupon.coupon_usage_count == 1

    with pytest.raises(ReservationExpired):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=usage.discount_amount, now=utcnow())
    db_session.commit()  # the sweep is a real transition, not a diagnostic

    db_session.refresh(usage)
    db_session.refresh(coupon)
    assert usage.usage_status is UsageStatus.EXPIRED
    assert coupon.coupon_usage_count == 0
    assert_counter_invariant(db_session, coupon)


def test_confirm_twice(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    confirm(db_session, reservation_id=usage.usage_id,
            usage_amount=usage.discount_amount, now=utcnow())
    db_session.commit()

    with pytest.raises(ReservationNotPending):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=usage.discount_amount, now=utcnow())


def test_confirm_after_cancel(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()

    with pytest.raises(ReservationNotPending):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=usage.discount_amount, now=utcnow())


def test_confirm_of_a_used_row_whose_expiry_has_passed_is_not_pending(db_session, make_coupon):
    """A redeemed row keeps its old ``expires_at``; that must not read as expired."""
    coupon = make_coupon()
    past = utcnow() - timedelta(hours=1)
    usage = _reserved(db_session, coupon, now=past)
    confirm(db_session, reservation_id=usage.usage_id,
            usage_amount=usage.discount_amount, now=past)
    db_session.commit()

    with pytest.raises(ReservationNotPending):
        confirm(db_session, reservation_id=usage.usage_id,
                usage_amount=usage.discount_amount, now=utcnow())


def test_confirm_unknown_reservation(db_session):
    with pytest.raises(ReservationNotFound):
        confirm(db_session, reservation_id=uuid4(), usage_amount=Decimal("1.00"),
                now=utcnow())


# --------------------------------------------------------------------------
# cancel
# --------------------------------------------------------------------------


def test_cancel_decrements_and_frees_the_user(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)

    cancelled = cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)

    assert cancelled.usage_status is UsageStatus.CANCELLED
    assert coupon.coupon_usage_count == 0

    again = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)
    assert again.usage_status is UsageStatus.PENDING
    assert again.usage_id != usage.usage_id
    assert coupon.coupon_usage_count == 1
    assert_counter_invariant(db_session, coupon)


def test_cancel_sets_usage_updated_at(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    now = utcnow()
    cancelled = cancel(db_session, reservation_id=usage.usage_id, now=now)
    db_session.commit()
    assert cancelled.usage_updated_at == now


def test_cancel_wins_the_race_against_expiry(db_session, make_coupon):
    """A lapsed but still pending row becomes cancelled, never expired."""
    coupon = make_coupon()
    usage = _reserved(db_session, coupon, now=utcnow() - timedelta(hours=1))

    cancelled = cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)

    assert cancelled.usage_status is UsageStatus.CANCELLED
    assert coupon.coupon_usage_count == 0  # decremented once, not twice
    assert_counter_invariant(db_session, coupon)


def test_cancel_does_not_stop_the_sweep_of_other_rows(db_session, make_coupon):
    coupon = make_coupon(min_order_amount=Decimal("0.00"))
    past = utcnow() - timedelta(hours=1)
    mine = _reserved(db_session, coupon, user_id="u-1", now=past)
    theirs = _reserved(db_session, coupon, user_id="u-2", now=past)
    assert coupon.coupon_usage_count == 2

    cancel(db_session, reservation_id=mine.usage_id, now=utcnow())
    db_session.commit()

    db_session.refresh(mine)
    db_session.refresh(theirs)
    db_session.refresh(coupon)
    assert mine.usage_status is UsageStatus.CANCELLED
    assert theirs.usage_status is UsageStatus.EXPIRED
    assert coupon.coupon_usage_count == 0
    assert_counter_invariant(db_session, coupon)


def test_cancel_twice(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()

    with pytest.raises(ReservationNotPending):
        cancel(db_session, reservation_id=usage.usage_id, now=utcnow())


def test_cancel_after_confirm(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    confirm(db_session, reservation_id=usage.usage_id,
            usage_amount=usage.discount_amount, now=utcnow())
    db_session.commit()

    with pytest.raises(ReservationNotPending):
        cancel(db_session, reservation_id=usage.usage_id, now=utcnow())


def test_cancel_unknown_reservation(db_session):
    with pytest.raises(ReservationNotFound):
        cancel(db_session, reservation_id=uuid4(), now=utcnow())


def test_the_counter_never_goes_below_zero(db_session, make_coupon, make_usage):
    """The counter is not a database constraint, so a drifted row must not go negative."""
    coupon = make_coupon(coupon_usage_count=0)
    usage = make_usage(coupon)  # make_usage deliberately does not touch the counter

    cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)
    assert coupon.coupon_usage_count == 0


# --------------------------------------------------------------------------
# get_reservation
# --------------------------------------------------------------------------


def test_get_reservation_returns_the_row(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    found = get_reservation(db_session, reservation_id=usage.usage_id, now=utcnow())
    assert found.usage_id == usage.usage_id
    assert found.usage_status is UsageStatus.PENDING


def test_get_reservation_expires_a_lapsed_row_once(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon, now=utcnow() - timedelta(hours=1))
    assert coupon.coupon_usage_count == 1

    first = get_reservation(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)
    assert first.usage_status is UsageStatus.EXPIRED
    assert coupon.coupon_usage_count == 0

    second = get_reservation(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)
    assert second.usage_status is UsageStatus.EXPIRED
    assert coupon.coupon_usage_count == 0  # not decremented twice
    assert_counter_invariant(db_session, coupon)


def test_get_reservation_leaves_a_live_reservation_alone(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    get_reservation(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)
    assert usage.usage_status is UsageStatus.PENDING
    assert coupon.coupon_usage_count == 1


def test_get_reservation_unknown(db_session):
    with pytest.raises(ReservationNotFound):
        get_reservation(db_session, reservation_id=uuid4(), now=utcnow())


# --------------------------------------------------------------------------
# The sweep returns capacity
# --------------------------------------------------------------------------


def test_the_sweep_frees_an_exhausted_coupon(db_session, make_coupon):
    coupon = make_coupon(coupon_usage_limit=2, min_order_amount=Decimal("0.00"))
    past = utcnow() - timedelta(hours=1)
    _reserved(db_session, coupon, user_id="u-1", now=past)
    _reserved(db_session, coupon, user_id="u-2", now=past)
    db_session.refresh(coupon)
    assert coupon.coupon_usage_count == 2  # at the limit, both lapsed

    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-3",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    db_session.refresh(coupon)

    assert usage.usage_status is UsageStatus.PENDING
    assert coupon.coupon_usage_count == 1  # two swept away, one taken
    assert_counter_invariant(db_session, coupon)


def test_the_sweep_returns_the_users_own_allowance(db_session, make_coupon):
    coupon = make_coupon()
    _reserved(db_session, coupon, user_id="u-1", now=utcnow() - timedelta(hours=1))

    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()
    assert usage.usage_status is UsageStatus.PENDING


def test_the_sweep_does_not_touch_another_coupon(db_session, make_coupon):
    mine = make_coupon()
    other = make_coupon()
    lapsed = _reserved(db_session, other, user_id="u-9", now=utcnow() - timedelta(hours=1))

    reserve(db_session, coupon_id=mine.coupon_id, user_id="u-1",
            order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()

    db_session.refresh(lapsed)
    db_session.refresh(other)
    assert lapsed.usage_status is UsageStatus.PENDING
    assert other.coupon_usage_count == 1


def test_the_sweep_leaves_used_and_cancelled_rows_alone(db_session, make_coupon, make_usage):
    coupon = make_coupon(coupon_usage_count=1, min_order_amount=Decimal("0.00"))
    past = utcnow() - timedelta(hours=1)
    used = make_usage(coupon, user_id="u-1", usage_status=UsageStatus.USED, expires_at=past)
    cancelled = make_usage(coupon, user_id="u-2", usage_status=UsageStatus.CANCELLED,
                           expires_at=past)

    reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-3",
            order_amount=Decimal("200.00"), now=utcnow())
    db_session.commit()

    db_session.refresh(used)
    db_session.refresh(cancelled)
    db_session.refresh(coupon)
    assert used.usage_status is UsageStatus.USED
    assert cancelled.usage_status is UsageStatus.CANCELLED
    assert coupon.coupon_usage_count == 2
    assert_counter_invariant(db_session, coupon)


# --------------------------------------------------------------------------
# The counter invariant under a mixed sequence
# --------------------------------------------------------------------------


def test_counter_invariant_after_a_mixed_sequence(db_session, make_coupon):
    coupon = make_coupon(coupon_usage_limit=None, min_order_amount=Decimal("0.00"))
    now = utcnow()
    past = now - timedelta(hours=1)

    r1 = _reserved(db_session, coupon, user_id="u-1", now=now)              # 1
    r2 = _reserved(db_session, coupon, user_id="u-2", now=now)              # 2
    r3 = _reserved(db_session, coupon, user_id="u-3", now=past)             # 3 (lapsed)
    r4 = _reserved(db_session, coupon, user_id="u-4", now=now)              # 4

    confirm(db_session, reservation_id=r1.usage_id,                          # 5
            usage_amount=r1.discount_amount, now=now)
    db_session.commit()
    cancel(db_session, reservation_id=r2.usage_id, now=now)                  # 6
    db_session.commit()
    get_reservation(db_session, reservation_id=r3.usage_id, now=now)         # 7 (sweeps r3)
    db_session.commit()
    r5 = _reserved(db_session, coupon, user_id="u-5", now=now)               # 8
    cancel(db_session, reservation_id=r4.usage_id, now=now)                  # 9
    db_session.commit()
    r2b = _reserved(db_session, coupon, user_id="u-2", now=now)              # 10 (allowed again)

    with pytest.raises(AmountMismatch):                                      # 11
        confirm(db_session, reservation_id=r5.usage_id,
                usage_amount=Decimal("0.01"), now=now)
    db_session.rollback()

    get_reservation(db_session, reservation_id=r1.usage_id, now=now)         # 12
    db_session.commit()

    db_session.refresh(coupon)
    statuses = {
        u.usage_id: u.usage_status
        for u in db_session.execute(
            select(Usage).where(Usage.coupon_id == coupon.coupon_id)
        ).scalars()
    }
    assert statuses[r1.usage_id] is UsageStatus.USED
    assert statuses[r2.usage_id] is UsageStatus.CANCELLED
    assert statuses[r3.usage_id] is UsageStatus.EXPIRED
    assert statuses[r4.usage_id] is UsageStatus.CANCELLED
    assert statuses[r5.usage_id] is UsageStatus.PENDING
    assert statuses[r2b.usage_id] is UsageStatus.PENDING

    assert coupon.coupon_usage_count == 3
    assert_counter_invariant(db_session, coupon)


# --------------------------------------------------------------------------
# The caller owns the transaction
# --------------------------------------------------------------------------


def test_no_service_function_commits(db_session, make_coupon):
    coupon = make_coupon()
    usage = reserve(db_session, coupon_id=coupon.coupon_id, user_id="u-1",
                    order_amount=Decimal("200.00"), now=utcnow())
    usage_id = usage.usage_id

    db_session.rollback()

    db_session.refresh(coupon)
    assert coupon.coupon_usage_count == 0
    assert db_session.get(Usage, usage_id) is None


def test_a_rolled_back_cancel_leaves_the_row_pending(db_session, make_coupon):
    coupon = make_coupon()
    usage = _reserved(db_session, coupon)
    cancel(db_session, reservation_id=usage.usage_id, now=utcnow())
    db_session.rollback()

    db_session.refresh(usage)
    db_session.refresh(coupon)
    assert usage.usage_status is UsageStatus.PENDING
    assert coupon.coupon_usage_count == 1


# --------------------------------------------------------------------------
# list_coupons
# --------------------------------------------------------------------------


def test_list_coupons_returns_only_active_and_unexpired(
    db_session, make_coupon, inactive_coupon, expired_coupon
):
    live = make_coupon()
    codes = {c.coupon_code for c in list_coupons(db_session)}
    assert live.coupon_code in codes
    assert inactive_coupon.coupon_code not in codes
    assert expired_coupon.coupon_code not in codes


def test_list_coupons_is_empty_when_there_is_nothing(db_session):
    assert list_coupons(db_session) == []


def test_list_coupons_filters_by_code_case_insensitively(db_session, make_coupon):
    coupon = make_coupon(coupon_code="SaVe20")
    make_coupon(coupon_code="OTHER")

    for query in ("SaVe20", "save20", "SAVE20"):
        found = list_coupons(db_session, code=query)
        assert [c.coupon_id for c in found] == [coupon.coupon_id]

    assert list_coupons(db_session, code="nothing-like-this") == []


def test_list_coupons_orders_newest_first(db_session, make_coupon):
    now = utcnow()
    old = make_coupon(coupon_created_at=now - timedelta(days=2))
    middle = make_coupon(coupon_created_at=now - timedelta(days=1))
    newest = make_coupon(coupon_created_at=now)

    found = [c.coupon_id for c in list_coupons(db_session)]
    assert found == [newest.coupon_id, middle.coupon_id, old.coupon_id]


def test_list_coupons_breaks_ties_by_coupon_id(db_session, make_coupon):
    created = utcnow() - timedelta(days=1)
    ids = sorted(make_coupon(coupon_created_at=created).coupon_id for _ in range(3))
    assert [c.coupon_id for c in list_coupons(db_session)] == ids


def test_list_coupons_does_not_sweep(db_session, make_coupon):
    """The listing is advisory: it takes no lock and corrects no counter."""
    coupon = make_coupon()
    usage = _reserved(db_session, coupon, now=utcnow() - timedelta(hours=1))

    listed = list_coupons(db_session, code=coupon.coupon_code)
    db_session.commit()

    assert listed[0].coupon_usage_count == 1  # still counts the lapsed hold
    db_session.refresh(usage)
    assert usage.usage_status is UsageStatus.PENDING


# --------------------------------------------------------------------------
# The service knows nothing about clocks or HTTP — asserted against the source
# --------------------------------------------------------------------------


def _service_sources() -> list[Path]:
    files = sorted(SERVICES_DIR.glob("*.py"))
    assert {p.name for p in files} >= {"coupon_service.py", "errors.py"}
    return files


@pytest.mark.parametrize("needle", ["datetime.now", "utcnow"])
def test_the_service_never_reads_the_clock(needle):
    offenders = [
        f"{path.name}:{n}"
        for path in _service_sources()
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if needle in line
    ]
    assert offenders == []


@pytest.mark.parametrize("needle", ["flask", "request", "jsonify"])
def test_the_service_knows_nothing_about_http(needle):
    pattern = re.compile(needle, re.IGNORECASE)
    offenders = [
        f"{path.name}:{n}"
        for path in _service_sources()
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == []


def test_the_service_imports_no_http_or_clock_module():
    imported = set()
    for path in _service_sources():
        for line in path.read_text().splitlines():
            match = re.match(r"\s*(?:from|import)\s+([\w.]+)", line)
            if match:
                imported.add(match.group(1).split(".")[0])
    assert "flask" not in imported
    assert imported <= {
        "__future__", "datetime", "decimal", "uuid", "sqlalchemy", "app",
    }
