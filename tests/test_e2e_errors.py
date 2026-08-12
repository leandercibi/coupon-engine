"""One dedicated test per error code in the API contract's error table.

No test double stands in for anything here — every response is produced
by the real app against real Postgres.

The contract's table has fourteen rows; the contract's prose adds a fifteenth
code, `not_found`, for an unknown path without listing it in the table (a gap in
the document, not in the implementation — see `plan/reports/T07.md`). Every one
of the fifteen has exactly one test function below, and each asserts the status,
the `code`, and that `field` appears **only** on `invalid_field`.

`invalid_field` is one parametrized function rather than a dozen separate ones,
so that the "exactly one dedicated test per code" count stays honest while still
covering each documented way a body can be rejected.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text, update

from app.db import init_engine
from app.models import Usage, UsageStatus
from tests.conftest import utcnow

RESERVE = "/api/v1/coupons/reserve"
CONFIRM = "/api/v1/coupons/confirm"
CANCEL = "/api/v1/coupons/cancel"
COUPONS = "/api/v1/coupons"
RESERVATION = "/api/v1/reservations/{}"

MONEY_RE = re.compile(r"^\d+\.\d{2}$")

UNKNOWN_UUID = "00000000-0000-4000-8000-000000000000"


# --------------------------------------------------------------------------- #
# Local helpers (duplicated per e2e file rather than added to T04's conftest).
# --------------------------------------------------------------------------- #


def _fresh(session):
    session.rollback()
    session.expire_all()


def assert_error(response, status: int, code: str, *, field: str | None = None) -> dict:
    """Assert the whole error envelope, including `field`'s presence or absence."""
    assert response.status_code == status, (
        f"expected {status} {code}, got {response.status_code} "
        f"{response.get_data(as_text=True)!r}"
    )
    body = response.get_json()
    assert set(body) == {"error"}, f"envelope drift: {body}"
    error = body["error"]
    assert error["code"] == code, f"expected code {code!r}, got {error['code']!r}"
    assert isinstance(error["message"], str) and error["message"]
    if field is None:
        assert "field" not in error, (
            f"`field` must be omitted on {code}, got {error['field']!r}"
        )
        assert set(error) == {"code", "message"}
    else:
        assert error["field"] == field
        assert set(error) == {"code", "message", "field"}
    return error


def reserve(client, coupon, user_id: str, order_amount: str):
    return client.post(
        RESERVE,
        json={
            "coupon_id": str(coupon.coupon_id),
            "user_id": user_id,
            "order_amount": order_amount,
        },
    )


def lapse(session, reservation_id, *, minutes: int = 30) -> None:
    """Move a reservation's `expires_at` into the past. The clock is never waited on."""
    _fresh(session)
    session.execute(
        update(Usage)
        .where(Usage.usage_id == UUID(str(reservation_id)))
        .values(expires_at=utcnow() - timedelta(minutes=minutes))
    )
    session.commit()
    _fresh(session)


def usage_row(session, reservation_id) -> Usage:
    _fresh(session)
    row = session.get(Usage, UUID(str(reservation_id)))
    assert row is not None
    return row


# --------------------------------------------------------------------------- #
# 400 invalid_field
# --------------------------------------------------------------------------- #

