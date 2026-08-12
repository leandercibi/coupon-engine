"""Unit tests for ``app.domain.discount`` — the whole money path of the system.

Nothing here touches a database, a clock, or Flask. The one test that imports
``app.models`` does so only to get hold of the real enum members, to prove the
calculator does not reject a coupon T05 hands it.
"""

import enum
import re
from dataclasses import FrozenInstanceError
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest

from app.domain.discount import MONEY, CouponRules, compute_discount

DISCOUNT_MODULE = Path(compute_discount.__globals__["__file__"])


def rules(
    discount_type: str,
    discount_value: str,
    *,
    min_order_amount: str = "0",
    max_discount_amount: str | None = None,
    coupon_type: str = "discount",
) -> CouponRules:
    """A ``CouponRules`` from strings, so no test ever writes a binary fraction."""
    return CouponRules(
        coupon_type=coupon_type,
        discount_type=discount_type,
        discount_value=Decimal(discount_value),
        min_order_amount=Decimal(min_order_amount),
        max_discount_amount=(
            None if max_discount_amount is None else Decimal(max_discount_amount)
        ),
    )


# --------------------------------------------------------------------------
# The six worked cases from plan/contracts/module-contract.md, verbatim.
# --------------------------------------------------------------------------

WORKED_CASES = [
    # id,           type,         value,    order,    min,   max,     expected
    ("pct-capped", "percentage", "20.00", "250.00", "100", "50.00", "50.00"),
    ("pct-under-cap", "percentage", "20.00", "200.00", "0", "50.00", "40.00"),
    ("pct-half-up", "percentage", "10.00", "99.99", "0", None, "10.00"),
    ("pct-full", "percentage", "100.00", "80.00", "0", None, "80.00"),
    ("fixed-order-cap", "fixed", "500.00", "300.00", "0", None, "300.00"),
    ("fixed-explicit-cap", "fixed", "50.00", "300.00", "0", "30.00", "30.00"),
]


@pytest.mark.parametrize(
    ("discount_type", "value", "order", "minimum", "maximum", "expected"),
    [case[1:] for case in WORKED_CASES],
    ids=[case[0] for case in WORKED_CASES],
)
def test_worked_case(discount_type, value, order, minimum, maximum, expected):
    """Each contract row, as ``Decimal`` equality *and* as string equality.

    The string assertion is the one that proves quantization: ``Decimal("50")``
    equals ``Decimal("50.00")``, but ``str()`` tells them apart.
    """
    result = compute_discount(
        rules(
            discount_type,
            value,
            min_order_amount=minimum,
            max_discount_amount=maximum,
        ),
        Decimal(order),
    )
    assert result == Decimal(expected)
    assert str(result) == expected
    assert isinstance(result, Decimal)


def test_every_worked_case_is_covered():
    """Guards the table above against someone quietly deleting a row."""
    assert len(WORKED_CASES) == 6


# --------------------------------------------------------------------------
# Rounding
# --------------------------------------------------------------------------


def test_half_up_rounds_a_five_upwards():
    """10% of 100.05 is exactly 10.005 — ROUND_HALF_UP gives 10.01."""
    exact = Decimal("100.05") * Decimal("10.00") / Decimal("100")
    assert exact == Decimal("10.005")

    result = compute_discount(rules("percentage", "10.00"), Decimal("100.05"))
    assert result == Decimal("10.01")
    assert str(result) == "10.01"


def test_that_same_case_would_round_down_under_bankers_rounding():
    """The negative half of the proof: the default mode gives a different answer.

    Without this, a suite asserting 10.01 could still pass under a mode that
    happened to agree. ROUND_HALF_EVEN takes 10.005 to the even 10.00.
    """
    exact = Decimal("100.05") * Decimal("10.00") / Decimal("100")
    assert exact.quantize(MONEY, rounding=ROUND_HALF_EVEN) == Decimal("10.00")
    assert exact.quantize(MONEY, rounding=ROUND_HALF_UP) == Decimal("10.01")
    assert compute_discount(rules("percentage", "10.00"), Decimal("100.05")) == Decimal(
        "10.01"
    )


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ("0.10", "0.01"),  # 0.005  -> up   (0.00 under banker's)
        ("0.30", "0.02"),  # 0.015  -> up   (0.02 under banker's too)
        ("0.50", "0.03"),  # 0.025  -> up   (0.02 under banker's)
        ("0.70", "0.04"),  # 0.035  -> up   (0.04 under banker's too)
        ("0.90", "0.05"),  # 0.045  -> up   (0.04 under banker's)
    ],
)
def test_half_up_on_a_ladder_of_exact_halves(order, expected):
    """5% of these orders lands exactly on a half-cent every time."""
    result = compute_discount(rules("percentage", "5"), Decimal(order))
    assert str(result) == expected


def test_rounding_happens_before_capping_not_after():
    """9.999 rounds to 10.00 and only then meets the 10.00 cap — not 9.99."""
    result = compute_discount(
        rules("percentage", "10.00", max_discount_amount="10.00"), Decimal("99.99")
    )
    assert str(result) == "10.00"


