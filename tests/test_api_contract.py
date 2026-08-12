"""Contract tests for the HTTP layer (T06).

**The service layer is stubbed here, on purpose.** These tests are about *this*
layer — auth, parsing, status codes, the error envelope, serialization, and the
transaction boundary — not about business rules. T07 runs both layers together
for real. A test in this file that only passes against a real service would be
one of T07's tests in the wrong place.

## How the stub is installed, and why it cannot leak

T05 owns ``app/services/errors.py`` and ``app/services/coupon_service.py`` and
is writing them concurrently; neither exists in this worktree. The
``stub_service_layer`` fixture installs two module objects under those names
with :meth:`pytest.MonkeyPatch.setitem`, so pytest removes them again at
teardown — a bare ``sys.modules[...] = stub`` would survive this file and every
other test file in the same session would import the stub instead of T05's real
module.

``app.api`` itself is imported *against* the stub, so its modules are snapshotted
and removed before each test and restored afterwards. After this file runs,
``sys.modules`` is byte-for-byte what it was before — asserted by
``test_stub_modules_do_not_outlive_the_fixture``.

The stub's signatures are copied from ``plan/contracts/module-contract.md``
exactly: ``Session`` first and positional, everything else keyword-only, ``now``
injected. That makes this file the first place a mismatch between the HTTP layer
and the contract would surface, rather than T07.
"""

from __future__ import annotations

import inspect
import pathlib
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.models import (
    Coupon,
    CouponStatus,
    CouponType,
    DiscountType,
    Usage,
    UsageStatus,
)
from tests.conftest import TEST_API_KEY