# (label, method, path, kwargs-builder, expected field). The builder takes the
# coupon so a case can send a real coupon_id when the point is another field.
INVALID_FIELD_CASES = [
    ("more than two decimals", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "u", "order_amount": "12.345"}},
     "order_amount"),
    ("money as a JSON number", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "u", "order_amount": 250}},
     "order_amount"),
    ("order_amount not greater than zero", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "u", "order_amount": "0.00"}},
     "order_amount"),
    ("malformed coupon_id", "post", RESERVE,
     lambda c: {"json": {"coupon_id": "not-a-uuid", "user_id": "u", "order_amount": "200.00"}},
     "coupon_id"),
    ("missing user_id", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "order_amount": "200.00"}},
     "user_id"),
    ("empty user_id", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "", "order_amount": "200.00"}},
     "user_id"),
    ("over-long user_id", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "u" * 129, "order_amount": "200.00"}},
     "user_id"),
    ("unknown body field", "post", RESERVE,
     lambda c: {"json": {"coupon_id": str(c.coupon_id), "user_id": "u", "order_amount": "200.00", "currency": "EUR"}},
     "currency"),
    ("body is not an object", "post", RESERVE, lambda c: {"json": [1, 2, 3]}, "body"),
    ("no json content type", "post", RESERVE,
     lambda c: {"data": '{"coupon_id": "x"}', "content_type": "text/plain"},
     "content-type"),
    ("missing reservation_id on confirm", "post", CONFIRM,
     lambda c: {"json": {"usage_amount": "10.00"}}, "reservation_id"),
    ("unknown field on cancel", "post", CANCEL,
     lambda c: {"json": {"reservation_id": UNKNOWN_UUID, "reason": "changed mind"}},
     "reason"),
    ("malformed uuid in the path", "get", RESERVATION.format("nope"), lambda c: {},
     "reservation_id"),
    ("unknown query parameter", "get", COUPONS, lambda c: {"query_string": {"bogus": "1"}},
     "bogus"),
]


@pytest.mark.parametrize(
    ("method", "path", "build", "field"),
    [case[1:] for case in INVALID_FIELD_CASES],
    ids=[case[0] for case in INVALID_FIELD_CASES],
)
def test_invalid_field(client, make_coupon, method, path, build, field):
    coupon = make_coupon()

    response = getattr(client, method)(path, **build(coupon))

    assert_error(response, 400, "invalid_field", field=field)


# --------------------------------------------------------------------------- #
# 401 unauthenticated
# --------------------------------------------------------------------------- #


def test_unauthenticated(client, make_coupon):
    """Missing and wrong keys, on every route, before the body is looked at.

    Only one test client is used: Flask's client preserves the request context
    inside its `with` block, so interleaving `client` and `anon_client` in one
    test pops those contexts out of order. `api_key=None` omits the header
    exactly as `anon_client` does.
    """
    coupon = make_coupon()

    assert_error(client.get(COUPONS, api_key=None), 401, "unauthenticated")
    assert_error(client.get(COUPONS, api_key="wrong-key"), 401, "unauthenticated")
    # The key is checked before the body, so a request that is invalid in both
    # ways is still a 401.
    assert_error(
        client.post(RESERVE, data="}{ not json", content_type="text/plain", api_key=None),
        401,
        "unauthenticated",
    )
    # And auth applies to every route, not only the one above.
    for response in (
        client.post(RESERVE, json={"coupon_id": str(coupon.coupon_id)}, api_key=None),
        client.post(CONFIRM, json={}, api_key=None),
        client.post(CANCEL, json={}, api_key=None),
        client.get(RESERVATION.format(UNKNOWN_UUID), api_key=None),
    ):
        assert_error(response, 401, "unauthenticated")


# --------------------------------------------------------------------------- #
# 404
# --------------------------------------------------------------------------- #


def test_coupon_not_found(client, db_session):
    response = client.post(
        RESERVE,
        json={"coupon_id": UNKNOWN_UUID, "user_id": "u-404", "order_amount": "200.00"},
    )

    assert_error(response, 404, "coupon_not_found")
    _fresh(db_session)
    assert db_session.execute(text("SELECT count(*) FROM coupon_usage")).scalar() == 0


def test_reservation_not_found(client):
    missing = str(uuid4())

    assert_error(
        client.post(CONFIRM, json={"reservation_id": missing, "usage_amount": "1.00"}),
        404,
        "reservation_not_found",
    )
    assert_error(
        client.post(CANCEL, json={"reservation_id": missing}),
        404,
        "reservation_not_found",
    )
    assert_error(client.get(RESERVATION.format(missing)), 404, "reservation_not_found")


def test_not_found_for_an_unknown_path(client):
    """The contract's prose specifies this code; its error table omits it."""
    assert_error(client.get("/api/v1/no-such-thing"), 404, "not_found")
    assert_error(client.get("/"), 404, "not_found")


# --------------------------------------------------------------------------- #
# 409
# --------------------------------------------------------------------------- #


