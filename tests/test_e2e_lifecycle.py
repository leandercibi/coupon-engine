"""End-to-end happy paths: real Flask app → real service → real Postgres.

No test double of any kind stands in for the app, the service, or the
database in this file. Every request goes
through T04's Flask test client into T06's blueprint, T05's service, and T02's
tables, and every assertion about state is a read of the database on a second
connection (`db_session`) rather than a re-read of the response.

The oracle is `plan/contracts/api-contract.md`. Where the contract and the code
disagree the contract wins and the test fails — see `plan/reports/T07.md`.

Two mechanics worth knowing before reading on:

* `db_session` is a different connection from the one serving the request, and
  it holds an open transaction. `_fresh` ends that transaction and drops the
  identity map so a state assertion sees what the request actually committed.
* Time is not slept. A reservation is made to lapse by moving its `expires_at`
  into the past with a real `UPDATE` — the same arrangement `make_usage`
  performs, applied to a row the API created.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text, update

from app.models import Coupon, CouponStatus, DiscountType, Usage, UsageStatus
from tests.conftest import utcnow

RESERVE = "/api/v1/coupons/reserve"
CONFIRM = "/api/v1/coupons/confirm"
CANCEL = "/api/v1/coupons/cancel"
COUPONS = "/api/v1/coupons"
RESERVATION = "/api/v1/reservations/{}"

MONEY_RE = re.compile(r"^\d+\.\d{2}$")

#: Exactly the keys the contract's `Reservation` type declares.
RESERVATION_KEYS = {
    "reservation_id",
    "coupon_id",
    "user_id",
    "order_amount",
    "discount_amount",
    "final_amount",
    "usage_amount",
    "usage_status",
    "usage_date",
    "expires_at",
    "usage_created_at",
    "usage_updated_at",
}

#: Exactly the keys the contract's `Coupon` type declares.
COUPON_KEYS = {
    "coupon_id",
    "coupon_code",
    "coupon_type",
    "discount_type",
    "discount_value",
    "min_order_amount",
    "max_discount_amount",
    "coupon_expiration_date",
    "coupon_usage_limit",
    "coupon_usage_count",
    "coupon_status",
    "coupon_created_at",
}


# --------------------------------------------------------------------------- #
# Local helpers. Deliberately duplicated in the three e2e files rather than
# added to tests/conftest.py, which T04 owns.
# --------------------------------------------------------------------------- #


def _fresh(session):
    """End `session`'s transaction and forget every loaded attribute.

    Without this a state assertion can read a snapshot taken before the request
    committed, or an identity-mapped object holding pre-request values.
    """
    session.rollback()
    session.expire_all()


def assert_money(value: str, field: str) -> None:
    assert isinstance(value, str), f"{field} must be a JSON string, got {type(value)}"
    assert MONEY_RE.match(value), f"{field}={value!r} is not exactly 2 decimal places"


def assert_timestamp(value: str, field: str) -> None:
    assert isinstance(value, str), f"{field} must be a JSON string, got {type(value)}"
    assert value.endswith("Z"), f"{field}={value!r} does not end in Z"
    assert "+00:00" not in value, f"{field}={value!r} leaks a numeric offset"


def assert_reservation_shape(body: dict) -> dict:
    """Every contract-level invariant of a `Reservation` payload."""
    assert set(body) == RESERVATION_KEYS, f"key drift: {set(body) ^ RESERVATION_KEYS}"
    for field in ("order_amount", "discount_amount", "final_amount"):
        assert_money(body[field], field)
    if body["usage_amount"] is not None:
        assert_money(body["usage_amount"], "usage_amount")
    for field in ("expires_at", "usage_created_at", "usage_updated_at"):
        assert_timestamp(body[field], field)
    if body["usage_date"] is not None:
        assert_timestamp(body["usage_date"], "usage_date")
    assert Decimal(body["final_amount"]) == Decimal(body["order_amount"]) - Decimal(
        body["discount_amount"]
    ), "final_amount is not order_amount - discount_amount"
    UUID(body["reservation_id"])
    UUID(body["coupon_id"])
    return body


def assert_coupon_shape(body: dict) -> dict:
    assert set(body) == COUPON_KEYS, f"key drift: {set(body) ^ COUPON_KEYS}"
    for field in ("discount_value", "min_order_amount"):
        assert_money(body[field], field)
    if body["max_discount_amount"] is not None:
        assert_money(body["max_discount_amount"], "max_discount_amount")
    for field in ("coupon_expiration_date", "coupon_created_at"):
        assert_timestamp(body[field], field)
    assert isinstance(body["coupon_usage_count"], int)
    assert body["coupon_usage_limit"] is None or isinstance(
        body["coupon_usage_limit"], int
    )
    return body


def assert_counter_invariant(session) -> None:
    """`coupon_usage_count == count(usage WHERE status IN (pending, used))`."""
    _fresh(session)
    rows = session.execute(
        text(
            """
            SELECT c.coupon_id,
                   c.coupon_code,
                   c.coupon_usage_count AS counter,
                   (SELECT count(*) FROM coupon_usage u
                     WHERE u.coupon_id = c.coupon_id
                       AND u.usage_status IN ('pending', 'used')) AS active
              FROM coupon_details c
            """
        )
    ).all()
    assert rows, "no coupons in the database — the invariant check proves nothing"
    for row in rows:
        assert row.counter == row.active, (
            f"{row.coupon_code}: coupon_usage_count={row.counter} but "
            f"{row.active} pending/used usage rows"
        )


def usage_row(session, reservation_id) -> Usage:
    _fresh(session)
    row = session.get(Usage, UUID(str(reservation_id)))
    assert row is not None, f"no coupon_usage row for {reservation_id}"
    return row


def coupon_row(session, coupon_id) -> Coupon:
    _fresh(session)
    row = session.get(Coupon, UUID(str(coupon_id)))
    assert row is not None
    return row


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


def reserve(client, coupon, user_id: str, order_amount: str):
    return client.post(
        RESERVE,
        json={
            "coupon_id": str(coupon.coupon_id),
            "user_id": user_id,
            "order_amount": order_amount,
        },
    )


# --------------------------------------------------------------------------- #
# GET /coupons
# --------------------------------------------------------------------------- #


def test_list_returns_active_unexpired_coupons_only(
    client, db_session, make_coupon, expired_coupon, inactive_coupon
):
    live = make_coupon(coupon_code="LIVE")

    response = client.get(COUPONS)

    assert response.status_code == 200
    body = response.get_json()
    assert set(body) == {"items"}
    codes = {item["coupon_code"] for item in body["items"]}
    assert codes == {"LIVE"}, "an inactive or expired coupon leaked into the list"
    assert_coupon_shape(body["items"][0])
    assert body["items"][0]["coupon_id"] == str(live.coupon_id)

    # The two hidden rows really are in the database — the filter did the work.
    _fresh(db_session)
    assert db_session.get(Coupon, expired_coupon.coupon_id) is not None
    assert db_session.get(Coupon, inactive_coupon.coupon_id) is not None


def test_list_code_filter_matches_case_insensitively(client, make_coupon):
    make_coupon(coupon_code="SaVe20")
    make_coupon(coupon_code="OTHER")

    response = client.get(COUPONS, query_string={"code": "save20"})

    assert response.status_code == 200
    items = response.get_json()["items"]
    assert [item["coupon_code"] for item in items] == ["SaVe20"]


def test_list_code_filter_returns_the_empty_case_as_200(client, make_coupon):
    make_coupon(coupon_code="ONLYONE")

    response = client.get(COUPONS, query_string={"code": "NOSUCHCODE"})

    assert response.status_code == 200
    assert response.get_json() == {"items": []}


def test_list_is_ordered_newest_first(client, db_session, make_coupon):
    older = make_coupon(coupon_code="OLDER")
    newer = make_coupon(coupon_code="NEWER")
    # Server-side `now()` inside one transaction can tie; separate them for real.
    db_session.execute(
        update(Coupon)
        .where(Coupon.coupon_id == older.coupon_id)
        .values(coupon_created_at=utcnow() - timedelta(hours=1))
    )
    db_session.commit()

    items = client.get(COUPONS).get_json()["items"]

    assert [item["coupon_id"] for item in items] == [
        str(newer.coupon_id),
        str(older.coupon_id),
    ]


# --------------------------------------------------------------------------- #
# reserve → confirm
# --------------------------------------------------------------------------- #


def test_reserve_then_confirm(client, db_session, make_coupon):
    coupon = make_coupon()  # 20%, cap 50.00, min 100.00, limit 10
    before = utcnow()

    # --- step 1: reserve -------------------------------------------------- #
    response = reserve(client, coupon, "u-1", "250.00")

    assert response.status_code == 201
    reserved = assert_reservation_shape(response.get_json())
    assert reserved["coupon_id"] == str(coupon.coupon_id)
    assert reserved["user_id"] == "u-1"
    assert reserved["order_amount"] == "250.00"
    assert reserved["discount_amount"] == "50.00"  # 20% of 250 = 50, at the cap
    assert reserved["final_amount"] == "200.00"
    assert reserved["usage_status"] == "pending"
    assert reserved["usage_amount"] is None
    assert reserved["usage_date"] is None

    # database state after step 1
    row = usage_row(db_session, reserved["reservation_id"])
    assert row.usage_status is UsageStatus.PENDING
    assert row.user_id == "u-1"
    assert row.order_amount == Decimal("250.00")
    assert row.discount_amount == Decimal("50.00")
    assert row.usage_amount is None
    assert row.usage_date is None
    # expires_at is now + RESERVATION_TTL_MINUTES (15 in the test config).
    assert before + timedelta(minutes=15) <= row.expires_at <= utcnow() + timedelta(
        minutes=15
    )
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)

    # --- step 2: confirm -------------------------------------------------- #
    response = client.post(
        CONFIRM,
        json={"reservation_id": reserved["reservation_id"], "usage_amount": "50.00"},
    )

    assert response.status_code == 200
    confirmed = assert_reservation_shape(response.get_json())
    assert confirmed["reservation_id"] == reserved["reservation_id"]
    assert confirmed["usage_status"] == "used"
    assert confirmed["usage_amount"] == "50.00"
    assert confirmed["usage_date"] is not None
    assert confirmed["expires_at"] == reserved["expires_at"]
    assert confirmed["usage_created_at"] == reserved["usage_created_at"]
    assert confirmed["usage_updated_at"] >= reserved["usage_updated_at"]

    # database state after step 2
    row = usage_row(db_session, reserved["reservation_id"])
    assert row.usage_status is UsageStatus.USED
    assert row.usage_amount == Decimal("50.00")
    assert row.usage_date is not None
    # Confirm never moves the counter — the capacity was taken at reserve.
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)

    # --- step 3: read it back -------------------------------------------- #
    response = client.get(RESERVATION.format(reserved["reservation_id"]))
    assert response.status_code == 200
    assert assert_reservation_shape(response.get_json())["usage_status"] == "used"


# --------------------------------------------------------------------------- #
# reserve → cancel
# --------------------------------------------------------------------------- #


def test_reserve_then_cancel(client, db_session, make_coupon):
    coupon = make_coupon()

    reserved = reserve(client, coupon, "u-2", "200.00").get_json()
    assert usage_row(db_session, reserved["reservation_id"]).usage_status is (
        UsageStatus.PENDING
    )
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1

    response = client.post(CANCEL, json={"reservation_id": reserved["reservation_id"]})

    assert response.status_code == 200
    cancelled = assert_reservation_shape(response.get_json())
    assert cancelled["usage_status"] == "cancelled"
    assert cancelled["usage_amount"] is None
    assert cancelled["usage_date"] is None

    row = usage_row(db_session, reserved["reservation_id"])
    assert row.usage_status is UsageStatus.CANCELLED
    assert row.usage_amount is None
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 0
    assert_counter_invariant(db_session)


def test_cancelling_returns_the_users_own_allowance(client, db_session, make_coupon):
    """The partial unique index covers pending/used only, so cancel frees the user."""
    coupon = make_coupon()

    first = reserve(client, coupon, "u-3", "200.00").get_json()
    blocked = reserve(client, coupon, "u-3", "200.00")
    assert blocked.status_code == 409
    assert blocked.get_json()["error"]["code"] == "already_used_by_user"

    assert client.post(CANCEL, json={"reservation_id": first["reservation_id"]}).status_code == 200

    again = reserve(client, coupon, "u-3", "200.00")
    assert again.status_code == 201
    second = assert_reservation_shape(again.get_json())
    assert second["reservation_id"] != first["reservation_id"]

    _fresh(db_session)
    statuses = dict(
        db_session.execute(
            text(
                "SELECT usage_id::text, usage_status::text FROM coupon_usage "
                "WHERE coupon_id = :cid"
            ),
            {"cid": str(coupon.coupon_id)},
        ).all()
    )
    assert statuses == {
        first["reservation_id"]: "cancelled",
        second["reservation_id"]: "pending",
    }
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# reserve → expire
# --------------------------------------------------------------------------- #


def test_reserve_then_lapse_then_read_returns_expired(client, db_session, make_coupon):
    coupon = make_coupon()

    reserved = reserve(client, coupon, "u-4", "200.00").get_json()
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1

    lapse(db_session, reserved["reservation_id"])
    # Still pending in the database: nothing has swept it yet.
    row = usage_row(db_session, reserved["reservation_id"])
    assert row.usage_status is UsageStatus.PENDING
    assert row.expires_at < utcnow()
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1

    response = client.get(RESERVATION.format(reserved["reservation_id"]))

    assert response.status_code == 200
    body = assert_reservation_shape(response.get_json())
    assert body["usage_status"] == "expired"

    row = usage_row(db_session, reserved["reservation_id"])
    assert row.usage_status is UsageStatus.EXPIRED
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 0
    assert_counter_invariant(db_session)

    # Repeating the read is safe and does not decrement a second time.
    repeat = client.get(RESERVATION.format(reserved["reservation_id"]))
    assert repeat.get_json()["usage_status"] == "expired"
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 0


def test_confirming_a_lapsed_reservation_conflicts_and_frees_global_capacity(
    client, db_session, make_coupon
):
    """Expiry returns capacity to *other* users, not only to the holder.

    Also pins the quirk T05 documented: `confirm` writes the expiry transition
    and then raises, so T06's rollback discards it. The row is therefore still
    `pending` right after the 409, and the next operation on that coupon sweeps
    it. The outcome is correct either way, just deferred.
    """
    coupon = make_coupon(coupon_usage_limit=1)

    holder = reserve(client, coupon, "u-holder", "200.00").get_json()
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1

    # The coupon is at its limit, so nobody else can reserve it.
    contended = reserve(client, coupon, "u-other", "200.00")
    assert contended.status_code == 409
    assert contended.get_json()["error"]["code"] == "usage_limit_reached"

    lapse(db_session, holder["reservation_id"])

    response = client.post(
        CONFIRM,
        json={"reservation_id": holder["reservation_id"], "usage_amount": "40.00"},
    )
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "reservation_expired"

    # The rolled-back transition: still pending, counter untouched.
    assert usage_row(db_session, holder["reservation_id"]).usage_status is (
        UsageStatus.PENDING
    )
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1

    # The next operation on this coupon sweeps it, freeing the slot.
    freed = reserve(client, coupon, "u-other", "200.00")
    assert freed.status_code == 201
    assert_reservation_shape(freed.get_json())

    assert usage_row(db_session, holder["reservation_id"]).usage_status is (
        UsageStatus.EXPIRED
    )
    assert usage_row(db_session, freed.get_json()["reservation_id"]).usage_status is (
        UsageStatus.PENDING
    )
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)


def test_expiry_makes_an_exhausted_coupon_reservable_again(
    client, db_session, make_coupon, make_usage
):
    """A coupon at its limit whose holds have all lapsed accepts a new reserve."""
    coupon = make_coupon(coupon_usage_limit=2, coupon_usage_count=2)
    holds = [
        make_usage(coupon, user_id=f"holder-{i}", expires_at=utcnow() + timedelta(minutes=15))
        for i in range(2)
    ]

    blocked = reserve(client, coupon, "u-new", "200.00")
    assert blocked.status_code == 409
    assert blocked.get_json()["error"]["code"] == "usage_limit_reached"

    for row in holds:
        lapse(db_session, row.usage_id)

    accepted = reserve(client, coupon, "u-new", "200.00")
    assert accepted.status_code == 201

    _fresh(db_session)
    for row in holds:
        assert usage_row(db_session, row.usage_id).usage_status is UsageStatus.EXPIRED
    assert coupon_row(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# The quoted amount, per the calculator's rules, through the whole stack
# --------------------------------------------------------------------------- #


def test_percentage_with_a_cap_quotes_the_cap(client, make_coupon):
    coupon = make_coupon()  # 20%, cap 50.00

    body = reserve(client, coupon, "u-cap", "400.00").get_json()

    assert_reservation_shape(body)
    assert body["discount_amount"] == "50.00"  # 80.00 raw, capped at 50.00
    assert body["final_amount"] == "350.00"


def test_percentage_uncapped_quotes_the_full_percentage(client, uncapped_coupon):
    body = reserve(client, uncapped_coupon, "u-uncapped", "400.00").get_json()

    assert_reservation_shape(body)
    assert body["discount_amount"] == "80.00"
    assert body["final_amount"] == "320.00"


def test_a_fixed_coupon_quotes_its_flat_amount(client, fixed_coupon):
    body = reserve(client, fixed_coupon, "u-fixed", "200.00").get_json()

    assert_reservation_shape(body)
    assert body["discount_amount"] == "25.00"
    assert body["final_amount"] == "175.00"


def test_the_order_itself_caps_the_discount(client, make_coupon):
    """A fixed 25.00 coupon on a 10.00 order is worth 10.00, never more."""
    coupon = make_coupon(
        discount_type=DiscountType.FIXED,
        discount_value=Decimal("25.00"),
        max_discount_amount=None,
        min_order_amount=Decimal("0.00"),
    )

    body = reserve(client, coupon, "u-small", "10.00").get_json()

    assert_reservation_shape(body)
    assert body["discount_amount"] == "10.00"
    assert body["final_amount"] == "0.00"


def test_an_unlimited_coupon_reserves_past_any_count(
    client, db_session, unlimited_coupon
):
    assert unlimited_coupon.coupon_usage_limit is None
    db_session.execute(
        update(Coupon)
        .where(Coupon.coupon_id == unlimited_coupon.coupon_id)
        .values(coupon_usage_count=9999)
    )
    db_session.commit()

    response = reserve(client, unlimited_coupon, "u-unlimited", "200.00")

    assert response.status_code == 201
    assert coupon_row(db_session, unlimited_coupon.coupon_id).coupon_usage_count == 10000


def test_a_coupon_with_no_minimum_accepts_a_tiny_order(client, no_minimum_coupon):
    response = reserve(client, no_minimum_coupon, "u-tiny", "1.00")

    assert response.status_code == 201
    body = assert_reservation_shape(response.get_json())
    assert body["discount_amount"] == "0.20"  # 20% of 1.00
    assert body["final_amount"] == "0.80"


def test_the_reserved_coupon_is_still_listed_and_its_count_advanced(
    client, make_coupon
):
    coupon = make_coupon(coupon_code="COUNTED")
    reserve(client, coupon, "u-counted", "200.00")

    items = client.get(COUPONS, query_string={"code": "counted"}).get_json()["items"]

    assert len(items) == 1
    assert_coupon_shape(items[0])
    assert items[0]["coupon_usage_count"] == 1
    assert items[0]["coupon_status"] == CouponStatus.ACTIVE.value
