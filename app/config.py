"""Environment configuration.

This module is the ONLY place in the application that reads ``os.environ``.
Every other module receives a :class:`Config` instance.

The variables, their defaults, and their required-ness are fixed by
``plan/contracts/config-contract.md`` (v2).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

__all__ = ["Config", "ConfigError"]

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


class ConfigError(Exception):
    """Raised when the environment cannot produce a usable :class:`Config`.

    The message always names the offending variable — a startup failure that
    does not say which variable is wrong costs more than it saves.
    """


def _get(env: dict[str, str], name: str, default: str | None) -> str | None:
    """Return ``name`` from ``env``, treating an empty/whitespace value as absent."""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _require(env: dict[str, str], name: str) -> str:
    value = _get(env, name, None)
    if value is None:
        raise ConfigError(
            f"{name} is required but is unset or empty. "
            f"Set it in your environment or in .env (see .env.example)."
        )
    return value


def _positive_int(env: dict[str, str], name: str, default: int) -> int:
    raw = _get(env, name, None)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a positive integer, got {raw!r}.") from None
    if value <= 0:
        raise ConfigError(f"{name} must be a positive integer, got {raw!r}.")
    return value


def _bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name, None)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ConfigError(f"{name} must be a boolean like 'true' or 'false', got {raw!r}.")


@dataclass(frozen=True)
class Config:
    """Every environment-derived setting the application has.

    ``test_database_url`` is the only optional-but-undefaulted field: it is
    needed by the pytest harness (T04), not by the running application, so its
    absence must not stop the app from booting.
    """

    database_url: str
    coupon_api_key: str
    test_database_url: str | None = None
    db_schema: str = "coupon"
    test_db_schema: str = "coupon_test"
    reservation_ttl_minutes: int = 15
    app_env: str = "development"
    log_level: str = "INFO"
    sql_echo: bool = False

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        """Build a Config from ``env`` (defaults to ``os.environ``).

        Raises :class:`ConfigError`, naming the variable, when a required
        variable is missing or empty or a value cannot be parsed. An empty
        string counts as missing — never as a silent default.
        """
        env = dict(os.environ if env is None else env)
        return cls(
            database_url=_require(env, "DATABASE_URL"),
            coupon_api_key=_require(env, "COUPON_API_KEY"),
            test_database_url=_get(env, "TEST_DATABASE_URL", None),
            db_schema=_get(env, "DB_SCHEMA", "coupon"),
            test_db_schema=_get(env, "TEST_DB_SCHEMA", "coupon_test"),
            reservation_ttl_minutes=_positive_int(env, "RESERVATION_TTL_MINUTES", 15),
            app_env=_get(env, "APP_ENV", "development"),
            log_level=_get(env, "LOG_LEVEL", "INFO"),
            sql_echo=_bool(env, "SQL_ECHO", False),
        )
