"""``coupon_usage`` — one row per reservation / redemption.

``usage_id`` **is** the ``reservation_id`` the API exposes; there is no separate
identifier.

Both indexes here are partial, and both are load-bearing:

``uq_coupon_user_active``
    Enforces the per-user rule while excluding ``cancelled`` and ``expired``,
    which is what lets a released reservation return the user's allowance. A
    plain unique index would make re-reserving after a cancel impossible.

``ix_usage_pending_expiry``
    Makes the lazy-expiry sweep
    (``coupon_id = $1 AND usage_status = 'pending' AND expires_at <= now()``)
    an index scan.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base
from app.models.coupon import MONEY, pg_enum

__all__ = ["Usage", "UsageStatus"]


class UsageStatus(enum.Enum):
    """Postgres type ``usage_status_enum``.

    ``pending`` is the only non-terminal state: it moves to ``used`` on confirm,
    ``cancelled`` on cancel, or ``expired`` on the lazy sweep. Nothing leaves a
    terminal state.
    """

    PENDING = "pending"
    USED = "used"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class Usage(Base):
    __tablename__ = "coupon_usage"

    usage_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    coupon_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("coupon_details.coupon_id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    order_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    discount_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    usage_amount: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    usage_status: Mapped[UsageStatus] = mapped_column(
        pg_enum(UsageStatus, "usage_status_enum"),
        nullable=False,
        server_default=text("'pending'"),
    )
    usage_date: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    usage_created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    usage_updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint("length(user_id) BETWEEN 1 AND 128", name="ck_user_id_non_empty"),
        CheckConstraint("order_amount > 0", name="ck_order_amount_positive"),
        CheckConstraint("discount_amount >= 0", name="ck_discount_non_negative"),
        CheckConstraint(
            "discount_amount <= order_amount", name="ck_discount_within_order"
        ),
        CheckConstraint(
            "(usage_status = 'used') = "
            "(usage_amount IS NOT NULL AND usage_date IS NOT NULL)",
            name="ck_usage_amount_set_iff_used",
        ),
        Index(
            "uq_coupon_user_active",
            "coupon_id",
            "user_id",
            unique=True,
            postgresql_where=text("usage_status IN ('pending', 'used')"),
        ),
        Index(
            "ix_usage_pending_expiry",
            "coupon_id",
            "expires_at",
            postgresql_where=text("usage_status = 'pending'"),
        ),
    )
