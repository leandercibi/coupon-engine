"""The JSON error envelope, and the handlers that produce it.

Every non-2xx body this API returns is built here::

    {"error": {"code": "...", "message": "...", "field": "..."}}

``field`` appears **only** on ``invalid_field`` — the API contract forbids it
anywhere else.

The :class:`~app.services.errors.CouponError` mapping is deliberately generic:
one handler reads ``code``, ``message``, and ``http_status`` off the exception.
Adding a twelfth service error must require no change in this package.
"""

from __future__ import annotations

from flask import current_app, jsonify
from werkzeug.exceptions import HTTPException

from app.services.errors import CouponError

__all__ = [
    "InvalidField",
    "json_response",
    "error_response",
    "register_error_handlers",
]

CONTENT_TYPE = "application/json; charset=utf-8"


class InvalidField(Exception):
    """A request failed validation. Carries the offending field's name.

    Raised by :mod:`app.api.schemas`; the only source of ``400 invalid_field``.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


def json_response(payload: dict, status: int):
    """Serialize ``payload`` with the contract's content type and status."""
    response = jsonify(payload)
    response.status_code = status
    response.content_type = CONTENT_TYPE
    return response


def error_response(code: str, message: str, status: int, field: str | None = None):
    """Build the error envelope. ``field`` is omitted unless given."""
    error: dict[str, str] = {"code": code, "message": message}
    if field is not None:
        error["field"] = field
    return json_response({"error": error}, status)


def register_error_handlers(app) -> None:
    """Attach every error handler to ``app``.

    They are registered on the app rather than the blueprint so that a request
    that never reaches a route — an unknown path — still gets the envelope.
    """

    @app.errorhandler(InvalidField)
    def _invalid_field(exc: InvalidField):
        return error_response("invalid_field", exc.message, 400, field=exc.field)

    @app.errorhandler(CouponError)
    def _coupon_error(exc: CouponError):
        return error_response(exc.code, exc.message, exc.http_status)

    @app.errorhandler(404)
    def _not_found(exc):
        return error_response("not_found", "No such resource.", 404)

    @app.errorhandler(Exception)
    def _unexpected(exc: Exception):
        # An HTTPException reaches this handler only because it is registered
        # for the whole Exception tree; hand back Flask's own response so that,
        # for example, a 405 keeps its default body as the contract requires.
        if isinstance(exc, HTTPException):
            return exc.get_response()
        current_app.logger.exception("unhandled error serving a request")
        return error_response("internal_error", "Internal server error.", 500)