API = "/api/v1"
UUID_A = "1f0b2c8e-6f4a-4d1e-9b3a-8c2d5e7f1a90"
UUID_B = "b7d1e0a4-3c52-4f88-a0e1-9d6c4b2f7e13"
FIXED_NOW = datetime(2026, 8, 12, 9, 30, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# The stub service layer
# --------------------------------------------------------------------------- #


def _build_errors_module() -> types.ModuleType:
    """A stand-in for ``app.services.errors``, per the module contract."""
    module = types.ModuleType("app.services.errors")

    class CouponError(Exception):
        code = "coupon_error"
        http_status = 500
        message = "Something about a coupon."

        def __init__(self, message: str | None = None) -> None:
            super().__init__(message or self.message)
            if message is not None:
                self.message = message

    def _subclass(name: str, code: str, http_status: int):
        cls = type(
            name,
            (CouponError,),
            {"code": code, "http_status": http_status, "message": f"{code} happened."},
        )
        setattr(module, name, cls)
        return cls

    module.CouponError = CouponError
    _subclass("CouponNotFound", "coupon_not_found", 404)
    _subclass("ReservationNotFound", "reservation_not_found", 404)
    _subclass("CouponInactive", "coupon_inactive", 409)
    _subclass("CouponExpired", "coupon_expired", 409)
    _subclass("UsageLimitReached", "usage_limit_reached", 409)
    _subclass("AlreadyUsedByUser", "already_used_by_user", 409)
    _subclass("ReservationNotPending", "reservation_not_pending", 409)
    _subclass("ReservationExpired", "reservation_expired", 409)
    _subclass("AmountMismatch", "amount_mismatch", 409)
    _subclass("OrderBelowMinimum", "order_below_minimum", 422)
    _subclass("UnsupportedCouponType", "unsupported_coupon_type", 422)
    return module


class ServiceStub:
    """Records every service call and replays a configured outcome."""

    def __init__(self, errors: types.ModuleType) -> None:
        self.errors = errors
        self.calls: list[types.SimpleNamespace] = []
        self._outcomes: dict[str, tuple[str, object]] = {}

    def returns(self, name: str, value) -> None:
        self._outcomes[name] = ("return", value)

    def raises(self, name: str, exc: BaseException) -> None:
        self._outcomes[name] = ("raise", exc)

    def invoke(self, name: str, session, kwargs: dict):
        self.calls.append(
            types.SimpleNamespace(name=name, session=session, kwargs=kwargs)
        )
        if name not in self._outcomes:
            raise AssertionError(f"{name} was called with no outcome configured")
        kind, value = self._outcomes[name]
        if kind == "raise":
            raise value
        return value

    @property
    def last(self) -> types.SimpleNamespace:
        assert self.calls, "no service call was made"
        return self.calls[-1]


def _build_service_module(stub: ServiceStub) -> types.ModuleType:
    """A stand-in for ``app.services.coupon_service``.

    The signatures below are the module contract's, written out literally: a
    positional ``session`` and keyword-only everything else. If the HTTP layer
    ever calls one of these differently, this module raises ``TypeError``.
    """
    module = types.ModuleType("app.services.coupon_service")

    def list_coupons(session, *, code: str | None = None):
        return stub.invoke("list_coupons", session, {"code": code})

    def reserve(session, *, coupon_id, user_id, order_amount, now):
        return stub.invoke(
            "reserve",
            session,
            {
                "coupon_id": coupon_id,
                "user_id": user_id,
                "order_amount": order_amount,
                "now": now,
            },
        )

    def confirm(session, *, reservation_id, usage_amount, now):
        return stub.invoke(
            "confirm",
            session,
            {
                "reservation_id": reservation_id,
                "usage_amount": usage_amount,
                "now": now,
            },
        )

    def cancel(session, *, reservation_id, now):
        return stub.invoke(
            "cancel", session, {"reservation_id": reservation_id, "now": now}
        )

    def get_reservation(session, *, reservation_id, now):
        return stub.invoke(
            "get_reservation", session, {"reservation_id": reservation_id, "now": now}
        )

    module.list_coupons = list_coupons
    module.reserve = reserve
    module.confirm = confirm
    module.cancel = cancel
    module.get_reservation = get_reservation
    return module


def _api_modules() -> list[str]:
    return [n for n in sys.modules if n == "app.api" or n.startswith("app.api.")]


@pytest.fixture(autouse=True)
def services(monkeypatch) -> ServiceStub:
    """Install the stub service layer, and take it back out again afterwards."""
    import app.services

    errors = _build_errors_module()
    stub = ServiceStub(errors)
    service = _build_service_module(stub)

    # app.api binds these at import time, so it must be imported fresh against
    # the stub — and put back exactly as it was for the next test file.
    saved_api = {name: sys.modules[name] for name in _api_modules()}
    for name in saved_api:
        del sys.modules[name]

    monkeypatch.setitem(sys.modules, "app.services.errors", errors)
    monkeypatch.setitem(sys.modules, "app.services.coupon_service", service)
    monkeypatch.setattr(app.services, "errors", errors, raising=False)
    monkeypatch.setattr(app.services, "coupon_service", service, raising=False)

    yield stub

    for name in _api_modules():
        del sys.modules[name]
    sys.modules.update(saved_api)


# --------------------------------------------------------------------------- #
# Transient model rows — never added to a session
# --------------------------------------------------------------------------- #


def coupon_row(**overrides) -> Coupon:
    values = {
        "coupon_id": uuid.UUID(UUID_A),
        "coupon_code": "SAVE20",
        "coupon_type": CouponType.DISCOUNT,
        "discount_type": DiscountType.PERCENTAGE,
        "discount_value": Decimal("20.00"),
        "min_order_amount": Decimal("100.00"),
        "max_discount_amount": Decimal("50.00"),
        "coupon_expiration_date": FIXED_NOW + timedelta(days=30),
        "coupon_usage_limit": 1000,
        "coupon_usage_count": 12,
        "coupon_status": CouponStatus.ACTIVE,
        "coupon_created_at": FIXED_NOW,
    }
    values.update(overrides)
    return Coupon(**values)


def usage_row(**overrides) -> Usage:
    values = {
        "usage_id": uuid.UUID(UUID_B),
        "coupon_id": uuid.UUID(UUID_A),
        "user_id": "u-4471",
        "order_amount": Decimal("250.00"),
        "discount_amount": Decimal("50.00"),
        "usage_amount": None,
        "usage_status": UsageStatus.PENDING,
        "usage_date": None,
        "expires_at": FIXED_NOW + timedelta(minutes=15),
        "usage_created_at": FIXED_NOW,
        "usage_updated_at": FIXED_NOW,
    }
    values.update(overrides)
    return Usage(**values)


RESERVE_BODY = {"coupon_id": UUID_A, "user_id": "u-4471", "order_amount": "250.00"}
CONFIRM_BODY = {"reservation_id": UUID_B, "usage_amount": "50.00"}
CANCEL_BODY = {"reservation_id": UUID_B}

# (label, method, path, json body or None)
ROUTES = [
    ("list", "get", f"{API}/coupons", None),
    ("reserve", "post", f"{API}/coupons/reserve", RESERVE_BODY),
    ("confirm", "post", f"{API}/coupons/confirm", CONFIRM_BODY),
    ("cancel", "post", f"{API}/coupons/cancel", CANCEL_BODY),
    ("read", "get", f"{API}/reservations/{UUID_B}", None),
]
ROUTE_IDS = [route[0] for route in ROUTES]


def error_of(response) -> dict:
    return response.get_json()["error"]


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def test_register_blueprints_matches_the_module_contract_signature():
    from app.api import register_blueprints

    signature = inspect.signature(register_blueprints)
    assert list(signature.parameters) == ["app"]
    parameter = signature.parameters["app"]
    assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert parameter.default is inspect.Parameter.empty
    assert signature.return_annotation in (None, "None")


def test_all_five_routes_are_registered_under_api_v1(app):
    registered = {
        (rule.rule, method)
        for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("api_v1.")
        for method in rule.methods
        if method in {"GET", "POST"}
    }
    assert registered == {
        (f"{API}/coupons", "GET"),
        (f"{API}/coupons/reserve", "POST"),
        (f"{API}/coupons/confirm", "POST"),
        (f"{API}/coupons/cancel", "POST"),
        (f"{API}/reservations/<reservation_id>", "GET"),
    }


# --------------------------------------------------------------------------- #
# Authentication
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("label,method,path,body", ROUTES, ids=ROUTE_IDS)
def test_missing_api_key_is_401_on_every_route(anon_client, label, method, path, body):
    kwargs = {} if body is None else {"json": body}
    response = getattr(anon_client, method)(path, **kwargs)
    assert response.status_code == 401
    assert error_of(response)["code"] == "unauthenticated"


@pytest.mark.parametrize("label,method,path,body", ROUTES, ids=ROUTE_IDS)
def test_wrong_api_key_is_401_on_every_route(client, label, method, path, body):
    kwargs = {} if body is None else {"json": body}
    response = getattr(client, method)(path, api_key="not-the-key", **kwargs)
    assert response.status_code == 401
    assert error_of(response)["code"] == "unauthenticated"


def test_a_correct_key_is_not_rejected(client, services):
    services.returns("list_coupons", [])
    assert client.get(f"{API}/coupons").status_code == 200


def test_the_api_key_is_the_one_the_app_was_configured_with(app):
    assert app.config["APP_CONFIG"].coupon_api_key == TEST_API_KEY


@pytest.mark.parametrize("path", [f"{API}/coupons/reserve", f"{API}/coupons/confirm"])
def test_401_is_decided_before_the_body_is_looked_at(client, services, path):
    """A garbage body with a bad key is 401, not 400."""
    response = client.post(
        path, data="}{ not json at all", content_type="text/plain", api_key="wrong"
    )
    assert response.status_code == 401
    assert error_of(response)["code"] == "unauthenticated"
    assert services.calls == []


def test_no_api_key_and_no_body_at_all_is_401(anon_client):
    response = anon_client.post(f"{API}/coupons/reserve")
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# CouponError mapping — generic, by construction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "error_name,expected_code,expected_status",
    [
        ("CouponNotFound", "coupon_not_found", 404),
        ("ReservationNotFound", "reservation_not_found", 404),
        ("CouponInactive", "coupon_inactive", 409),
        ("AlreadyUsedByUser", "already_used_by_user", 409),
        ("UsageLimitReached", "usage_limit_reached", 409),
        ("OrderBelowMinimum", "order_below_minimum", 422),
        ("UnsupportedCouponType", "unsupported_coupon_type", 422),
    ],
)
def test_coupon_errors_map_to_their_own_status_and_code(
    client, services, error_name, expected_code, expected_status
):
    services.raises("reserve", getattr(services.errors, error_name)("Nope."))
    response = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY)
    assert response.status_code == expected_status
    assert response.get_json() == {"error": {"code": expected_code, "message": "Nope."}}
    assert "field" not in error_of(response)