# --------------------------------------------------------------------------
# Caps
# --------------------------------------------------------------------------


def test_none_max_discount_is_uncapped():
    result = compute_discount(rules("percentage", "50"), Decimal("1000.00"))
    assert str(result) == "500.00"


def test_none_max_discount_is_uncapped_for_fixed_too():
    result = compute_discount(rules("fixed", "999.99"), Decimal("5000.00"))
    assert str(result) == "999.99"


def test_fixed_value_above_the_order_returns_the_order():
    result = compute_discount(rules("fixed", "500.00"), Decimal("300.00"))
    assert str(result) == "300.00"
    assert result == Decimal("300.00")


def test_fixed_value_equal_to_the_order_returns_the_order():
    result = compute_discount(rules("fixed", "300.00"), Decimal("300.00"))
    assert str(result) == "300.00"


def test_percentage_of_one_hundred_returns_the_whole_order():
    result = compute_discount(rules("percentage", "100.00"), Decimal("80.00"))
    assert str(result) == "80.00"


def test_order_cap_applies_even_when_the_explicit_cap_is_larger():
    """Both caps are independent; the tighter one wins."""
    result = compute_discount(
        rules("fixed", "900.00", max_discount_amount="800.00"), Decimal("25.00")
    )
    assert str(result) == "25.00"


def test_explicit_cap_wins_when_it_is_the_tighter_one():
    result = compute_discount(
        rules("percentage", "90", max_discount_amount="5.00"), Decimal("1000.00")
    )
    assert str(result) == "5.00"


def test_an_unquantized_cap_is_still_returned_at_two_places():
    """A cap carrying extra scale must not leak that scale into the result."""
    result = compute_discount(
        rules("percentage", "50", max_discount_amount="7.5"), Decimal("100.00")
    )
    assert str(result) == "7.50"


def test_an_unquantized_order_amount_is_still_returned_at_two_places():
    result = compute_discount(rules("fixed", "500"), Decimal("300"))
    assert str(result) == "300.00"


def test_a_zero_percent_coupon_is_worth_nothing_but_still_two_places():
    result = compute_discount(rules("percentage", "0"), Decimal("100.00"))
    assert str(result) == "0.00"


def test_a_sub_cent_percentage_rounds_down_to_zero():
    """0.001 of a 1.00 order is 0.00001 — below half a cent, so it is nothing."""
    result = compute_discount(rules("percentage", "0.001"), Decimal("1.00"))
    assert str(result) == "0.00"
    assert result >= 0


# --------------------------------------------------------------------------
# The invariant: 0 <= discount <= order_amount, always.
# --------------------------------------------------------------------------

INVARIANT_CASES = [
    # discount_type, value,        order,           max
    ("percentage", "20.00", "250.00", "50.00"),
    ("percentage", "20.00", "200.00", None),
    ("percentage", "10.00", "99.99", None),
    ("percentage", "100.00", "80.00", None),
    ("percentage", "100.00", "0.01", None),
    ("percentage", "0.01", "0.01", None),
    ("percentage", "33.33", "1234.56", "100.00"),
    ("percentage", "5", "0.10", None),
    ("percentage", "99.99", "9999999.99", None),
    ("fixed", "500.00", "300.00", None),
    ("fixed", "50.00", "300.00", "30.00"),
    ("fixed", "0.01", "0.01", None),
    ("fixed", "0.01", "9999999.99", None),
    ("fixed", "9999999.99", "0.01", None),
    ("fixed", "10.00", "10.00", "10.00"),
    ("fixed", "1000000.00", "999999.99", "1000000.00"),
]


@pytest.mark.parametrize(
    ("discount_type", "value", "order", "maximum"),
    INVARIANT_CASES,
    ids=[f"{c[0]}-{c[1]}-on-{c[2]}" for c in INVARIANT_CASES],
)
def test_result_is_never_negative_and_never_exceeds_the_order(
    discount_type, value, order, maximum
):
    order_amount = Decimal(order)
    result = compute_discount(
        rules(discount_type, value, max_discount_amount=maximum), order_amount
    )
    assert result >= Decimal("0"), f"{result} is negative"
    assert result <= order_amount, f"{result} exceeds the order {order_amount}"
    assert result.as_tuple().exponent == -2, f"{result} is not quantized to 2dp"


def test_the_invariant_table_is_large_enough():
    """The acceptance criterion asks for at least 12 varied inputs."""
    assert len(INVARIANT_CASES) >= 12


@pytest.mark.parametrize(
    ("discount_type", "value", "order", "maximum"),
    INVARIANT_CASES,
    ids=[f"{c[0]}-{c[1]}-on-{c[2]}" for c in INVARIANT_CASES],
)
def test_final_amount_is_never_negative(discount_type, value, order, maximum):
    """``final_amount = order_amount - discount`` (T06 serializes it). Never below zero."""
    order_amount = Decimal(order)
    final_amount = order_amount - compute_discount(
        rules(discount_type, value, max_discount_amount=maximum), order_amount
    )
    assert final_amount >= Decimal("0")


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


