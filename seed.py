#!/usr/bin/env python
"""Populate the development database with a labelled set of coupons.

    uv run python seed.py

Writes to `DATABASE_URL` in the `DB_SCHEMA` schema (`coupon` by default) — the
*application* schema, never the test schema, and never `public`. Run
`uv run alembic upgrade head` first; this script does not migrate.

**Idempotent.** Re-running never duplicates a row: each coupon is matched on
`coupon_code` case-insensitively, the same way `uq_coupon_code_ci` does, and an
existing row is left exactly as it is. That matters because a developer will run
this repeatedly while curling at the API, and because the seeded coupons carry
state (usage counts, expiry) that a re-run must not silently reset.

Every coupon's `coupon_id` and `coupon_code` are printed on completion so they
can be pasted straight into a request.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from dotenv import load_dotenv
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError

from app.config import Config, ConfigError
from app.db import create_engine_from_config, create_session_factory
from app.models import Coupon, CouponStatus, CouponType, DiscountType


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _coupons() -> list[tuple[str, dict]]:
    """`(label, column values)` for every seeded coupon.

    Covers each branch a caller might want to exercise by hand: the two discount
    types, capped and uncapped, both rejection thresholds, both terminal coupon
    states, and the two coupon types the application refuses with
    `422 unsupported_coupon_type`.
    """
    now = _now()
    year = now + timedelta(days=365)

    return [
        (
            "percentage, capped at 50",
            {
                "coupon_code": "SAVE20",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("20.00"),
                "min_order_amount": Decimal("100.00"),
                "max_discount_amount": Decimal("50.00"),
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
        (
            "percentage, uncapped",
            {
                "coupon_code": "SAVE10UNCAPPED",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("10.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
        (
            "fixed amount off",
            {
                "coupon_code": "FLAT25",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.FIXED,
                "discount_value": Decimal("25.00"),
                "min_order_amount": Decimal("50.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
        (
            "high minimum — 422 order_below_minimum under 1000",
            {
                "coupon_code": "BIGSPENDER",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("15.00"),
                "min_order_amount": Decimal("1000.00"),
                "max_discount_amount": Decimal("200.00"),
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
        (
            "already expired",
            {
                "coupon_code": "EXPIRED2020",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("30.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": datetime(2020, 1, 1, tzinfo=timezone.utc),
                "coupon_usage_limit": 100,
            },
        ),
        (
            "inactive",
            {
                "coupon_code": "PAUSED",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("25.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
                "coupon_status": CouponStatus.INACTIVE,
            },
        ),
        (
            "usage limit exhausted (count == limit)",
            {
                "coupon_code": "SOLDOUT",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("50.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": Decimal("100.00"),
                "coupon_expiration_date": year,
                "coupon_usage_limit": 5,
                "coupon_usage_count": 5,
            },
        ),
        (
            "unlimited usage",
            {
                "coupon_code": "ALWAYS5",
                "coupon_type": CouponType.DISCOUNT,
                "discount_type": DiscountType.FIXED,
                "discount_value": Decimal("5.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": None,
            },
        ),
        (
            "free_shipping — 422 unsupported_coupon_type",
            {
                "coupon_code": "FREESHIP",
                "coupon_type": CouponType.FREE_SHIPPING,
                "discount_type": DiscountType.FIXED,
                "discount_value": Decimal("10.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
        (
            "cashback — 422 unsupported_coupon_type",
            {
                "coupon_code": "CASHBACK5",
                "coupon_type": CouponType.CASHBACK,
                "discount_type": DiscountType.PERCENTAGE,
                "discount_value": Decimal("5.00"),
                "min_order_amount": Decimal("0.00"),
                "max_discount_amount": None,
                "coupon_expiration_date": year,
                "coupon_usage_limit": 100,
            },
        ),
    ]


def seed(session) -> list[tuple[str, str, Coupon, bool]]:
    """Insert every missing coupon. Returns `(label, code, row, created)` per coupon."""
    results = []
    for label, values in _coupons():
        code = values["coupon_code"]
        # upper(...) mirrors uq_coupon_code_ci exactly, so "save20" is the same
        # coupon as "SAVE20" here and in the database.
        existing = session.scalars(
            select(Coupon).where(func.upper(Coupon.coupon_code) == code.upper())
        ).one_or_none()
        if existing is not None:
            results.append((label, code, existing, False))
            continue
        coupon = Coupon(**values)
        session.add(coupon)
        session.flush()
        results.append((label, code, coupon, True))
    session.commit()
    return results


def main() -> int:
    load_dotenv()
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"seed.py: {exc}", file=sys.stderr)
        return 1

    engine = create_engine_from_config(config)
    session_factory = create_session_factory(engine)

    print(f"Seeding schema {config.db_schema!r} of {config.database_url}")

    session = session_factory()
    try:
        results = seed(session)
    except ProgrammingError as exc:
        # Almost always "relation coupon_details does not exist" — a clear
        # instruction beats a SQLAlchemy traceback.
        session.rollback()
        print(
            f"seed.py: could not write to schema {config.db_schema!r}. "
            f"Run `uv run alembic upgrade head` first.\n  {exc.orig}",
            file=sys.stderr,
        )
        return 1
    finally:
        session.close()
        engine.dispose()

    created = sum(1 for *_, was_created in results if was_created)
    for label, _code, coupon, was_created in results:
        print(
            f"  {'created' if was_created else ' exists'}  "
            f"coupon_id={coupon.coupon_id}  coupon_code={coupon.coupon_code}"
            f"  # {label}"
        )
    print(f"{len(results)} coupons seeded ({created} created, {len(results) - created} already present).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