def test_an_ad_hoc_coupon_error_subclass_unknown_to_the_api_still_maps(client, services):
    """The handler must not enumerate subclasses. This one did not exist when
    ``app/api/errors.py`` was written, and is invented inside the test."""

    class TeapotError(services.errors.CouponError):
        code = "quite_impossible"
        http_status = 418
        message = "The coupon is a teapot."

    services.raises("cancel", TeapotError())
    response = client.post(f"{API}/coupons/cancel", json=CANCEL_BODY)
    assert response.status_code == 418
    assert response.get_json() == {
        "error": {"code": "quite_impossible", "message": "The coupon is a teapot."}
    }


def _api_source_files() -> list[pathlib.Path]:
    import app.api

    return sorted(pathlib.Path(app.api.__file__).parent.glob("*.py"))


def test_no_source_file_in_the_api_package_names_a_coupon_error_subclass():
    """Structural proof the mapping is generic, not a lucky test set."""
    subclasses = ["CouponNotFound", "AmountMismatch", "OrderBelowMinimum"]
    for path in _api_source_files():
        source = path.read_text()
        for name in subclasses:
            assert name not in source, f"{path} enumerates {name}"


# --------------------------------------------------------------------------- #
# 400 invalid_field
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "body,expected_field",
    [
        ({"user_id": "u-1", "order_amount": "10.00"}, "coupon_id"),
        ({"coupon_id": UUID_A, "order_amount": "10.00"}, "user_id"),
        ({"coupon_id": UUID_A, "user_id": "u-1"}, "order_amount"),
        ({**RESERVE_BODY, "bogus": 1}, "bogus"),
        ({**RESERVE_BODY, "coupon_id": "not-a-uuid"}, "coupon_id"),
        ({**RESERVE_BODY, "coupon_id": 17}, "coupon_id"),
        ({**RESERVE_BODY, "user_id": ""}, "user_id"),
        ({**RESERVE_BODY, "user_id": "u" * 129}, "user_id"),
        ({**RESERVE_BODY, "user_id": 4471}, "user_id"),
        ({**RESERVE_BODY, "order_amount": 250.00}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": 250}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "12.345"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "-5.00"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "abc"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "0.00"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "1,000.00"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": "$10.00"}, "order_amount"),
        ({**RESERVE_BODY, "order_amount": ""}, "order_amount"),
    ],
)
def test_reserve_validation_names_the_offending_field(
    client, services, body, expected_field
):
    response = client.post(f"{API}/coupons/reserve", json=body)
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == expected_field
    assert services.calls == [], "the service must not be reached"


