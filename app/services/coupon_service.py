"""Reserve, confirm, cancel, read, list — the business core.

Three rules govern everything below.

**Lock first, always.** Every path that can write takes
``SELECT … FOR UPDATE`` on the ``coupon_details`` row *before* reading any
usage row. For confirm / cancel / read the coupon id is not known up front, so
the order is: read the reservation unlocked only to learn its ``coupon_id`` →
lock the coupon → **re-read the reservation under the lock** → act. The re-read
is not optional; without it a concurrent writer's change is silently
overwritten. Taking the coupon lock first on every path is also what keeps two
operations on one coupon from deadlocking.

**Sweep before deciding.** Immediately after taking the lock, every ``pending``
row for that coupon whose ``expires_at`` has passed becomes ``expired`` and the
counter drops by one per swept row. Only then are the checks evaluated — which
is what returns capacity from abandoned checkouts and what makes
``coupon_usage_count`` trustworthy at decision time.

**No commit, and no clock.** The caller owns the transaction boundary (T06
commits on success and rolls back on failure). ``now`` is injected on every
function that needs it, so expiry and TTL are testable without sleeping. This
module never reads the system clock, and a test asserts that by scanning the
source.

Counter movements, in one place: reserve ``+1``; cancel ``-1``; sweep ``-1`` per
swept row; confirm ``0`` — the capacity was taken at reserve. Decrements are
floored at zero defensively; the invariant is a test assertion, not a database
constraint, and a negative count would be a silent lie rather than a loud one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.config import Config
from app.domain.discount import CouponRules, compute_discount
from app.models import Coupon, CouponStatus, CouponType, Usage, UsageStatus
from app.services.errors import (
    AlreadyUsedByUser,
    AmountMismatch,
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

__all__ = ["list_coupons", "reserve", "confirm", "cancel", "get_reservation"]

#: Statuses that hold capacity: they occupy a slot against ``coupon_usage_limit``
#: and are the two the per-user partial unique index covers.
_ACTIVE_STATUSES = (UsageStatus.PENDING, UsageStatus.USED)


def _reservation_ttl() -> timedelta:
    """How long a fresh reservation is held.

    ``RESERVATION_TTL_MINUTES`` is assigned to ``app/services`` by the config
    contract, and ``app.config`` is the only module allowed to read the
    environment — hence a :class:`Config` here rather than an ``os.environ``
    lookup. Read per call rather than cached at import so a test can change it.
    """
    return timedelta(minutes=Config.from_env().reservation_ttl_minutes)


def _rules(coupon: Coupon) -> CouponRules:
    """The calculator's view of a coupon row.

    Enum members are passed straight through: ``compute_discount`` accepts
    either a member or its label (deviation T03-01).
    """
    return CouponRules(
        coupon_type=coupon.coupon_type,
        discount_type=coupon.discount_type,
        discount_value=coupon.discount_value,
        min_order_amount=coupon.min_order_amount,
        max_discount_amount=coupon.max_discount_amount,
    )


def _fresh(stmt: Select) -> Select:
    """Force the ORM to overwrite identity-map state with what the row says now.

    Without ``populate_existing`` a ``SELECT … FOR UPDATE`` that returns an
    object already in the session leaves the *stale* Python attributes in
    place — so the lock would be taken and then a pre-lock value used, which is
    exactly the lost update the lock exists to prevent.
    """
    return stmt.execution_options(populate_existing=True)


def _lock_coupon(session: Session, coupon_id: UUID) -> Coupon:
    """Take the coupon row lock. Raises :class:`CouponNotFound` if there is none."""
    coupon = session.execute(
        _fresh(select(Coupon).where(Coupon.coupon_id == coupon_id).with_for_update())
    ).scalar_one_or_none()
    if coupon is None:
        raise CouponNotFound()
    return coupon


def _decrement(coupon: Coupon, by: int = 1) -> None:
    coupon.coupon_usage_count = max(0, coupon.coupon_usage_count - by)


def _expire_lapsed(
    session: Session,
    coupon: Coupon,
    now: datetime,
    *,
    exclude: UUID | None = None,
) -> int:
    """Expire this coupon's lapsed ``pending`` rows; return how many were swept.

    Call only while holding the coupon's row lock. ``exclude`` leaves one
    reservation alone: cancel wins the race against expiry, so the row being
    cancelled must not be swept out from under it (data-model contract, usage
    state machine).
    """
    stmt = select(Usage).where(
        Usage.coupon_id == coupon.coupon_id,
        Usage.usage_status == UsageStatus.PENDING,
        Usage.expires_at <= now,
    )
    if exclude is not None:
        stmt = stmt.where(Usage.usage_id != exclude)

    lapsed = list(session.execute(_fresh(stmt)).scalars())
    for usage in lapsed:
        usage.usage_status = UsageStatus.EXPIRED
        usage.usage_updated_at = now
    if lapsed:
        _decrement(coupon, len(lapsed))
    session.flush()
    return len(lapsed)


def _load_locked_reservation(
    session: Session,
    reservation_id: UUID,
    now: datetime,
    *,
    sweep_this_row: bool,
) -> tuple[Coupon, Usage]:
    """Lock the reservation's coupon, sweep, and re-read the reservation.

    The first read is unlocked and exists only to find ``coupon_id``; every
    decision is made from the second, taken under the lock.
    """
    coupon_id = session.execute(
        select(Usage.coupon_id).where(Usage.usage_id == reservation_id)
    ).scalar_one_or_none()
    if coupon_id is None:
        raise ReservationNotFound()

    coupon = _lock_coupon(session, coupon_id)
    _expire_lapsed(
        session, coupon, now, exclude=None if sweep_this_row else reservation_id
    )

    usage = session.execute(
        _fresh(select(Usage).where(Usage.usage_id == reservation_id))
    ).scalar_one_or_none()
    if usage is None:  # deleted between the two reads
        raise ReservationNotFound()
    return coupon, usage


def list_coupons(session: Session, *, code: str | None = None) -> list[Coupon]:
    """Active, unexpired coupons, newest first.

    Takes no lock and performs no sweep, so ``coupon_usage_count`` here may
    still count reservations that have lapsed but not yet been swept — the API
    contract calls this field advisory on this endpoint. ``now`` is SQL
    ``now()``, which is why this is the one function without a ``now``
    parameter.
    """
    stmt = select(Coupon).where(
        Coupon.coupon_status == CouponStatus.ACTIVE,
        Coupon.coupon_expiration_date > func.now(),
    )
    if code is not None:
        stmt = stmt.where(func.upper(Coupon.coupon_code) == func.upper(code))
    stmt = stmt.order_by(Coupon.coupon_created_at.desc(), Coupon.coupon_id.asc())
    return list(session.execute(stmt).scalars())


def reserve(
    session: Session,
    *,
    coupon_id: UUID,
    user_id: str,
    order_amount: Decimal,
    now: datetime,
) -> Usage:
    """Hold capacity on a coupon and quote the discount it is worth.

    Checks run in the API contract's order and the first failure wins.
    """
    coupon = _lock_coupon(session, coupon_id)  # 2. exists
    _expire_lapsed(session, coupon, now)  # 3. lock held; capacity reclaimed

    if coupon.coupon_status is not CouponStatus.ACTIVE:  # 4.
        raise CouponInactive()
    if coupon.coupon_expiration_date <= now:  # 5.
        raise CouponExpired()
    if coupon.coupon_type is not CouponType.DISCOUNT:  # 6.
        raise UnsupportedCouponType(
            f"Coupons of type {coupon.coupon_type.value!r} are not supported yet."
        )

    held_by_user = session.execute(
        select(Usage.usage_id).where(
            Usage.coupon_id == coupon.coupon_id,
            Usage.user_id == user_id,
            Usage.usage_status.in_(_ACTIVE_STATUSES),
        )
    ).first()
    if held_by_user is not None:  # 7.
        raise AlreadyUsedByUser()

    limit = coupon.coupon_usage_limit
    if limit is not None and coupon.coupon_usage_count >= limit:  # 8.
        raise UsageLimitReached()
    if order_amount < coupon.min_order_amount:  # 9.
        raise OrderBelowMinimum(
            f"This coupon requires an order of at least {coupon.min_order_amount}."
        )

    # 10. Arithmetic belongs to the domain module; none of it happens here.
    usage = Usage(
        coupon_id=coupon.coupon_id,
        user_id=user_id,
        order_amount=order_amount,
        discount_amount=compute_discount(_rules(coupon), order_amount),
        usage_status=UsageStatus.PENDING,
        expires_at=now + _reservation_ttl(),
        usage_created_at=now,
        usage_updated_at=now,
    )
    session.add(usage)
    coupon.coupon_usage_count += 1
    session.flush()
    return usage


def confirm(
    session: Session,
    *,
    reservation_id: UUID,
    usage_amount: Decimal,
    now: datetime,
) -> Usage:
    """Turn a pending hold into a redemption. The counter does not move."""
    _coupon, usage = _load_locked_reservation(
        session, reservation_id, now, sweep_this_row=True
    )

    # The sweep above has already expired this row if it had lapsed, so its
    # status is the whole answer.
    if usage.usage_status is UsageStatus.EXPIRED:
        raise ReservationExpired()
    if usage.usage_status is not UsageStatus.PENDING:
        raise ReservationNotPending()
    if usage_amount != usage.discount_amount:
        # Deliberately left pending: the caller may retry with the right amount.
        raise AmountMismatch()

    usage.usage_status = UsageStatus.USED
    usage.usage_amount = usage_amount
    usage.usage_date = now
    usage.usage_updated_at = now
    session.flush()
    return usage


def cancel(session: Session, *, reservation_id: UUID, now: datetime) -> Usage:
    """Release a hold, returning both the coupon's capacity and the user's allowance.

    A lapsed-but-still-``pending`` reservation is cancellable: cancelling
    something that was about to expire is not an error, and it becomes
    ``cancelled``, not ``expired``.
    """
    coupon, usage = _load_locked_reservation(
        session, reservation_id, now, sweep_this_row=False
    )

    if usage.usage_status is not UsageStatus.PENDING:
        raise ReservationNotPending()

    usage.usage_status = UsageStatus.CANCELLED
    usage.usage_updated_at = now
    _decrement(coupon)
    session.flush()
    return usage


def get_reservation(session: Session, *, reservation_id: UUID, now: datetime) -> Usage:
    """Read a reservation, applying lazy expiry first.

    Not side-effect-free: a lapsed ``pending`` row is transitioned to
    ``expired`` and the counter decremented — once. A second call finds nothing
    left to sweep and so cannot decrement again.
    """
    _coupon, usage = _load_locked_reservation(
        session, reservation_id, now, sweep_this_row=True
    )
    return usage
