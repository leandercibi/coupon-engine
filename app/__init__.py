"""Flask application factory."""

from __future__ import annotations

import logging

from flask import Flask

from app.config import Config

__all__ = ["create_app"]


def create_app(config: Config | None = None) -> Flask:
    """Build the Flask app.

    Loads ``.env`` when present, builds a :class:`Config` if one was not
    supplied, configures logging, and registers the API blueprints.

    The resolved Config is stored at ``app.config["APP_CONFIG"]`` — that is how
    the HTTP layer reads the API key and the reservation TTL, rather than
    reading ``os.environ`` itself.
    """
    if config is None:
        from dotenv import load_dotenv

        load_dotenv()
        config = Config.from_env()

    logging.basicConfig(level=config.log_level.upper())

    app = Flask(__name__)
    app.config["APP_CONFIG"] = config

    # Imported inside the function on purpose: app.api is owned by another task
    # and lands later, so importing this module must not depend on it.
    from app.api import register_blueprints

    register_blueprints(app)

    return app