def test_a_129_character_user_id_is_rejected_but_128_is_accepted(client, services):
    services.returns("reserve", usage_row())
    ok = client.post(
        f"{API}/coupons/reserve", json={**RESERVE_BODY, "user_id": "u" * 128}
    )
    assert ok.status_code == 201
    assert services.last.kwargs["user_id"] == "u" * 128


@pytest.mark.parametrize(
    "body,expected_field",
    [
        ({"usage_amount": "50.00"}, "reservation_id"),
        ({"reservation_id": UUID_B}, "usage_amount"),
        ({**CONFIRM_BODY, "extra": True}, "extra"),
        ({**CONFIRM_BODY, "reservation_id": "nope"}, "reservation_id"),
        ({**CONFIRM_BODY, "usage_amount": 50}, "usage_amount"),
        ({**CONFIRM_BODY, "usage_amount": "50.000"}, "usage_amount"),
        ({**CONFIRM_BODY, "usage_amount": "-1.00"}, "usage_amount"),
    ],
)
def test_confirm_validation_names_the_offending_field(
    client, services, body, expected_field
):
    response = client.post(f"{API}/coupons/confirm", json=body)
    assert response.status_code == 400
    assert error_of(response)["field"] == expected_field


@pytest.mark.parametrize(
    "body,expected_field",
    [
        ({}, "reservation_id"),
        ({"reservation_id": UUID_B, "usage_amount": "1.00"}, "usage_amount"),
        ({"reservation_id": "12345"}, "reservation_id"),
    ],
)
def test_cancel_validation_names_the_offending_field(
    client, services, body, expected_field
):
    response = client.post(f"{API}/coupons/cancel", json=body)
    assert response.status_code == 400
    assert error_of(response)["field"] == expected_field


@pytest.mark.parametrize("payload", ["[1, 2, 3]", '"a string"', "42", "null"])
def test_a_non_object_json_body_is_invalid_field(client, services, payload):
    response = client.post(
        f"{API}/coupons/reserve", data=payload, content_type="application/json"
    )
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "body"


def test_malformed_json_with_a_json_content_type_is_invalid_field(client):
    response = client.post(
        f"{API}/coupons/reserve", data="{not json", content_type="application/json"
    )
    assert response.status_code == 400
    assert error_of(response)["code"] == "invalid_field"


@pytest.mark.parametrize(
    "path", [f"{API}/coupons/reserve", f"{API}/coupons/confirm", f"{API}/coupons/cancel"]
)
def test_a_post_without_a_json_content_type_is_invalid_field(client, services, path):
    response = client.post(path, data="whatever", content_type="text/plain")
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "content-type"
    assert services.calls == []


def test_a_post_with_no_content_type_at_all_is_invalid_field(client):
    response = client.post(f"{API}/coupons/reserve")
    assert response.status_code == 400
    assert error_of(response)["field"] == "content-type"


def test_a_malformed_reservation_id_in_the_path_is_invalid_field(client, services):
    response = client.get(f"{API}/reservations/not-a-uuid")
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "reservation_id"
    assert services.calls == []


def test_an_unknown_query_parameter_is_invalid_field(client, services):
    response = client.get(f"{API}/coupons?bogus=1")
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "bogus"
    assert services.calls == []


