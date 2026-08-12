"""Declarative base and the mapped tables.

The models declare **no** ``schema=`` and the metadata carries no schema either:
the same mapping serves the application schema and every test schema, selected
purely by the connection's ``search_path`` (see ``app/db.py`` and
``plan/contracts/config-contract.md`` v2).

Shape only. No queries, no business rules — those belong to the service layer.
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase

__all__ = [
    "Base",
    "Coupon",
    "CouponStatus",
    "CouponType",
    "DiscountType",
    "Usage",
    "UsageStatus",
]


class Base(DeclarativeBase):
    """Declarative base for every mapped table."""


from app.models.coupon import (  # noqa: E402  - must follow Base
    Coupon,
    CouponStatus,
    CouponType,
    DiscountType,
)
from app.models.usage import Usage, UsageStatus  # noqa: E402
