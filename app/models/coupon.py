"""``coupon_details`` — the coupon definition itself.

Every constraint named in ``plan/contracts/data-model.md`` is a real database
constraint, not an application-level check: three later tasks rely on the
database rejecting the violating row.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Enum,
    Index,
    Integer,
    Numeric,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base

__all__ = ["Coupon", "CouponStatus", "CouponType", "DiscountType"]

# Money everywhere in this schema. No float, real, or double precision.
MONEY = Numeric(12, 2)


class CouponType(enum.Enum):
    """Postgres type ``coupon_type_enum``.

    ``FREE_SHIPPING`` and ``CASHBACK`` exist in the type but are rejected by the
    application layer with ``422 unsupported_coupon_type``. They are carried here
    so implementing them needs no migration.
    """

    DISCOUNT = "discount"
    FREE_SHIPPING = "free_shipping"
    CASHBACK = "cashback"


class DiscountType(enum.Enum):
    """Postgres type ``discount_type_enum``."""

    PERCENTAGE = "percentage"
    FIXED = "fixed"


class CouponStatus(enum.Enum):
    """Postgres type ``coupon_status_enum``."""

    ACTIVE = "active"
    INACTIVE = "inactive"


def pg_enum(python_enum: type[enum.Enum], name: str) -> Enum:
    """Bind ``python_enum`` to the native Postgres type ``name``.

    ``values_callable`` makes the stored labels the enum *values*
    (``'discount'``), not the member names (``'DISCOUNT'``), which is what the
    data-model contract specifies. ``create_type=False`` because the migration
    owns the type's lifecycle.
    """
    return Enum(
        python_enum,
        name=name,
        values_callable=lambda members: [member.value for member in members],
        create_type=False,
    )


class Coupon(Base):
    __tablename__ = "coupon_details"

    coupon_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    coupon_code: Mapped[str] = mapped_column(Text, nullable=False)
    coupon_type: Mapped[CouponType] = mapped_column(
        pg_enum(CouponType, "coupon_type_enum"), nullable=False
    )
    discount_type: Mapped[DiscountType] = mapped_column(
        pg_enum(DiscountType, "discount_type_enum"), nullable=False
    )
    discount_value: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    min_order_amount: Mapped[Decimal] = mapped_column(
        MONEY, nullable=False, server_default=text("0")
    )
    max_discount_amount: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    coupon_expiration_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    coupon_usage_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coupon_usage_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    coupon_status: Mapped[CouponStatus] = mapped_column(
        pg_enum(CouponStatus, "coupon_status_enum"),
        nullable=False,
        server_default=text("'active'"),
    )
    coupon_created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint("discount_value > 0", name="ck_discount_value_positive"),
        CheckConstraint(
            "discount_type <> 'percentage' OR discount_value <= 100",
            name="ck_percentage_ceiling",
        ),
        CheckConstraint("min_order_amount >= 0", name="ck_min_order_non_negative"),
        CheckConstraint(
            "max_discount_amount IS NULL OR max_discount_amount > 0",
            name="ck_max_discount_positive",
        ),
        CheckConstraint(
            "coupon_usage_limit IS NULL OR coupon_usage_limit > 0",
            name="ck_usage_limit_positive",
        ),
        CheckConstraint("coupon_usage_count >= 0", name="ck_usage_count_non_negative"),
        # Codes are human-typed, so uniqueness is case-insensitive while the
        # original casing is what gets stored and returned.
        Index("uq_coupon_code_ci", text("upper(coupon_code)"), unique=True),
    )
