import threading
import uuid

import pytest

from app import booking
from app.booking import BookingError


def show(db, rows=2, cols=5):
    return booking.create_show(db, "Test", rows, cols, now=1000).id


def test_hold_conflict_and_all_or_nothing(db):
    s = show(db)
    booking.hold(db, s, ["A2"], "amit", "t1", now=1000)
    with pytest.raises(BookingError) as e:
        booking.hold(db, s, ["a1", "A2"], "neha", "t2", now=1001)
    assert e.value.status == 409 and e.value.taken == ["A2"]
    m = {x["label"]: x["status"] for x in booking.seat_map(db, s, now=1001)}
    assert m["A1"] == "free" and m["A2"] == "held"     # A1 not half-held


def test_expired_hold_is_free_for_others_and_cannot_be_paid(db):
    s = show(db)
    booking.hold(db, s, ["A1"], "amit", "t1", now=1000)
    later = 1000 + 301
    booking.hold(db, s, ["A1"], "neha", "t2", now=later)          # amit's hold ran out
    with pytest.raises(BookingError):
        booking.book(db, s, ["A1"], "amit", "t1", "k-amit", now=later)
    r = booking.book(db, s, ["A1"], "neha", "t2", "k-neha", now=later + 5)
    assert r.booking_id and booking.double_bookings(db, s) == []


def test_idempotent_booking(db):
    s = show(db)
    booking.hold(db, s, ["B1", "B2"], "amit", "t1", now=1000)
    a = booking.book(db, s, ["B1", "B2"], "amit", "t1", "same-key", now=1001)
    b = booking.book(db, s, ["B1", "B2"], "amit", "t1", "same-key", now=1002)
    assert a.booking_id == b.booking_id and b.replay and b.seats == ["B1", "B2"]
    with pytest.raises(BookingError) as e:
        booking.book(db, s, ["B1"], "neha", "t2", "same-key", now=1003)
    assert e.value.status == 422
    # Same user re-using the key for a DIFFERENT booking (other seats or another show) must fail loudly,
    # not return the old booking as if it were a success.
    booking.hold(db, s, ["A3"], "amit", "t1", now=1004)
    with pytest.raises(BookingError) as e:
        booking.book(db, s, ["A3"], "amit", "t1", "same-key", now=1005)
    assert e.value.status == 409
    s2 = show(db)
    booking.hold(db, s2, ["B1", "B2"], "amit", "t1", now=1006)
    with pytest.raises(BookingError) as e:
        booking.book(db, s2, ["B1", "B2"], "amit", "t1", "same-key", now=1007)
    assert e.value.status == 409


def test_limits_and_unknown_seats(db):
    s = show(db)
    with pytest.raises(BookingError):
        booking.hold(db, s, ["A1", "A2", "A3", "A4", "A5", "B1", "B2"], "amit", "t", now=1000)
    with pytest.raises(BookingError) as e:
        booking.hold(db, s, ["Z9"], "amit", "t", now=1000)
    assert e.value.status == 404


def test_sweeper_frees_expired_holds(db):
    s = show(db)
    booking.hold(db, s, ["A1", "A3"], "amit", "t", now=1000)
    freed = booking.sweep_expired(db, now=1400)
    assert sorted(c.label for c in freed[s]) == ["A1", "A3"]
    assert all(x["status"] == "free" for x in booking.seat_map(db, s, now=1400))


def _race(factory, show_id, fn, n, seat="A1"):
    wins, start = [], threading.Barrier(n)

    def worker(i):
        with factory() as db:
            start.wait()
            try:
                fn(db, show_id, [seat], f"user{i}", f"tab{i}", uuid.uuid4().hex)
                wins.append(i)
            except BookingError:
                pass
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return wins


def _safe(db, s, seats, user, client, key):
    booking.hold(db, s, seats, user, client)
    booking.book(db, s, seats, user, client, key)


def test_race_safe_mode_one_winner(db_factory):
    with db_factory() as db:
        s = show(db)
    wins = _race(db_factory, s, _safe, 30)
    with db_factory() as db:
        assert len(wins) == 1 and booking.double_bookings(db, s) == []


def test_race_naive_mode_double_books(db_factory):
    with db_factory() as db:
        s = show(db)
    _race(db_factory, s, lambda db, *a: booking.book_naive(db, *a, think_seconds=0.05), 10)
    with db_factory() as db:
        assert booking.double_bookings(db, s), "naive mode should show the bug"


def test_race_postgres_safe_vs_naive(pg_factory):
    with pg_factory() as db:
        s = show(db)
        s2 = booking.create_show(db, "Naive", 1, 1).id
    assert len(_race(pg_factory, s, _safe, 100)) == 1
    _race(pg_factory, s2, lambda db, *a: booking.book_naive(db, *a, think_seconds=0.05), 20)
    with pg_factory() as db:
        assert booking.double_bookings(db, s) == []
        assert booking.double_bookings(db, s2)