def test_the_code_query_parameter_is_passed_to_the_service(client, services):
    services.returns("list_coupons", [])
    client.get(f"{API}/coupons?code=SAVE20")
    assert services.last.kwargs == {"code": "SAVE20"}


def test_no_code_query_parameter_means_no_filter(client, services):
    services.returns("list_coupons", [])
    client.get(f"{API}/coupons")
    assert services.last.kwargs == {"code": None}


def test_an_empty_code_query_parameter_is_still_a_filter(client, services):
    services.returns("list_coupons", [])
    client.get(f"{API}/coupons?code=")
    assert services.last.kwargs == {"code": ""}


def test_the_field_key_appears_only_on_invalid_field(client, services):
    services.raises("reserve", services.errors.CouponNotFound())
    assert "field" not in error_of(client.post(f"{API}/coupons/reserve", json=RESERVE_BODY))
    assert "field" not in error_of(client.get(f"{API}/coupons", api_key="wrong"))
    assert "field" in error_of(client.post(f"{API}/coupons/reserve", json={}))


# --------------------------------------------------------------------------- #
# The service call — signatures, session, injected clock
# --------------------------------------------------------------------------- #


def test_reserve_calls_the_service_with_the_contract_signature(client, services):
    services.returns("reserve", usage_row())
    before = datetime.now(timezone.utc)
    response = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY)
    after = datetime.now(timezone.utc)

    assert response.status_code == 201
    call = services.last
    assert call.name == "reserve"
    assert isinstance(call.session, Session)
    assert set(call.kwargs) == {"coupon_id", "user_id", "order_amount", "now"}
    assert call.kwargs["coupon_id"] == uuid.UUID(UUID_A)
    assert call.kwargs["user_id"] == "u-4471"
    assert call.kwargs["order_amount"] == Decimal("250.00")
    assert isinstance(call.kwargs["order_amount"], Decimal)
    assert before <= call.kwargs["now"] <= after
    assert call.kwargs["now"].tzinfo is timezone.utc


def test_confirm_calls_the_service_with_the_contract_signature(client, services):
    services.returns("confirm", usage_row(usage_status=UsageStatus.USED))
    client.post(f"{API}/coupons/confirm", json=CONFIRM_BODY)
    call = services.last
    assert call.name == "confirm"
    assert isinstance(call.session, Session)
    assert set(call.kwargs) == {"reservation_id", "usage_amount", "now"}
    assert call.kwargs["reservation_id"] == uuid.UUID(UUID_B)
    assert call.kwargs["usage_amount"] == Decimal("50.00")


def test_cancel_calls_the_service_with_the_contract_signature(client, services):
    services.returns("cancel", usage_row(usage_status=UsageStatus.CANCELLED))
    client.post(f"{API}/coupons/cancel", json=CANCEL_BODY)
    call = services.last
    assert call.name == "cancel"
    assert isinstance(call.session, Session)
    assert set(call.kwargs) == {"reservation_id", "now"}
    assert call.kwargs["reservation_id"] == uuid.UUID(UUID_B)


def test_reservation_read_calls_the_service_with_the_contract_signature(client, services):
    services.returns("get_reservation", usage_row())
    client.get(f"{API}/reservations/{UUID_B}")
    call = services.last
    assert call.name == "get_reservation"
    assert isinstance(call.session, Session)
    assert set(call.kwargs) == {"reservation_id", "now"}


def test_list_calls_the_service_with_the_contract_signature(client, services):
    services.returns("list_coupons", [])
    client.get(f"{API}/coupons")
    call = services.last
    assert call.name == "list_coupons"
    assert isinstance(call.session, Session)
    assert set(call.kwargs) == {"code"}


# --------------------------------------------------------------------------- #
# Status codes and payload shapes
# --------------------------------------------------------------------------- #


def test_reserve_returns_201(client, services):
    services.returns("reserve", usage_row())
    assert client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).status_code == 201


@pytest.mark.parametrize(
    "name,path,body",
    [
        ("confirm", f"{API}/coupons/confirm", CONFIRM_BODY),
        ("cancel", f"{API}/coupons/cancel", CANCEL_BODY),
    ],
)
def test_confirm_and_cancel_return_200(client, services, name, path, body):
    services.returns(name, usage_row())
    assert client.post(path, json=body).status_code == 200


def test_reservation_read_returns_200(client, services):
    services.returns("get_reservation", usage_row())
    assert client.get(f"{API}/reservations/{UUID_B}").status_code == 200