def test_coupon_inactive(client, inactive_coupon):
    assert_error(reserve(client, inactive_coupon, "u-inactive", "200.00"), 409, "coupon_inactive")


def test_coupon_expired(client, expired_coupon):
    assert_error(reserve(client, expired_coupon, "u-expired", "200.00"), 409, "coupon_expired")


def test_usage_limit_reached(client, exhausted_coupon):
    assert_error(
        reserve(client, exhausted_coupon, "u-limit", "200.00"), 409, "usage_limit_reached"
    )


def test_already_used_by_user(client, db_session, make_coupon):
    coupon = make_coupon()
    assert reserve(client, coupon, "u-twice", "200.00").status_code == 201

    assert_error(reserve(client, coupon, "u-twice", "200.00"), 409, "already_used_by_user")

    _fresh(db_session)
    assert (
        db_session.execute(
            text("SELECT count(*) FROM coupon_usage WHERE user_id = 'u-twice'")
        ).scalar()
        == 1
    ), "the rejected reserve must not have inserted a second row"


def test_reservation_not_pending(client, db_session, make_coupon):
    coupon = make_coupon()
    reserved = reserve(client, coupon, "u-notpending", "200.00").get_json()
    rid = reserved["reservation_id"]
    assert client.post(CONFIRM, json={"reservation_id": rid, "usage_amount": "40.00"}).status_code == 200

    assert_error(
        client.post(CONFIRM, json={"reservation_id": rid, "usage_amount": "40.00"}),
        409,
        "reservation_not_pending",
    )
    assert_error(
        client.post(CANCEL, json={"reservation_id": rid}), 409, "reservation_not_pending"
    )

    assert usage_row(db_session, rid).usage_status is UsageStatus.USED


def test_reservation_expired(client, db_session, make_coupon):
    coupon = make_coupon()
    reserved = reserve(client, coupon, "u-lapsed", "200.00").get_json()
    lapse(db_session, reserved["reservation_id"])

    response = client.post(
        CONFIRM,
        json={"reservation_id": reserved["reservation_id"], "usage_amount": "40.00"},
    )

    assert_error(response, 409, "reservation_expired")


def test_amount_mismatch(client, db_session, make_coupon):
    coupon = make_coupon()
    reserved = reserve(client, coupon, "u-mismatch", "200.00").get_json()
    assert reserved["discount_amount"] == "40.00"

    response = client.post(
        CONFIRM,
        json={"reservation_id": reserved["reservation_id"], "usage_amount": "39.99"},
    )

    assert_error(response, 409, "amount_mismatch")
    # The contract says the reservation is left pending so the caller may retry.
    assert usage_row(db_session, reserved["reservation_id"]).usage_status is (
        UsageStatus.PENDING
    )
    retry = client.post(
        CONFIRM,
        json={"reservation_id": reserved["reservation_id"], "usage_amount": "40.00"},
    )
    assert retry.status_code == 200
    assert retry.get_json()["usage_status"] == "used"


# --------------------------------------------------------------------------- #
# 422
# --------------------------------------------------------------------------- #


def test_order_below_minimum(client, db_session, make_coupon):
    coupon = make_coupon(min_order_amount=Decimal("100.00"))

    assert_error(reserve(client, coupon, "u-small", "99.99"), 422, "order_below_minimum")

    # Exactly at the minimum is allowed — the boundary is `<`, not `<=`.
    assert reserve(client, coupon, "u-exact", "100.00").status_code == 201
    _fresh(db_session)


def test_unsupported_coupon_type(client, free_shipping_coupon):
    assert_error(
        reserve(client, free_shipping_coupon, "u-freeship", "200.00"),
        422,
        "unsupported_coupon_type",
    )


# --------------------------------------------------------------------------- #
# 500 internal_error
# --------------------------------------------------------------------------- #


#: A Postgres schema that does not exist and is never created. Binding the
#: application's engine to it leaves every unqualified table name in a request
#: unresolvable, so the route raises a genuine `ProgrammingError` from the
#: server. Nothing is created, so nothing needs dropping.
ABSENT_SCHEMA = "coupon_test_t07b_absent"


