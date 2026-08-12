"""The expected-failure vocabulary of the service layer.

Every failure the service can anticipate is one of these. Each carries the
stable machine ``code`` and the ``http_status`` the API contract assigns to
that code, so the HTTP layer (T06) can map **any** ``CouponError`` generically
without enumerating the subclasses:

    {"error": {"code": e.code, "message": e.message}}, e.http_status

Nothing here imports a web framework or knows what an HTTP response is.
``http_status`` is data the service carries; it is never returned by the
service.

``400 invalid_field``, ``401 unauthenticated`` and ``500 internal_error`` are
deliberately absent: they belong to the HTTP layer. The service never parses
anything off the wire, and an unexpected exception is meant to escape rather
than be dressed up as a business outcome.
"""

from __future__ import annotations

__all__ = [
    "CouponError",
    "CouponNotFound",
    "ReservationNotFound",
    "CouponInactive",
    "CouponExpired",
    "UsageLimitReached",
    "AlreadyUsedByUser",
    "ReservationNotPending",
    "ReservationExpired",
    "AmountMismatch",
    "OrderBelowMinimum",
    "UnsupportedCouponType",
]


class CouponError(Exception):
    """Base class for every expected service-layer failure.

    Subclasses set ``code`` and ``http_status`` as class attributes and a
    default ``message``. A caller may override the message per instance when it
    has something more specific to say; the default is always safe to return.
    """

    code: str = "internal_error"
    http_status: int = 500
    message: str = "The operation could not be completed."

    def __init__(self, message: str | None = None) -> None:
        if message is not None:
            self.message = message
        super().__init__(self.message)


class CouponNotFound(CouponError):
    code = "coupon_not_found"
    http_status = 404
    message = "No coupon exists with that id."


class ReservationNotFound(CouponError):
    code = "reservation_not_found"
    http_status = 404
    message = "No reservation exists with that id."


class CouponInactive(CouponError):
    code = "coupon_inactive"
    http_status = 409
    message = "This coupon is not active."


class CouponExpired(CouponError):
    code = "coupon_expired"
    http_status = 409
    message = "This coupon has expired."


class UsageLimitReached(CouponError):
    code = "usage_limit_reached"
    http_status = 409
    message = "This coupon has reached its usage limit."


class AlreadyUsedByUser(CouponError):
    code = "already_used_by_user"
    http_status = 409
    message = "This user has already used this coupon."


class ReservationNotPending(CouponError):
    code = "reservation_not_pending"
    http_status = 409
    message = "This reservation is no longer pending."


class ReservationExpired(CouponError):
    code = "reservation_expired"
    http_status = 409
    message = "This reservation has expired."


class AmountMismatch(CouponError):
    code = "amount_mismatch"
    http_status = 409
    message = "usage_amount does not match the reserved discount."


class OrderBelowMinimum(CouponError):
    code = "order_below_minimum"
    http_status = 422
    message = "The order amount is below this coupon's minimum."


class UnsupportedCouponType(CouponError):
    code = "unsupported_coupon_type"
    http_status = 422
    message = "This coupon type is not supported yet."
