"""Invariants that must hold across a whole sequence of real requests.

Three things are asserted here that no single-operation test can see:

1. **The counter invariant** — `coupon_usage_count` equals the number of
   `pending`/`used` usage rows, for *every* coupon, after an eighteen-step mixed
   sequence of reserves, confirms, cancels, expiries and rejections spread over
   three coupons and four users.
2. **No reservation ever leaves a terminal state.** The status of every
   reservation is snapshotted from the database after every step; once a row is
   `used`, `cancelled`, or `expired` it is asserted never to change again.
3. **Wire format** — every money field in every response matches
   `^\\d+\\.\\d{2}$` and every timestamp ends in `Z`, collected across all five
   endpoints rather than checked one response at a time.

Plus a test that reads the three e2e files and proves none of them installs a
test double or waits on the clock.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import text, update

from app.models import DiscountType, Usage
from tests.conftest import utcnow

RESERVE = "/api/v1/coupons/reserve"
CONFIRM = "/api/v1/coupons/confirm"
CANCEL = "/api/v1/coupons/cancel"
COUPONS = "/api/v1/coupons"
RESERVATION = "/api/v1/reservations/{}"

MONEY_RE = re.compile(r"^\d+\.\d{2}$")

TERMINAL = frozenset({"used", "cancelled", "expired"})

#: Every field the contract types as money, on either payload.
MONEY_FIELDS = frozenset(
    {
        "order_amount",
        "discount_amount",
        "final_amount",
        "usage_amount",
        "discount_value",
        "min_order_amount",
        "max_discount_amount",
    }
)

#: Every field the contract types as RFC 3339.
TIMESTAMP_FIELDS = frozenset(
    {
        "usage_date",
        "expires_at",
        "usage_created_at",
        "usage_updated_at",
        "coupon_expiration_date",
        "coupon_created_at",
    }
)


# --------------------------------------------------------------------------- #
# Local helpers (duplicated per e2e file rather than added to T04's conftest).
# --------------------------------------------------------------------------- #


def _fresh(session):
    session.rollback()
    session.expire_all()


def assert_wire_format(payload: dict) -> None:
    """Money is a 2dp string; timestamps end in `Z`. `null` is allowed on both."""
    for key, value in payload.items():
        if value is None:
            continue
        if key in MONEY_FIELDS:
            assert isinstance(value, str), f"{key} must be a string, got {type(value)}"
            assert MONEY_RE.match(value), f"{key}={value!r} is not 2 decimal places"
        if key in TIMESTAMP_FIELDS:
            assert value.endswith("Z"), f"{key}={value!r} does not end in Z"
            assert "+00:00" not in value, f"{key}={value!r} leaks a numeric offset"


def statuses(session) -> dict[str, str]:
    """Every reservation's status, straight from the database."""
    _fresh(session)
    return dict(
        session.execute(
            text("SELECT usage_id::text, usage_status::text FROM coupon_usage")
        ).all()
    )


def counters(session) -> dict[str, tuple[int, int]]:
    """Per coupon code: (`coupon_usage_count`, actual pending/used row count)."""
    _fresh(session)
    return {
        row.coupon_code: (row.counter, row.active)
        for row in session.execute(
            text(
                """
                SELECT c.coupon_code,
                       c.coupon_usage_count AS counter,
                       (SELECT count(*) FROM coupon_usage u
                         WHERE u.coupon_id = c.coupon_id
                           AND u.usage_status IN ('pending', 'used')) AS active
                  FROM coupon_details c
                """
            )
        ).all()
    }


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


class Sequence:
    """Runs the steps and enforces the two cross-step invariants as it goes."""

    def __init__(self, client, session):
        self.client = client
        self.session = session
        self.previous: dict[str, str] = {}
        self.bodies: list[dict] = []
        self.log: list[tuple[str, int]] = []

    def step(self, label: str, response, expected_status: int) -> dict:
        assert response.status_code == expected_status, (
            f"step {len(self.log) + 1} ({label}): expected {expected_status}, got "
            f"{response.status_code} {response.get_data(as_text=True)!r}"
        )
        self.log.append((label, response.status_code))
        body = response.get_json()
        if response.status_code < 400:
            assert_wire_format(body)
            self.bodies.append(body)
        else:
            assert set(body) == {"error"}
            assert "field" not in body["error"]

        current = statuses(self.session)
        for reservation_id, was in self.previous.items():
            if was in TERMINAL:
                assert current[reservation_id] == was, (
                    f"step {len(self.log)} ({label}): reservation "
                    f"{reservation_id} left terminal state {was} for "
                    f"{current[reservation_id]}"
                )
        self.previous = current
        return body

    def reserve(self, label, coupon, user_id, order_amount, status=201) -> dict:
        return self.step(
            label,
            self.client.post(
                RESERVE,
                json={
                    "coupon_id": str(coupon.coupon_id),
                    "user_id": user_id,
                    "order_amount": order_amount,
                },
            ),
            status,
        )

    def confirm(self, label, reservation_id, usage_amount, status=200) -> dict:
        return self.step(
            label,
            self.client.post(
                CONFIRM,
                json={"reservation_id": reservation_id, "usage_amount": usage_amount},
            ),
            status,
        )

    def cancel(self, label, reservation_id, status=200) -> dict:
        return self.step(
            label,
            self.client.post(CANCEL, json={"reservation_id": reservation_id}),
            status,
        )

    def read(self, label, reservation_id, status=200) -> dict:
        return self.step(
            label, self.client.get(RESERVATION.format(reservation_id)), status
        )


