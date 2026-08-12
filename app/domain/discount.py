"""The one place in the system where money arithmetic happens.

Pure by construction: the only imports are ``dataclasses`` and ``decimal``. No
database, no clock, no Flask, no SQLAlchemy — which is what lets T05 and T06
reason about this function without running it, and lets it be unit-tested with
nothing set up.

``Decimal`` all the way through; binary fractions have no place in money.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

__all__ = ["MONEY", "CouponRules", "compute_discount"]

MONEY = Decimal("0.01")  # quantization unit — every returned amount is 2dp

_DISCOUNT = "discount"
_PERCENTAGE = "percentage"
_FIXED = "fixed"
_PER_CENT = Decimal("100")


@dataclass(frozen=True)
class CouponRules:
    """The subset of a coupon the calculator needs. Built from a model row by T05."""

    coupon_type: str  # "discount" | "free_shipping" | "cashback"
    discount_type: str  # "percentage" | "fixed"
    discount_value: Decimal
    min_order_amount: Decimal
    max_discount_amount: Decimal | None


def _label(value: object) -> object:
    """The stored label of an enum member, or the value itself if it is a string.

    The module contract types both discriminator fields as ``str``. T02's models
    expose them as plain ``enum.Enum`` members whose ``.value`` is that same
    string, and a plain ``Enum`` member never compares equal to its label. This
    accepts either, so a caller handing over ``CouponType.DISCOUNT`` is not
    mistaken for an unsupported coupon.
    """
    return getattr(value, "value", value)


def compute_discount(rules: CouponRules, order_amount: Decimal) -> Decimal:
    """Return the discount this coupon is worth on this order.

    Pure. No I/O, no clock, no database. Assumes the caller has already
    validated coupon status, expiry, limits, and the minimum-order rule —
    this function only does arithmetic.

    Raises ``ValueError`` if ``order_amount <= 0``, if ``coupon_type`` is
    anything other than ``"discount"``, or if ``discount_type`` is neither
    ``"percentage"`` nor ``"fixed"``.
    """
    if order_amount <= 0:
        raise ValueError(f"order_amount must be greater than zero, got {order_amount}")

    coupon_type = _label(rules.coupon_type)
    if coupon_type != _DISCOUNT:
        raise ValueError(f"unsupported coupon_type for discount arithmetic: {coupon_type!r}")

    # 1. Raw amount.
    discount_type = _label(rules.discount_type)
    if discount_type == _PERCENTAGE:
        raw = order_amount * rules.discount_value / _PER_CENT
    elif discount_type == _FIXED:
        raw = rules.discount_value
    else:
        raise ValueError(f"unknown discount_type: {discount_type!r}")

    # 2. Quantize before capping — 10% of 99.99 is 10.00, and only then meets a cap.
    discount = raw.quantize(MONEY, rounding=ROUND_HALF_UP)

    # 3. The coupon's own cap, when it has one.
    if rules.max_discount_amount is not None:
        discount = min(discount, rules.max_discount_amount)

    # 4. The order itself always caps (PRD assumption A5): never more than the
    #    order, never negative.
    discount = min(discount, order_amount)

    # 5. Re-quantize: a cap may carry different scale than 2dp.
    return discount.quantize(MONEY, rounding=ROUND_HALF_UP)