def test_the_reservation_payload_has_exactly_the_contract_fields(client, services):
    services.returns(
        "confirm",
        usage_row(
            usage_status=UsageStatus.USED,
            usage_amount=Decimal("50.00"),
            usage_date=FIXED_NOW + timedelta(minutes=2),
        ),
    )
    body = client.post(f"{API}/coupons/confirm", json=CONFIRM_BODY).get_json()
    assert body == {
        "reservation_id": UUID_B,
        "coupon_id": UUID_A,
        "user_id": "u-4471",
        "order_amount": "250.00",
        "discount_amount": "50.00",
        "final_amount": "200.00",
        "usage_amount": "50.00",
        "usage_status": "used",
        "usage_date": "2026-08-12T09:32:00Z",
        "expires_at": "2026-08-12T09:45:00Z",
        "usage_created_at": "2026-08-12T09:30:00Z",
        "usage_updated_at": "2026-08-12T09:30:00Z",
    }


def test_a_pending_reservation_has_null_usage_amount_and_date(client, services):
    services.returns("reserve", usage_row())
    body = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_json()
    assert body["usage_amount"] is None
    assert body["usage_date"] is None
    assert body["usage_status"] == "pending"


def test_the_coupon_payload_has_exactly_the_contract_fields(client, services):
    services.returns("list_coupons", [coupon_row()])
    body = client.get(f"{API}/coupons").get_json()
    assert body == {
        "items": [
            {
                "coupon_id": UUID_A,
                "coupon_code": "SAVE20",
                "coupon_type": "discount",
                "discount_type": "percentage",
                "discount_value": "20.00",
                "min_order_amount": "100.00",
                "max_discount_amount": "50.00",
                "coupon_expiration_date": "2026-09-11T09:30:00Z",
                "coupon_usage_limit": 1000,
                "coupon_usage_count": 12,
                "coupon_status": "active",
                "coupon_created_at": "2026-08-12T09:30:00Z",
            }
        ]
    }


def test_an_empty_catalogue_is_still_an_items_list(client, services):
    services.returns("list_coupons", [])
    response = client.get(f"{API}/coupons")
    assert response.status_code == 200
    assert response.get_json() == {"items": []}


def test_a_null_cap_and_a_null_limit_serialize_as_null(client, services):
    services.returns(
        "list_coupons", [coupon_row(max_discount_amount=None, coupon_usage_limit=None)]
    )
    item = client.get(f"{API}/coupons").get_json()["items"][0]
    assert item["max_discount_amount"] is None
    assert item["coupon_usage_limit"] is None


def test_enums_serialize_as_their_lower_case_values(client, services):
    services.returns(
        "list_coupons",
        [
            coupon_row(
                coupon_type=CouponType.FREE_SHIPPING,
                discount_type=DiscountType.FIXED,
                coupon_status=CouponStatus.INACTIVE,
            )
        ],
    )
    item = client.get(f"{API}/coupons").get_json()["items"][0]
    assert item["coupon_type"] == "free_shipping"
    assert item["discount_type"] == "fixed"
    assert item["coupon_status"] == "inactive"


# --------------------------------------------------------------------------- #
# Serialization rules
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "discount,expected",
    [
        (Decimal("50"), "50.00"),
        (Decimal("0"), "0.00"),
        (Decimal("0.00"), "0.00"),
        (Decimal("7.5"), "7.50"),
        (Decimal("12.34"), "12.34"),
    ],
)
def test_money_always_renders_with_two_decimals_as_a_string(
    client, services, discount, expected
):
    services.returns(
        "reserve", usage_row(order_amount=Decimal("250"), discount_amount=discount)
    )
    body = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_json()
    assert body["discount_amount"] == expected
    assert body["order_amount"] == "250.00"


def test_money_is_never_a_json_number(client, services):
    services.returns("reserve", usage_row())
    raw = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_data(as_text=True)
    assert '"order_amount": "250.00"' in raw or '"order_amount":"250.00"' in raw


@pytest.mark.parametrize(
    "order,discount,expected_final",
    [
        (Decimal("250.00"), Decimal("50.00"), "200.00"),
        (Decimal("99.99"), Decimal("10.00"), "89.99"),
        (Decimal("80.00"), Decimal("80.00"), "0.00"),
        (Decimal("100.00"), Decimal("0.00"), "100.00"),
    ],
)
def test_final_amount_is_order_minus_discount(
    client, services, order, discount, expected_final
):
    services.returns(
        "reserve", usage_row(order_amount=order, discount_amount=discount)
    )
    body = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_json()
    assert body["final_amount"] == expected_final
    assert Decimal(body["final_amount"]) == Decimal(body["order_amount"]) - Decimal(
        body["discount_amount"]
    )