def test_internal_error(client, db_session, make_coupon, test_config, test_schema):
    """An unhandled server fault yields the envelope and leaks nothing.

    The fault is real and comes from the database, not from a stand-in: for the
    duration of one request the application's engine is bound — through
    `app.db.init_engine`, the same public function `tests/conftest.py` binds it
    with — to a schema that holds no coupon-engine tables. The route's first
    statement therefore fails inside Postgres, `session_scope` rolls the
    transaction back, and T06's catch-all handler turns it into the `500`.

    This replaces T07's original trigger, an `order_amount` overflowing
    `NUMERIC(12,2)`, which ORCH-02 correctly made a `400 invalid_field`; that
    case now lives in `tests/test_api_contract.py`. See `plan/reports/T07b.md`.
    """
    coupon = make_coupon()
    url = test_config.test_database_url or test_config.database_url

    absent_engine = init_engine(test_config, url=url, schema=ABSENT_SCHEMA)
    try:
        response = client.post(
            RESERVE,
            json={
                "coupon_id": str(coupon.coupon_id),
                "user_id": "u-fault",
                "order_amount": "200.00",
            },
        )
    finally:
        init_engine(test_config, url=url, schema=test_schema)
        absent_engine.dispose()

    assert_error(response, 500, "internal_error")

    # Nothing about the failure escapes: no SQL, no table, no schema, no
    # connection string, no driver name, no traceback.
    body = response.get_data(as_text=True).lower()
    for leak in (
        "select",
        "insert",
        "coupon_details",
        "coupon_usage",
        "relation",
        "does not exist",
        "search_path",
        "schema",
        ABSENT_SCHEMA,
        test_schema,
        url,
        "postgres",
        "psycopg",
        "sqlalchemy",
        "programmingerror",
        "traceback",
        'file "',
        "app/",
    ):
        assert leak.lower() not in body, f"the 500 body leaks {leak!r}: {body}"

    # The same request, once the engine is back where it belongs, is a 201 —
    # so the 500 came from the fault and not from a permanently broken stack.
    assert reserve(client, coupon, "u-fault", "200.00").status_code == 201

    # And the failed request itself left nothing behind in the real schema.
    _fresh(db_session)
    assert (
        db_session.execute(
            text("SELECT count(*) FROM coupon_usage WHERE user_id = 'u-fault'")
        ).scalar()
        == 1
    ), "only the successful retry may have inserted a row"


# --------------------------------------------------------------------------- #
# Non-endpoint agreements
# --------------------------------------------------------------------------- #


def test_an_unsupported_method_is_405_without_the_envelope(client):
    """405 is Flask's own response — consumers must not expect the envelope."""
    response = client.get(RESERVE)

    assert response.status_code == 405
    assert response.content_type != "application/json; charset=utf-8"
    assert "error" not in response.get_data(as_text=True)


def test_field_is_absent_from_every_non_validation_error(
    client, make_coupon, inactive_coupon, free_shipping_coupon
):
    """One sweep over every non-400 error the API can produce on demand.

    `assert_error` already checks this per test; this collects them in one place
    so the contract's "`field` must be omitted otherwise" is asserted as the
    single rule it is rather than only as a side effect of thirteen tests.
    """
    coupon = make_coupon()
    reserved = reserve(client, coupon, "u-sweep", "200.00").get_json()
    responses = [
        client.get(COUPONS, api_key=None),
        client.post(RESERVE, json={"coupon_id": UNKNOWN_UUID, "user_id": "u", "order_amount": "200.00"}),
        client.post(CANCEL, json={"reservation_id": UNKNOWN_UUID}),
        reserve(client, inactive_coupon, "u-sweep", "200.00"),
        reserve(client, free_shipping_coupon, "u-sweep", "200.00"),
        reserve(client, coupon, "u-sweep", "200.00"),
        client.post(CONFIRM, json={"reservation_id": reserved["reservation_id"], "usage_amount": "1.00"}),
        client.get("/api/v1/nothing-here"),
    ]

    for response in responses:
        assert response.status_code >= 400
        error = response.get_json()["error"]
        assert error["code"] != "invalid_field"
        assert "field" not in error, f"{error['code']} carries a field key"
