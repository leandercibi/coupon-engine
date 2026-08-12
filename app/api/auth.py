"""The ``X-API-Key`` check.

Applied to every route — this API has no public endpoints. The decorator runs
before any body parsing, so a request with a bad key gets ``401`` whatever its
body looks like.
"""

from __future__ import annotations

import functools
import hmac

from flask import current_app, request

from app.api.errors import error_response

__all__ = ["require_api_key"]

HEADER = "X-API-Key"


def require_api_key(view):
    """Reject the request with ``401 unauthenticated`` unless the key matches."""

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        expected = current_app.config["APP_CONFIG"].coupon_api_key
        provided = request.headers.get(HEADER)
        # Compared as bytes: compare_digest rejects non-ASCII str arguments,
        # and a hostile header must not be able to raise from here.
        if provided is None or not hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            return error_response(
                "unauthenticated", f"A valid {HEADER} header is required.", 401
            )
        return view(*args, **kwargs)

    return wrapper