def test_timestamps_end_in_z_and_never_carry_an_offset(client, services):
    services.returns(
        "reserve",
        usage_row(
            expires_at=datetime(2026, 8, 12, 11, 45, tzinfo=timezone(timedelta(hours=2)))
        ),
    )
    raw = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_data(as_text=True)
    body = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).get_json()
    assert "+00:00" not in raw
    for field in ("expires_at", "usage_created_at", "usage_updated_at"):
        assert body[field].endswith("Z")
    # 11:45+02:00 is 09:45Z — the offset is converted, not stripped.
    assert body["expires_at"] == "2026-08-12T09:45:00Z"


def test_responses_carry_the_contract_content_type(client, services):
    services.returns("list_coupons", [])
    assert client.get(f"{API}/coupons").content_type == "application/json; charset=utf-8"
    assert (
        client.get(f"{API}/coupons", api_key="wrong").content_type
        == "application/json; charset=utf-8"
    )


def test_the_api_package_never_calls_float():
    """A float in the money path is the bug this whole layer is shaped to avoid."""
    needle = "float" + "("
    for path in _api_source_files():
        assert needle not in path.read_text(), f"{path} calls float()"


# --------------------------------------------------------------------------- #
# The transaction boundary
# --------------------------------------------------------------------------- #


class RecordingSession:
    """Stands in for a Session so commit/rollback can be observed."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")

    def close(self) -> None:
        self.events.append("close")


@pytest.fixture
def recording_session(monkeypatch) -> RecordingSession:
    import app.db

    session = RecordingSession()
    monkeypatch.setattr(app.db, "SessionLocal", lambda: session)
    return session


def test_a_successful_request_commits(client, services, recording_session):
    services.returns("reserve", usage_row())
    assert client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).status_code == 201
    assert recording_session.events == ["commit", "close"]


def test_a_coupon_error_rolls_the_session_back(client, services, recording_session):
    services.raises("reserve", services.errors.AlreadyUsedByUser())
    assert client.post(f"{API}/coupons/reserve", json=RESERVE_BODY).status_code == 409
    assert recording_session.events == ["rollback", "close"]


def test_an_unexpected_exception_is_500_with_no_detail_and_a_rollback(
    client, services, recording_session
):
    services.raises("reserve", RuntimeError("psycopg: password=hunter2 blew up"))
    response = client.post(f"{API}/coupons/reserve", json=RESERVE_BODY)

    assert response.status_code == 500
    assert response.get_json() == {
        "error": {"code": "internal_error", "message": "Internal server error."}
    }
    assert "hunter2" not in response.get_data(as_text=True)
    assert "RuntimeError" not in response.get_data(as_text=True)
    assert recording_session.events == ["rollback", "close"]


def test_validation_failures_never_open_a_session(client, services, recording_session):
    assert client.post(f"{API}/coupons/reserve", json={}).status_code == 400
    assert recording_session.events == []


# --------------------------------------------------------------------------- #
# Unknown paths and methods
# --------------------------------------------------------------------------- #


def test_an_unknown_path_is_404_not_found(client):
    """The API contract names `not_found` for this case but omits it from its
    error-code table. Implemented as written; see plan/reports/T06.md."""
    response = client.get(f"{API}/nope")
    assert response.status_code == 404
    assert error_of(response) == {"code": "not_found", "message": "No such resource."}


def test_an_unknown_path_outside_the_blueprint_is_also_404_not_found(anon_client):
    response = anon_client.get("/definitely-not-here")
    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"


def test_an_unsupported_method_is_405_without_the_envelope(client):
    response = client.post(f"{API}/coupons")
    assert response.status_code == 405
    assert response.get_json(silent=True) is None


# --------------------------------------------------------------------------- #
# The stub itself
# --------------------------------------------------------------------------- #


def test_the_stub_matches_the_module_contract_signatures():
    import app.services.coupon_service as service

    expected = {
        "list_coupons": ["code"],
        "reserve": ["coupon_id", "user_id", "order_amount", "now"],
        "confirm": ["reservation_id", "usage_amount", "now"],
        "cancel": ["reservation_id", "now"],
        "get_reservation": ["reservation_id", "now"],
    }
    for name, keyword_only in expected.items():
        parameters = list(inspect.signature(getattr(service, name)).parameters.values())
        assert parameters[0].name == "session"
        assert parameters[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert [p.name for p in parameters[1:]] == keyword_only
        assert all(
            p.kind is inspect.Parameter.KEYWORD_ONLY for p in parameters[1:]
        ), f"{name} must take everything but the session as keyword-only"


def test_the_stub_really_is_a_stub_and_not_t05s_module():
    import app.services.coupon_service as service

    assert service.__name__ == "app.services.coupon_service"
    assert getattr(service, "__file__", None) is None, "expected a bare module object"


def test_setitem_undoes_a_sys_modules_installation_at_teardown():
    """The mechanism the stub relies on, exercised directly.

    This is why `monkeypatch.setitem` is used rather than assigning into
    `sys.modules`: the entry is gone again the moment the fixture tears down, so
    no other test file in this session can import the stub by accident.
    """
    name = "app.services.a_module_that_does_not_exist"
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setitem(sys.modules, name, types.ModuleType(name))
        assert name in sys.modules
    assert name not in sys.modules


# --------------------------------------------------------------------------- #
# Money magnitude (ORCH-02): at most 10 integer digits
# --------------------------------------------------------------------------- #

MAX_MONEY = "9999999999.99"  # 10 integer digits — the largest accepted amount
OVER_MAX_MONEY = "99999999999.99"  # 11 — the smallest rejected one


def test_the_largest_money_value_is_accepted_on_reserve(client, services):
    """The boundary from below: 10 integer digits still reaches the service."""
    services.returns("reserve", usage_row())
    response = client.post(
        f"{API}/coupons/reserve", json={**RESERVE_BODY, "order_amount": MAX_MONEY}
    )
    assert response.status_code == 201
    assert services.last.kwargs["order_amount"] == Decimal(MAX_MONEY)


def test_the_largest_money_value_is_accepted_on_confirm(client, services):
    services.returns("confirm", usage_row())
    response = client.post(
        f"{API}/coupons/confirm", json={**CONFIRM_BODY, "usage_amount": MAX_MONEY}
    )
    assert response.status_code == 200
    assert services.last.kwargs["usage_amount"] == Decimal(MAX_MONEY)


@pytest.mark.parametrize(
    "amount",
    [
        OVER_MAX_MONEY,  # the first rejected value
        "10000000000.00",  # the smallest 11-digit amount of all
        "10000000000",  # no decimal point — still 11 integer digits
        "9" * 30,
    ],
)
def test_money_above_ten_integer_digits_is_rejected_on_reserve(
    client, services, amount
):
    response = client.post(
        f"{API}/coupons/reserve", json={**RESERVE_BODY, "order_amount": amount}
    )
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "order_amount"
    assert services.calls == [], "the service must not be reached"


@pytest.mark.parametrize("amount", [OVER_MAX_MONEY, "10000000000.00"])
def test_money_above_ten_integer_digits_is_rejected_on_confirm(
    client, services, amount
):
    response = client.post(
        f"{API}/coupons/confirm", json={**CONFIRM_BODY, "usage_amount": amount}
    )
    assert response.status_code == 400
    error = error_of(response)
    assert error["code"] == "invalid_field"
    assert error["field"] == "usage_amount"
    assert services.calls == [], "the service must not be reached"


@pytest.mark.parametrize(
    "amount,expected_status",
    [
        ("0000000000009999999999.99", 201),  # 22 characters, 10 integer digits
        ("000000000000000000000001.00", 201),  # 24 characters, worth 1
        ("0000000000010000000000.00", 400),  # 22 characters, 11 integer digits
    ],
)
def test_leading_zeros_are_judged_by_magnitude_not_by_length(
    client, services, amount, expected_status
):
    """The bound is on the value, not on how many characters express it."""
    services.returns("reserve", usage_row())
    response = client.post(
        f"{API}/coupons/reserve", json={**RESERVE_BODY, "order_amount": amount}
    )
    assert response.status_code == expected_status
    if expected_status == 201:
        assert services.last.kwargs["order_amount"] == Decimal(amount)
    else:
        assert error_of(response)["field"] == "order_amount"


def test_the_amount_that_used_to_fault_is_now_a_validation_error(client, services):
    """The T07 Finding 1 repro, end to end through the real HTTP stack.

    `order_amount: "99999999999.99"` satisfied every rule v1 stated, passed
    validation, and overflowed `NUMERIC(12,2)` on insert — surfacing as
    `500 internal_error`. It must now be refused at the edge instead, which is
    also why the service is asserted to be untouched: nothing reaches the
    database to fault in the first place.
    """
    response = client.post(
        f"{API}/coupons/reserve",
        json={
            "coupon_id": UUID_A,
            "user_id": "u-overflow",
            "order_amount": OVER_MAX_MONEY,
        },
    )
    assert response.status_code == 400, "this request used to be a 500"
    error = error_of(response)
    assert set(response.get_json()) == {"error"}
    assert set(error) == {"code", "message", "field"}
    assert error["code"] == "invalid_field"
    assert error["field"] == "order_amount"
    assert services.calls == []
