"""The HTTP layer: blueprint, auth, validation, serialization, error envelope.

``create_app()`` (T01) calls :func:`register_blueprints` and nothing else in
this package.
"""

from __future__ import annotations

from app.api.errors import register_error_handlers
from app.api.routes import api_v1

__all__ = ["register_blueprints"]


def register_blueprints(app) -> None:
    """Attach every /api/v1 route to the Flask app. Called by create_app()."""
    app.register_blueprint(api_v1)
    register_error_handlers(app)
