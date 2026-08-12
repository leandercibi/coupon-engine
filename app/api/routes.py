"""The ``/api/v1`` blueprint.

Every route does the same five things in the same order:

    authenticate → parse → open a session → call the service with an injected
    ``now`` → serialize.

The transaction boundary lives here and nowhere else: :func:`session_scope`
commits when the view returns and rolls back if anything at all is raised,
including a ``CouponError``. The service never commits.

No business rule appears in this module. Expiry, limits, locking, counters, and
the discount arithmetic all belong to the service layer; duplicating any of
them here would put the rule in two places.
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, request

from app.api.auth import require_api_key
from app.api.errors import json_response
from app.api.schemas import (
    coupon_payload,
    parse_cancel,
    parse_confirm,
    parse_coupon_query,
    parse_reservation_id,
    parse_reserve,
    reservation_payload,
)
from app.db import session_scope
from app.services import coupon_service

__all__ = ["api_v1"]

api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def _now() -> datetime:
    """The clock, injected into every service call so the service has none."""
    return datetime.now(timezone.utc)


@api_v1.get("/coupons")
@require_api_key
def list_coupons():
    code = parse_coupon_query(request.args)
    with session_scope() as session:
        rows = coupon_service.list_coupons(session, code=code)
        return json_response({"items": [coupon_payload(row) for row in rows]}, 200)


@api_v1.post("/coupons/reserve")
@require_api_key
def reserve():
    body = parse_reserve(request)
    with session_scope() as session:
        row = coupon_service.reserve(
            session,
            coupon_id=body["coupon_id"],
            user_id=body["user_id"],
            order_amount=body["order_amount"],
            now=_now(),
        )
        return json_response(reservation_payload(row), 201)


@api_v1.post("/coupons/confirm")
@require_api_key
def confirm():
    body = parse_confirm(request)
    with session_scope() as session:
        row = coupon_service.confirm(
            session,
            reservation_id=body["reservation_id"],
            usage_amount=body["usage_amount"],
            now=_now(),
        )
        return json_response(reservation_payload(row), 200)


@api_v1.post("/coupons/cancel")
@require_api_key
def cancel():
    body = parse_cancel(request)
    with session_scope() as session:
        row = coupon_service.cancel(
            session, reservation_id=body["reservation_id"], now=_now()
        )
        return json_response(reservation_payload(row), 200)


@api_v1.get("/reservations/<reservation_id>")
@require_api_key
def get_reservation(reservation_id: str):
    parsed = parse_reservation_id(reservation_id)
    with session_scope() as session:
        row = coupon_service.get_reservation(
            session, reservation_id=parsed, now=_now()
        )
        return json_response(reservation_payload(row), 200)
