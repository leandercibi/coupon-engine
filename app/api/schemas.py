"""Request parsing and response building.

Hand-written on purpose — three bodies with at most three fields each do not
earn a validation library (see the config contract).

Two rules run through everything here:

* **Money is a string in both directions.** A JSON *number* is rejected, so a
  float never enters the system; output is always exactly two decimal places.
* **Every rejection names its field**, because ``field`` is the only thing a
  caller can act on.
"""

from __future__ import annotations

import re
from datetime import timezone
from decimal import Decimal
from uuid import UUID

from app.api.errors import InvalidField

__all__ = [
    "read_json_object",
    "parse_coupon_query",
    "parse_reserve",
    "parse_confirm",
    "parse_cancel",
    "parse_reservation_id",
    "coupon_payload",
    "reservation_payload",
]

MONEY = Decimal("0.01")
MAX_USER_ID = 128
# At most 10 integer digits — the storage type is NUMERIC(12,2).
MAX_MONEY_INTEGER_DIGITS = 10
_UTC = timezone.utc

# 0-2 decimal places, no sign, no separators, no exponent.
_MONEY_RE = re.compile(r"^\d+(\.\d{1,2})?$")


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #


def read_json_object(request) -> dict:
    """Return the request's JSON object, or raise :class:`InvalidField`."""
    if not request.is_json:
        raise InvalidField(
            "content-type", "Content-Type must be application/json."
        )
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise InvalidField("body", "The request body must be a JSON object.")
    return payload


def _check_fields(payload: dict, allowed: tuple[str, ...]) -> None:
    """Reject unknown fields first, then missing ones."""
    for name in payload:
        if name not in allowed:
            raise InvalidField(name, f"Unknown field {name!r}.")
    for name in allowed:
        if name not in payload:
            raise InvalidField(name, f"{name} is required.")


def _uuid(payload: dict, name: str) -> UUID:
    value = payload[name]
    if not isinstance(value, str):
        raise InvalidField(name, f"{name} must be a uuid string.")
    return parse_reservation_id(value, field=name)


def parse_reservation_id(value: str, field: str = "reservation_id") -> UUID:
    """Parse a uuid from a path segment or a body field."""
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise InvalidField(field, f"{field} must be a uuid.") from None


def _money(payload: dict, name: str, *, strictly_positive: bool) -> Decimal:
    value = payload[name]
    # bool is an int subclass; both are JSON numbers and both are rejected.
    if not isinstance(value, str):
        raise InvalidField(
            name, f"{name} must be a decimal string such as \"12.34\", not a number."
        )
    if not _MONEY_RE.match(value):
        raise InvalidField(
            name,
            f"{name} must be a non-negative amount with at most 2 decimal places.",
        )
    amount = Decimal(value)
    # Magnitude, not string length: leading zeros are not integer digits.
    if amount >= 10**MAX_MONEY_INTEGER_DIGITS:
        raise InvalidField(
            name,
            f"{name} must be an amount with at most "
            f"{MAX_MONEY_INTEGER_DIGITS} digits before the decimal point.",
        )
    if strictly_positive and amount <= 0:
        raise InvalidField(name, f"{name} must be greater than 0.")
    return amount


def _user_id(payload: dict, name: str = "user_id") -> str:
    value = payload[name]
    if not isinstance(value, str):
        raise InvalidField(name, f"{name} must be a string.")
    if not value:
        raise InvalidField(name, f"{name} must not be empty.")
    if len(value) > MAX_USER_ID:
        raise InvalidField(name, f"{name} must be at most {MAX_USER_ID} characters.")
    return value


def parse_coupon_query(args) -> str | None:
    """Validate ``GET /coupons`` query parameters; return the ``code`` filter."""
    for name in args:
        if name != "code":
            raise InvalidField(name, f"Unknown query parameter {name!r}.")
    return args.get("code")


def parse_reserve(request) -> dict:
    payload = read_json_object(request)
    _check_fields(payload, ("coupon_id", "user_id", "order_amount"))
    return {
        "coupon_id": _uuid(payload, "coupon_id"),
        "user_id": _user_id(payload),
        "order_amount": _money(payload, "order_amount", strictly_positive=True),
    }


def parse_confirm(request) -> dict:
    payload = read_json_object(request)
    _check_fields(payload, ("reservation_id", "usage_amount"))
    return {
        "reservation_id": _uuid(payload, "reservation_id"),
        "usage_amount": _money(payload, "usage_amount", strictly_positive=False),
    }


def parse_cancel(request) -> dict:
    payload = read_json_object(request)
    _check_fields(payload, ("reservation_id",))
    return {"reservation_id": _uuid(payload, "reservation_id")}


# --------------------------------------------------------------------------- #
# Response building
# --------------------------------------------------------------------------- #


def _money_out(value: Decimal) -> str:
    """Money on the wire: always a string, always exactly 2 decimal places."""
    return str(value.quantize(MONEY))


def _timestamp(value) -> str:
    """RFC 3339 in UTC with a ``Z`` suffix, never ``+00:00``."""
    return value.astimezone(_UTC).isoformat().replace("+00:00", "Z")


def coupon_payload(row) -> dict:
    """Serialize a ``Coupon`` model row. The row is never mutated."""
    return {
        "coupon_id": str(row.coupon_id),
        "coupon_code": row.coupon_code,
        "coupon_type": row.coupon_type.value,
        "discount_type": row.discount_type.value,
        "discount_value": _money_out(row.discount_value),
        "min_order_amount": _money_out(row.min_order_amount),
        "max_discount_amount": (
            None
            if row.max_discount_amount is None
            else _money_out(row.max_discount_amount)
        ),
        "coupon_expiration_date": _timestamp(row.coupon_expiration_date),
        "coupon_usage_limit": row.coupon_usage_limit,
        "coupon_usage_count": row.coupon_usage_count,
        "coupon_status": row.coupon_status.value,
        "coupon_created_at": _timestamp(row.coupon_created_at),
    }


def reservation_payload(row) -> dict:
    """Serialize a ``Usage`` model row as the contract's ``Reservation``.

    ``usage_id`` is the API's ``reservation_id``, and ``final_amount`` is
    computed here — it is not a column.
    """
    return {
        "reservation_id": str(row.usage_id),
        "coupon_id": str(row.coupon_id),
        "user_id": row.user_id,
        "order_amount": _money_out(row.order_amount),
        "discount_amount": _money_out(row.discount_amount),
        "final_amount": _money_out(row.order_amount - row.discount_amount),
        "usage_amount": (
            None if row.usage_amount is None else _money_out(row.usage_amount)
        ),
        "usage_status": row.usage_status.value,
        "usage_date": None if row.usage_date is None else _timestamp(row.usage_date),
        "expires_at": _timestamp(row.expires_at),
        "usage_created_at": _timestamp(row.usage_created_at),
        "usage_updated_at": _timestamp(row.usage_updated_at),
    }