def test_the_counter_invariant_holds_across_a_mixed_sequence(
    client, db_session, make_coupon
):
    """Eighteen requests over three coupons and four users, then the invariant."""
    capped = make_coupon(coupon_code="MIX-CAPPED")  # 20%, cap 50, min 100, limit 10
    limited = make_coupon(coupon_code="MIX-LIMITED", coupon_usage_limit=2)
    flat = make_coupon(
        coupon_code="MIX-FLAT",
        discount_type=DiscountType.FIXED,
        discount_value=Decimal("25.00"),
        max_discount_amount=None,
    )
    run = Sequence(client, db_session)

    # 1-3: three users take capacity on the capped coupon.
    a1 = run.reserve("1 reserve capped/u1", capped, "u1", "250.00")
    a2 = run.reserve("2 reserve capped/u2", capped, "u2", "300.00")
    a3 = run.reserve("3 reserve capped/u3", capped, "u3", "150.00")
    assert a1["discount_amount"] == "50.00"  # 20% of 250, exactly at the cap
    assert a2["discount_amount"] == "50.00"  # 60.00 raw, capped
    assert a3["discount_amount"] == "30.00"

    # 4-5: one is redeemed, one released.
    run.confirm("4 confirm capped/u1", a1["reservation_id"], "50.00")
    run.cancel("5 cancel capped/u2", a2["reservation_id"])

    # 6-8: the limited coupon fills up, then rejects a third user.
    b1 = run.reserve("6 reserve limited/u1", limited, "u1", "200.00")
    b2 = run.reserve("7 reserve limited/u2", limited, "u2", "200.00")
    run.reserve("8 reserve limited/u3 at limit", limited, "u3", "200.00", status=409)

    # 9-11: redeem one, release the other, and the freed slot is reusable.
    run.confirm("9 confirm limited/u1", b1["reservation_id"], "40.00")
    run.cancel("10 cancel limited/u2", b2["reservation_id"])
    b3 = run.reserve("11 reserve limited/u3 after cancel", limited, "u3", "200.00")

    # 12-13: a lapsed hold expires on read, returning the user's own allowance.
    lapse(db_session, a3["reservation_id"])
    expired = run.read("12 read lapsed capped/u3", a3["reservation_id"])
    assert expired["usage_status"] == "expired"
    a4 = run.reserve("13 re-reserve capped/u3 after expiry", capped, "u3", "500.00")

    # 14-16: the flat coupon, with a mismatch and a successful retry.
    c1 = run.reserve("14 reserve flat/u4", flat, "u4", "200.00")
    assert c1["discount_amount"] == "25.00"
    run.confirm("15 confirm flat/u4 wrong amount", c1["reservation_id"], "24.00", status=409)
    run.confirm("16 confirm flat/u4 right amount", c1["reservation_id"], "25.00")

    # 17-18: terminal rows reject further transitions but still read back.
    run.cancel("17 cancel a used row", a1["reservation_id"], status=409)
    assert run.read("18 read a cancelled row", a2["reservation_id"])["usage_status"] == (
        "cancelled"
    )

    assert len(run.log) == 18, run.log

    # --- the invariant, for every coupon ---------------------------------- #
    observed = counters(db_session)
    for code, (counter, active) in observed.items():
        assert counter == active, f"{code}: counter={counter} but {active} active rows"
    assert observed == {
        "MIX-CAPPED": (2, 2),  # u1 used, u3 pending; u2 cancelled, u3's first expired
        "MIX-LIMITED": (2, 2),  # u1 used, u3 pending; u2 cancelled
        "MIX-FLAT": (1, 1),  # u4 used
    }

    # --- every row is in exactly the state the sequence dictates ---------- #
    assert statuses(db_session) == {
        a1["reservation_id"]: "used",
        a2["reservation_id"]: "cancelled",
        a3["reservation_id"]: "expired",
        a4["reservation_id"]: "pending",
        b1["reservation_id"]: "used",
        b2["reservation_id"]: "cancelled",
        b3["reservation_id"]: "pending",
        c1["reservation_id"]: "used",
    }

    # --- and every successful body was well formed ------------------------ #
    assert len(run.bodies) == 15  # 18 steps minus the three 4xx responses
    for body in run.bodies:
        assert_wire_format(body)