@pytest.mark.parametrize("order", ["0", "0.00", "-0.01", "-1", "-9999999.99"])
def test_non_positive_order_amount_raises(order):
    with pytest.raises(ValueError, match="order_amount"):
        compute_discount(rules("percentage", "10.00"), Decimal(order))


@pytest.mark.parametrize("coupon_type", ["free_shipping", "cashback"])
def test_a_non_discount_coupon_type_raises(coupon_type):
    with pytest.raises(ValueError, match="coupon_type"):
        compute_discount(
            rules("percentage", "10.00", coupon_type=coupon_type), Decimal("100.00")
        )


def test_the_order_check_comes_first():
    """A bad order amount raises about the order even when the type is also wrong."""
    with pytest.raises(ValueError, match="order_amount"):
        compute_discount(
            rules("percentage", "10.00", coupon_type="cashback"), Decimal("0")
        )


def test_an_unknown_discount_type_raises():
    """Not in the contract's raise list; see plan/deviations/T03-02.md."""
    with pytest.raises(ValueError, match="discount_type"):
        compute_discount(rules("percent", "10.00"), Decimal("100.00"))


# --------------------------------------------------------------------------
# Enum tolerance — T05 builds CouponRules from a model row.
# --------------------------------------------------------------------------


class _StandInType(enum.Enum):
    DISCOUNT = "discount"
    CASHBACK = "cashback"


class _StandInDiscount(enum.Enum):
    PERCENTAGE = "percentage"
    FIXED = "fixed"


def test_a_plain_enum_member_never_equals_its_own_label():
    """The hazard this tolerance exists for, stated outright."""
    assert _StandInType.DISCOUNT != "discount"


def test_enum_members_are_accepted_as_well_as_strings():
    result = compute_discount(
        CouponRules(
            coupon_type=_StandInType.DISCOUNT,
            discount_type=_StandInDiscount.PERCENTAGE,
            discount_value=Decimal("20.00"),
            min_order_amount=Decimal("0"),
            max_discount_amount=None,
        ),
        Decimal("200.00"),
    )
    assert str(result) == "40.00"


def test_an_unsupported_enum_member_still_raises():
    with pytest.raises(ValueError, match="coupon_type"):
        compute_discount(
            CouponRules(
                coupon_type=_StandInType.CASHBACK,
                discount_type=_StandInDiscount.FIXED,
                discount_value=Decimal("10.00"),
                min_order_amount=Decimal("0"),
                max_discount_amount=None,
            ),
            Decimal("100.00"),
        )


def test_the_real_model_enums_are_accepted():
    """The actual objects T02 defines, not a stand-in."""
    from app.models import CouponType, DiscountType

    result = compute_discount(
        CouponRules(
            coupon_type=CouponType.DISCOUNT,
            discount_type=DiscountType.FIXED,
            discount_value=Decimal("500.00"),
            min_order_amount=Decimal("0"),
            max_discount_amount=None,
        ),
        Decimal("300.00"),
    )
    assert str(result) == "300.00"

    with pytest.raises(ValueError, match="coupon_type"):
        compute_discount(
            CouponRules(
                coupon_type=CouponType.FREE_SHIPPING,
                discount_type=DiscountType.PERCENTAGE,
                discount_value=Decimal("10.00"),
                min_order_amount=Decimal("0"),
                max_discount_amount=None,
            ),
            Decimal("100.00"),
        )


# --------------------------------------------------------------------------
# Purity of the module itself
# --------------------------------------------------------------------------


def test_the_module_contains_no_binary_fraction_type_and_no_builtin_rounding():
    """The acceptance criterion, run against the source rather than eyeballed.

    ``grep -rE "float|round\\(" app/domain/discount.py`` must find nothing.
    ``ROUND_HALF_UP`` is upper case and is not followed by ``(``, so it does not
    match either alternative.
    """
    source = DISCOUNT_MODULE.read_text()
    offenders = [
        f"line {n}: {line.strip()}"
        for n, line in enumerate(source.splitlines(), start=1)
        if re.search(r"float|round\(", line)
    ]
    assert offenders == []


def test_the_module_imports_nothing_beyond_dataclasses_and_decimal():
    """Purity is the point: no SQLAlchemy, no Flask, no clock, no I/O."""
    source = DISCOUNT_MODULE.read_text()
    imported = set(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, re.M))
    assert imported <= {"dataclasses", "decimal"}, imported


def test_min_order_amount_is_carried_but_never_enforced_here():
    """T05 owns the minimum-order rule. Duplicating it here would give it two homes."""
    result = compute_discount(
        rules("fixed", "10.00", min_order_amount="1000.00"), Decimal("20.00")
    )
    assert str(result) == "10.00"


def test_couponrules_is_frozen():
    r = rules("fixed", "10.00")
    with pytest.raises(FrozenInstanceError):
        r.discount_value = Decimal("20.00")  # type: ignore[misc]
