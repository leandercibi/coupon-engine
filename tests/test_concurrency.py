"""Concurrency: prove a coupon cannot be oversold and a user cannot double-hold.

This is the file PRD decision D14 chose real PostgreSQL for. Every other test in
this repository would still pass with ``FOR UPDATE`` deleted from
``app/services/coupon_service.py``; these fail.

Three rules make that claim honest.

**Real connections.** Every concurrent scenario runs on two or more genuinely
separate PostgreSQL backends, and each one asserts differing
``pg_backend_pid()``. Workers never share a Session: each builds its own Engine
(its own pool, therefore its own connection) and its own Session inside its own
thread. A single-connection "concurrency" test cannot observe a lock and passes
vacuously.

**No clock-based synchronization.** Nothing here waits for a duration and hopes.
Ordering comes from a :class:`threading.Barrier`, a :class:`threading.Event`, a
``thread.join`` deadline, and PostgreSQL's own lock queue. Contention is created
by holding an *uncommitted* transaction open — which is possible only because
the service commits nothing and T04's harness wraps no outer transaction.

**Blocking is attributed, not assumed.** "B blocked, therefore ``FOR UPDATE``
works" is a fallacy: with the lock removed, B still blocks on the write-write
conflict over ``coupon_details.coupon_usage_count``. So
:func:`test_an_uncommitted_reserve_blocks_b_at_the_select_for_update` makes B
take a path that reaches **no write at all** — a below-minimum order, rejected
after the lock and before the counter moves. Unlocked, that call returns
``OrderBelowMinimum`` immediately; locked, it cannot get past the first
statement. The test also asserts *which* statement the server cancelled.

## Negative control (how the lock-is-taken claim was falsified)

``_lock_coupon`` was monkeypatched in a throwaway file to drop
``.with_for_update()`` — no file under ``app/`` was edited. Observed:

* the below-minimum reserve raised ``OrderBelowMinimum`` with no timeout, so
  ``test_an_uncommitted_reserve_blocks_b_at_the_select_for_update`` fails;
* ``coupon_usage_limit=1`` with eight barrier-synchronized users produced **four
  successes** and a final ``coupon_usage_count`` of 1 — a real oversell and a
  real lost update — so the two no-oversell tests fail.

Unpatched, the same shapes give one timeout on the ``SELECT … FOR UPDATE``
statement and exactly one success. See ``plan/reports/T08.md``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import create_engine_from_config, create_session_factory
from app.models import Coupon, Usage, UsageStatus
from app.services import coupon_service
from app.services.errors import (
    AlreadyUsedByUser,
    OrderBelowMinimum,
    ReservationNotPending,
    UsageLimitReached,
)
from tests.conftest import backend_pid, utcnow

#: How long B is willing to wait for a lock it must never get. Short enough that
#: a genuine block is cheap, long enough that an *unblocked* statement finishes
#: well inside it — which the positive control in the same test asserts, so the
#: value can never be the reason the test passes.
LOCK_WAIT = "250ms"

#: A worker that is wedged should fail the test, not hang the suite. Both bounds
#: are failure deadlines, never a synchronization mechanism: correct runs finish
#: in milliseconds and never approach them.
WORKER_SAFETY_TIMEOUT = "15s"
JOIN_DEADLINE_SECONDS = 30.0

ORDER = Decimal("200.00")

# --------------------------------------------------------------------------- #
# Worker plumbing: one Engine, one connection, one Session, one thread
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Outcome:
    """What one worker did. Exactly one of `value` / `error` is set."""

    index: int
    pid: int
    value: object | None
    error: BaseException | None

    @property
    def ok(self) -> bool:
        return self.error is None


@pytest.fixture
def worker_engines(test_config, test_schema) -> object:
    """Factory: ``worker_engines(n) -> list[Engine]``, each with its own pool.

    A separate Engine per worker is what makes "separate connection"
    structural rather than hopeful — sharing one pool could hand two workers the
    same backend if one had not used its connection yet. Every engine is disposed
    at teardown, which rolls back anything a worker left open so no lock survives
    into the next test's ``TRUNCATE``.
    """
    created: list[Engine] = []

    def _make(n: int) -> list[Engine]:
        url = test_config.test_database_url or test_config.database_url
        engines = [
            create_engine_from_config(test_config, url=url, schema=test_schema)
            for _ in range(n)
        ]
        created.extend(engines)
        return engines

    yield _make
    for engine in created:
        engine.dispose()


def _open_worker_session(engine: Engine) -> Session:
    """A Session on `engine`, with a safety statement timeout, ready to work."""
    session = create_session_factory(engine)()
    session.execute(text(f"SET statement_timeout = '{WORKER_SAFETY_TIMEOUT}'"))
    return session


def run_concurrently(
    engines: Sequence[Engine],
    action: Callable[[Session, int], object],
) -> list[Outcome]:
    """Run `action(session, index)` in one thread per engine, all released together.

    Each worker owns its Session for its whole life and commits on success or
    rolls back on failure, so it — not this helper — is the transaction. The
    :class:`threading.Barrier` is the only ordering: every worker is inside the
    barrier before any is inside `action`, so they contend rather than queue.
    """
    barrier = threading.Barrier(len(engines), timeout=JOIN_DEADLINE_SECONDS)
    outcomes: list[Outcome | None] = [None] * len(engines)

    def work(index: int, engine: Engine) -> None:
        session = _open_worker_session(engine)
        pid = -1
        try:
            pid = backend_pid(session)
            session.rollback()  # see committed setup, and start `action` clean
            barrier.wait()
            value = action(session, index)
            session.commit()
            outcomes[index] = Outcome(index, pid, value, None)
        except BaseException as exc:  # noqa: BLE001 - classifying is the point
            session.rollback()
            outcomes[index] = Outcome(index, pid, None, exc)
        finally:
            session.close()

    threads = [
        threading.Thread(target=work, args=(i, e), name=f"worker-{i}")
        for i, e in enumerate(engines)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_DEADLINE_SECONDS)

    stuck = [t.name for t in threads if t.is_alive()]
    assert not stuck, f"workers never finished (deadlock or lost lock): {stuck}"
    assert all(o is not None for o in outcomes), "a worker recorded no outcome"
    return [o for o in outcomes if o is not None]


def assert_distinct_backends(*pids: int) -> None:
    """Every scenario must prove its participants were different connections."""
    assert -1 not in pids, "a worker never reached pg_backend_pid()"
    assert len(set(pids)) == len(pids), f"connections were not distinct: {pids}"


def errors(outcomes: Sequence[Outcome]) -> list[BaseException]:
    return [o.error for o in outcomes if o.error is not None]


def count_of(outcomes: Sequence[Outcome], exc_type: type[BaseException]) -> int:
    return sum(1 for e in errors(outcomes) if isinstance(e, exc_type))


# --------------------------------------------------------------------------- #
# Observation helpers, always from a fresh snapshot
# --------------------------------------------------------------------------- #


def _refreshed(session: Session) -> Session:
    """End `session`'s transaction and drop cached state, so the next read is real.

    Both halves matter: the rollback ends a snapshot that predates the workers'
    commits, and `expire_all` stops the identity map answering from memory.
    """
    session.rollback()
    session.expire_all()
    return session


def reload_coupon(session: Session, coupon_id: UUID) -> Coupon:
    coupon = _refreshed(session).get(Coupon, coupon_id)
    assert coupon is not None
    return coupon


def reload_usage(session: Session, usage_id: UUID) -> Usage:
    usage = _refreshed(session).get(Usage, usage_id)
    assert usage is not None
    return usage


def active_usage_rows(session: Session, coupon_id: UUID) -> list[Usage]:
    """The rows that hold capacity: `pending` and `used`."""
    return list(
        _refreshed(session)
        .execute(
            text(
                "SELECT usage_id FROM coupon_usage "
                "WHERE coupon_id = :cid AND usage_status IN ('pending','used')"
            ),
            {"cid": coupon_id},
        )
        .scalars()
    )


def assert_counter_invariant(session: Session) -> None:
    """The data-model contract's invariant, for **every** coupon in the schema.

    ``coupon_usage_count == count(usage WHERE usage_status IN ('pending','used'))``

    Asserted at the end of every test in this file. The `assert rows` guard is
    load-bearing: with the tables empty this check would otherwise pass
    vacuously, which is precisely the failure mode a concurrency test must not
    have.
    """
    rows = (
        _refreshed(session)
        .execute(
            text(
                "SELECT c.coupon_id, c.coupon_code, c.coupon_usage_count, "
                "  (SELECT count(*) FROM coupon_usage u "
                "    WHERE u.coupon_id = c.coupon_id "
                "      AND u.usage_status IN ('pending','used')) AS active "
                "FROM coupon_details c ORDER BY c.coupon_code"
            )
        )
        .all()
    )
    assert rows, "no coupons exist — the counter invariant check would be vacuous"
    broken = [
        f"{code}: coupon_usage_count={count} but {active} active usage row(s)"
        for _cid, code, count, active in rows
        if count != active
    ]
    assert not broken, "counter invariant violated — " + "; ".join(broken)


def reserve_as(session: Session, coupon_id: UUID, user_id: str, order=ORDER) -> Usage:
    return coupon_service.reserve(
        session,
        coupon_id=coupon_id,
        user_id=user_id,
        order_amount=order,
        now=utcnow(),
    )


# --------------------------------------------------------------------------- #
# 1. The lock is genuinely taken
# --------------------------------------------------------------------------- #


def test_an_uncommitted_reserve_blocks_b_at_the_select_for_update(
    db_session, second_session, make_coupon
) -> None:
    """A holds an uncommitted reserve; B cannot get past `SELECT … FOR UPDATE`.

    B tries twice. The first attempt is an ordinary valid reserve on the same
    coupon and is cancelled by the `statement_timeout` — that is the guarantee in
    plain form.

    The second is the one that *attributes* the block. B asks for something that
    will be **rejected after the lock and before any write**: an order below
    `min_order_amount`. That is what makes the timeout attributable to the lock
    alone —

    * it cannot be the counter `UPDATE`, because this call never reaches one
      (verified: with `FOR UPDATE` removed, the identical call returns
      `OrderBelowMinimum` with no timeout at all);
    * it cannot be slowness, because the positive control at the end runs the
      same call, on the same connection, under the same `statement_timeout`, and
      it completes — the only thing that changed is that A's lock is gone.

    The cancelled statement itself is asserted, so the block is pinned to the
    coupon-row lock rather than to "something took too long".
    """
    coupon = make_coupon(
        coupon_usage_limit=5, min_order_amount=Decimal("100.00"), coupon_usage_count=0
    )
    pid_a, pid_b = backend_pid(db_session), backend_pid(second_session)
    assert_distinct_backends(pid_a, pid_b)

    # A takes the coupon row lock and does not commit.
    reserve_as(db_session, coupon.coupon_id, "user-a")

    def b_reserves(order: Decimal) -> OperationalError:
        """One attempt by B under a short `statement_timeout`. Must be cancelled."""
        second_session.rollback()  # end B's snapshot; also clears the last SET LOCAL
        second_session.execute(text(f"SET LOCAL statement_timeout = '{LOCK_WAIT}'"))
        with pytest.raises(OperationalError) as caught:
            reserve_as(second_session, coupon.coupon_id, "user-b", order=order)
        return caught.value

    # An ordinary, otherwise-valid reserve on the same coupon cannot proceed.
    assert b_reserves(ORDER).orig.sqlstate == "57014"  # type: ignore[union-attr]

    # The attributable form: this path would write nothing even if it ran.
    cancelled = b_reserves(Decimal("1.00"))
    assert cancelled.orig is not None
    assert cancelled.orig.sqlstate == "57014", (
        f"expected query_canceled (statement timeout), got {cancelled.orig.sqlstate}"
    )
    assert "statement timeout" in str(cancelled.orig)
    statement = " ".join((cancelled.statement or "").split())
    assert "FOR UPDATE" in statement, f"the cancelled statement took no lock: {statement}"
    assert "FROM coupon_details" in statement, (
        f"the block was not on the coupon row: {statement}"
    )
    assert "UPDATE coupon_details SET" not in statement, (
        "B blocked on the counter write, not on the lock — this test proves nothing"
    )
    second_session.rollback()  # the aborted transaction, and the SET LOCAL, are gone

    # Positive control: release the lock and re-run the identical call.
    db_session.rollback()
    second_session.execute(text(f"SET LOCAL statement_timeout = '{LOCK_WAIT}'"))
    with pytest.raises(OrderBelowMinimum):
        reserve_as(second_session, coupon.coupon_id, "user-b", order=Decimal("1.00"))
    second_session.rollback()

    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 0
    assert_counter_invariant(db_session)


def test_a_blocked_reserve_sees_as_commit_and_is_rejected(
    db_session, make_coupon, worker_engines
) -> None:
    """B waits behind A's uncommitted reserve and is refused once A commits.

    `coupon_usage_limit=1`. B is a real thread on its own connection, with no
    short timeout — it queues on the lock for as long as A holds it. When A
    commits, B's re-read under the lock sees `coupon_usage_count == 1`.

    `UsageLimitReached` *is* the proof of serialization: B began before A
    committed, so an unserialized B would have read the pre-commit count of 0 and
    succeeded. The negative control confirms exactly that oversell.
    """
    coupon = make_coupon(coupon_usage_limit=1, coupon_usage_count=0)
    (engine,) = worker_engines(1)
    result: dict[str, object] = {}
    connected = threading.Event()

    def work() -> None:
        session = _open_worker_session(engine)
        try:
            result["pid"] = backend_pid(session)
            session.rollback()
            connected.set()
            reserve_as(session, coupon.coupon_id, "user-b")
            session.commit()
            result["error"] = None
        except BaseException as exc:  # noqa: BLE001
            session.rollback()
            result["error"] = exc
        finally:
            session.close()

    reserve_as(db_session, coupon.coupon_id, "user-a")  # lock held, uncommitted

    thread = threading.Thread(target=work, name="blocked-reserver")
    thread.start()
    assert connected.wait(JOIN_DEADLINE_SECONDS), "B never opened its connection"
    db_session.commit()  # release the lock; B may now proceed
    thread.join(JOIN_DEADLINE_SECONDS)
    assert not thread.is_alive(), "B is still blocked after A committed"

    assert_distinct_backends(backend_pid(db_session), result["pid"])  # type: ignore[arg-type]
    assert isinstance(result["error"], UsageLimitReached), (
        f"B was not refused; it got {result['error']!r} — the coupon was oversold"
    )
    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert len(active_usage_rows(db_session, coupon.coupon_id)) == 1
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# 2. No oversell
# --------------------------------------------------------------------------- #


def test_limit_one_two_concurrent_users_yields_exactly_one_success(
    db_session, make_coupon, worker_engines
) -> None:
    """`limit=1`, two users through a barrier: 1 success, 1 `UsageLimitReached`."""
    coupon = make_coupon(coupon_usage_limit=1, coupon_usage_count=0)

    outcomes = run_concurrently(
        worker_engines(2),
        lambda session, i: reserve_as(session, coupon.coupon_id, f"user-{i}"),
    )
    assert_distinct_backends(*(o.pid for o in outcomes))

    assert sum(1 for o in outcomes if o.ok) == 1, (
        f"expected exactly one winner, got {[repr(o.error) for o in outcomes]}"
    )
    assert count_of(outcomes, UsageLimitReached) == 1
    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert len(active_usage_rows(db_session, coupon.coupon_id)) == 1
    assert_counter_invariant(db_session)


def test_limit_three_eight_concurrent_users_yields_exactly_three_successes(
    db_session, make_coupon, worker_engines
) -> None:
    """`limit=3`, eight distinct users on eight connections: 3 win, 5 are refused.

    Eight separate Engines, so this is eight PostgreSQL backends contending for
    one row lock — asserted by eight distinct `pg_backend_pid()` values.
    """
    coupon = make_coupon(coupon_usage_limit=3, coupon_usage_count=0)

    outcomes = run_concurrently(
        worker_engines(8),
        lambda session, i: reserve_as(session, coupon.coupon_id, f"user-{i}"),
    )
    assert_distinct_backends(*(o.pid for o in outcomes))

    winners = [o for o in outcomes if o.ok]
    assert len(winners) == 3, (
        f"expected 3 winners, got {len(winners)}; failures were "
        f"{[repr(o.error) for o in outcomes if not o.ok]}"
    )
    assert count_of(outcomes, UsageLimitReached) == 5
    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 3
    assert len(active_usage_rows(db_session, coupon.coupon_id)) == 3
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# 3. No double-hold by one user — and *which* mechanism refuses the loser
# --------------------------------------------------------------------------- #


def test_the_same_user_racing_itself_is_refused_by_the_lock_not_the_index(
    db_session, make_coupon, worker_engines
) -> None:
    """One user, two connections, one coupon with capacity to spare → one row.

    This resolves the open finding in `plan/DEVIATIONS.md`: the per-user rule has
    two possible enforcers, and they are not equivalent to a caller.

    * The **lock-then-re-read path** raises `AlreadyUsedByUser`, which T06 maps to
      `409 already_used_by_user` — the contract's answer.
    * `uq_coupon_user_active` is a backstop. The service neither catches nor
      translates `IntegrityError`, so if the index fires the caller gets
      `500 internal_error` instead.

    The assertion is `AlreadyUsedByUser`, deliberately, not "either will do":
    because the loser blocks on the coupon lock and only re-reads afterwards, the
    index can never be reached first, and an `IntegrityError` here would be a
    real contract defect rather than an acceptable alternative. `coupon_usage_limit`
    is 10 so `UsageLimitReached` cannot mask the per-user check.
    """
    coupon = make_coupon(coupon_usage_limit=10, coupon_usage_count=0)

    outcomes = run_concurrently(
        worker_engines(2),
        lambda session, _i: reserve_as(session, coupon.coupon_id, "one-user"),
    )
    assert_distinct_backends(*(o.pid for o in outcomes))

    assert sum(1 for o in outcomes if o.ok) == 1, (
        f"expected exactly one winner, got {[repr(o.error) for o in outcomes]}"
    )
    loser = next(o for o in outcomes if not o.ok)
    assert isinstance(loser.error, AlreadyUsedByUser), (
        "the per-user race was refused by "
        f"{type(loser.error).__name__} rather than the lock-then-re-read path. "
        "If this is an IntegrityError on uq_coupon_user_active, the caller now "
        "receives 500 internal_error where api-contract.md promises "
        "409 already_used_by_user — a defect in app/services/coupon_service.py, "
        "not a test failure to be relaxed."
    )

    assert len(active_usage_rows(db_session, coupon.coupon_id)) == 1
    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# 4. The lock is per row, not per table
# --------------------------------------------------------------------------- #


def test_two_different_coupons_do_not_block_each_other(
    db_session, second_session, make_coupon
) -> None:
    """A's uncommitted lock on one coupon does not delay a reserve on another.

    Same shape as the blocking test — an uncommitted reserve on A and a short
    `statement_timeout` on B — with only the coupon changed. B succeeding is what
    distinguishes a row lock from a table lock: were the lock table-wide, B would
    be cancelled here exactly as it is there.
    """
    locked = make_coupon(coupon_usage_limit=5, coupon_usage_count=0)
    other = make_coupon(coupon_usage_limit=5, coupon_usage_count=0)
    assert locked.coupon_id != other.coupon_id
    assert_distinct_backends(backend_pid(db_session), backend_pid(second_session))

    reserve_as(db_session, locked.coupon_id, "user-a")  # holds `locked`, uncommitted

    second_session.rollback()
    second_session.execute(text(f"SET LOCAL statement_timeout = '{LOCK_WAIT}'"))
    reservation = reserve_as(second_session, other.coupon_id, "user-b")
    assert reservation.usage_status is UsageStatus.PENDING
    second_session.commit()

    db_session.commit()  # A's own reserve is fine too; nothing was starved

    assert reload_coupon(db_session, locked.coupon_id).coupon_usage_count == 1
    assert reload_coupon(db_session, other.coupon_id).coupon_usage_count == 1
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# 5. Confirm racing cancel
# --------------------------------------------------------------------------- #


def test_concurrent_confirm_and_cancel_leaves_exactly_one_terminal_state(
    db_session, make_coupon, worker_engines
) -> None:
    """One reservation, a confirm and a cancel at once: one wins, one is refused.

    Either winner is correct, so the assertion is symmetric — the loser gets
    `ReservationNotPending` because its re-read under the coupon lock finds a
    terminal row. What must never happen is both succeeding, or the row ending up
    in neither terminal state. `expires_at` is a full TTL out, so the sweep cannot
    turn this into `ReservationExpired`.
    """
    coupon = make_coupon(coupon_usage_limit=10, coupon_usage_count=0)
    reservation = reserve_as(db_session, coupon.coupon_id, "one-user")
    db_session.commit()
    reservation_id, amount = reservation.usage_id, reservation.discount_amount
    assert reservation.usage_status is UsageStatus.PENDING

    def action(session: Session, index: int) -> object:
        if index == 0:
            return coupon_service.confirm(
                session,
                reservation_id=reservation_id,
                usage_amount=amount,
                now=utcnow(),
            )
        return coupon_service.cancel(
            session, reservation_id=reservation_id, now=utcnow()
        )

    outcomes = run_concurrently(worker_engines(2), action)
    assert_distinct_backends(*(o.pid for o in outcomes))

    assert sum(1 for o in outcomes if o.ok) == 1, (
        "confirm and cancel both succeeded on one reservation: "
        f"{[repr(o.error) for o in outcomes]}"
    )
    loser = next(o for o in outcomes if not o.ok)
    assert isinstance(loser.error, ReservationNotPending), (
        f"the loser raised {loser.error!r}, not ReservationNotPending"
    )

    final = reload_usage(db_session, reservation_id)
    assert final.usage_status in (UsageStatus.USED, UsageStatus.CANCELLED), (
        f"final status was {final.usage_status!r}"
    )
    expected_count = 1 if final.usage_status is UsageStatus.USED else 0
    assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == expected_count
    assert_counter_invariant(db_session)


# --------------------------------------------------------------------------- #
# 6. The invariant survives a storm
# --------------------------------------------------------------------------- #


def test_counter_invariant_holds_after_a_twelve_worker_storm(
    db_session, make_coupon, worker_engines
) -> None:
    """Twelve connections, three coupons, reserves and confirms interleaved.

    Each coupon is contested by four workers for two slots, so the arithmetic
    stays deterministic — 6 winners, 6 refusals, and every counter parked at its
    limit — while the lock is contended twelve ways at once. Half the winners also
    confirm inside the same transaction, which must not move the counter.

    Cancel is left out on purpose: it returns capacity, so a canceller that wins
    the lock early lets a later worker in and the success count stops being
    deterministic. Cancel under contention is covered by the confirm-vs-cancel
    test above; what this one adds is the invariant across several coupons at once.
    """
    coupons = [
        make_coupon(coupon_usage_limit=2, coupon_usage_count=0) for _ in range(3)
    ]

    def action(session: Session, index: int) -> object:
        coupon = coupons[index % 3]
        reservation = reserve_as(session, coupon.coupon_id, f"user-{index}")
        if index % 2 == 0:  # confirming must not move the counter
            return coupon_service.confirm(
                session,
                reservation_id=reservation.usage_id,
                usage_amount=reservation.discount_amount,
                now=utcnow(),
            )
        return reservation

    outcomes = run_concurrently(worker_engines(12), action)
    assert_distinct_backends(*(o.pid for o in outcomes))

    assert sum(1 for o in outcomes if o.ok) == 6, (
        f"expected 6 winners across 3 coupons of limit 2, got "
        f"{sum(1 for o in outcomes if o.ok)}; failures "
        f"{[repr(o.error) for o in outcomes if not o.ok]}"
    )
    assert count_of(outcomes, UsageLimitReached) == 6

    for coupon in coupons:
        assert reload_coupon(db_session, coupon.coupon_id).coupon_usage_count == 2
        assert len(active_usage_rows(db_session, coupon.coupon_id)) == 2
    assert_counter_invariant(db_session)