def test_the_wire_format_holds_on_every_endpoint(
    client, db_session, make_coupon, uncapped_coupon
):
    """Money and timestamp shape over all five endpoints, list included."""
    coupon = make_coupon(coupon_code="WIRE")
    checked = 0

    listed = client.get(COUPONS).get_json()
    assert listed["items"]
    for item in listed["items"]:
        assert_wire_format(item)
        # `max_discount_amount` is nullable; assert both variants were seen.
        checked += 1

    caps = {item["coupon_code"]: item["max_discount_amount"] for item in listed["items"]}
    assert caps["WIRE"] == "50.00"
    assert caps["UNCAPPED"] is None

    reserved = client.post(
        RESERVE,
        json={
            "coupon_id": str(coupon.coupon_id),
            "user_id": "u-wire",
            "order_amount": "250.00",
        },
    ).get_json()
    assert_wire_format(reserved)
    assert reserved["usage_amount"] is None and reserved["usage_date"] is None

    read = client.get(RESERVATION.format(reserved["reservation_id"])).get_json()
    assert_wire_format(read)

    confirmed = client.post(
        CONFIRM,
        json={"reservation_id": reserved["reservation_id"], "usage_amount": "50.00"},
    ).get_json()
    assert_wire_format(confirmed)
    assert MONEY_RE.match(confirmed["usage_amount"])
    assert confirmed["usage_date"].endswith("Z")

    other = client.post(
        RESERVE,
        json={
            "coupon_id": str(uncapped_coupon.coupon_id),
            "user_id": "u-wire",
            "order_amount": "250.00",
        },
    ).get_json()
    cancelled = client.post(
        CANCEL, json={"reservation_id": other["reservation_id"]}
    ).get_json()
    assert_wire_format(cancelled)

    assert checked >= 2
    # Money is never a JSON number anywhere in a raw body.
    raw = client.get(COUPONS).get_data(as_text=True).replace(" ", "")
    assert '"discount_value":20' not in raw, "money was serialized as a JSON number"
    assert '"discount_value":"20.00"' in raw


def test_the_counter_never_goes_negative_under_repeated_release(
    client, db_session, make_coupon
):
    """Cancels and expiries in the same breath must not double-decrement."""
    coupon = make_coupon(coupon_code="FLOOR", coupon_usage_limit=3)
    ids = []
    for user in ("f1", "f2", "f3"):
        ids.append(
            client.post(
                RESERVE,
                json={
                    "coupon_id": str(coupon.coupon_id),
                    "user_id": user,
                    "order_amount": "200.00",
                },
            ).get_json()["reservation_id"]
        )
    assert counters(db_session)["FLOOR"] == (3, 3)

    # One lapses, one is cancelled after lapsing (cancel wins), one is cancelled
    # while still live. The sweep and the cancel both run inside each request.
    lapse(db_session, ids[0])
    lapse(db_session, ids[1])
    assert client.post(CANCEL, json={"reservation_id": ids[1]}).get_json()[
        "usage_status"
    ] == "cancelled"
    assert client.post(CANCEL, json={"reservation_id": ids[2]}).get_json()[
        "usage_status"
    ] == "cancelled"

    assert statuses(db_session) == {
        ids[0]: "expired",
        ids[1]: "cancelled",
        ids[2]: "cancelled",
    }
    counter, active = counters(db_session)["FLOOR"]
    assert (counter, active) == (0, 0)


# --------------------------------------------------------------------------- #
# The rule this whole task rests on
# --------------------------------------------------------------------------- #

E2E_FILES = ("test_e2e_lifecycle.py", "test_e2e_errors.py", "test_e2e_invariants.py")


def test_no_test_double_or_clock_wait_appears_in_the_e2e_files():
    """Assert the constraint on this task's own sources, from inside the suite.

    The needles are assembled at runtime so that this test does not report
    itself — the same trick `tests/test_fixtures.py` uses for its own such scan.
    """
    # Assembled from fragments so that no forbidden word appears literally in
    # this file either — the scan covers all three files, itself included.
    forbidden = [
        "".join(parts)
        for parts in (
            ("mo", "ck"),  # also catches unittest.mo/ck and Magicmo/ck
            ("pat", "ch"),  # also catches monkeypat/ch
            ("st", "ub"),
            ("fa", "ke"),
            ("sys.mod", "ules"),
            ("sl", "eep"),
        )
    ]
    here = Path(__file__).parent
    offences = []
    for name in E2E_FILES:
        path = here / name
        assert path.exists(), f"{name} is missing"
        source = path.read_text().lower()
        for needle in forbidden:
            if needle.lower() in source:
                offences.append(f"{name} contains {needle!r}")
    assert not offences, offences


def test_the_e2e_files_go_through_the_real_stack():
    """A negative test is not enough: the files must also use the real thing.

    Each file must request T04's real Flask client and assert against the real
    database session, which is what makes the negative test above meaningful rather
    than vacuously true of a file that tests nothing.
    """
    here = Path(__file__).parent
    for name in E2E_FILES:
        source = (here / name).read_text()
        assert "client" in source, name
        assert "/api/v1/" in source, name
        assert "db_session" in source, name
