"""Seat booking core. Every write is ONE conditional UPDATE, so the database itself decides who
wins a race: the WHERE clause re-checks the seat state while the row is locked, and we compare
rowcount with the number of seats asked for (all-or-nothing). No read-then-write gaps.

`book_naive` is the classic bug kept on purpose for the demo: it reads, thinks, then writes."""
import string
import time
from dataclasses import dataclass, field

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Booking, BookingSeat, Seat, SeatEvent, Show


class BookingError(Exception):
    def __init__(self, msg: str, status: int = 409, taken: list[str] | None = None):
        super().__init__(msg)
        self.status, self.taken = status, taken or []


@dataclass
class Change:
    label: str
    status: str
    held_by: str | None = None
    expires_at: float | None = None


@dataclass
class Result:
    seats: list[str]
    changes: list[Change] = field(default_factory=list)
    booking_id: int | None = None
    expires_at: float | None = None
    replay: bool = False   # idempotent repeat of an earlier booking


def seat_labels(rows: int, cols: int) -> list[str]:
    return [f"{string.ascii_uppercase[r]}{c + 1}" for r in range(rows) for c in range(cols)]


def create_show(db: Session, name: str, rows: int, cols: int, now: float | None = None) -> Show:
    if not (1 <= rows <= 26 and 1 <= cols <= 40):
        raise BookingError("rows must be 1-26 and cols 1-40", 422)
    show = Show(name=name[:120], rows=rows, cols=cols, created_at=now or time.time())
    db.add(show)
    db.flush()
    db.add_all(Seat(show_id=show.id, label=lab) for lab in seat_labels(rows, cols))
    db.commit()
    return show


def _clean(labels: list[str]) -> list[str]:
    s = get_settings()
    out = sorted({str(x).strip().upper() for x in labels if str(x).strip()})
    if not out:
        raise BookingError("Pick at least one seat", 422)
    if len(out) > s.max_seats_per_booking:
        raise BookingError(f"Max {s.max_seats_per_booking} seats per booking", 422)
    return out


def _log(db, show_id, labels, user, client, action, now):
    db.add_all(SeatEvent(show_id=show_id, seat_label=lab, user=user, client_id=client, action=action, at=now)
               for lab in (labels or [None]))


def _retry(fn):
    """Postgres may abort a transaction with a deadlock/serialization error under heavy contention.
    Seats are always locked in label order (sorted, index scan) which makes deadlocks rare; retry anyway."""
    def wrapper(db: Session, *a, **kw):
        for attempt in range(3):
            try:
                return fn(db, *a, **kw)
            except OperationalError:
                db.rollback()
                if attempt == 2:
                    raise
                time.sleep(0.01 * (attempt + 1))
    return wrapper


def _exists(db, show_id, labels):
    found = db.scalars(select(Seat.label).where(Seat.show_id == show_id, Seat.label.in_(labels))).all()
    missing = sorted(set(labels) - set(found))
    if missing:
        raise BookingError(f"No such seat: {', '.join(missing)}", 404)


@_retry
def hold(db: Session, show_id: int, labels: list[str], user: str, client: str, now: float | None = None) -> Result:
    """Reserve seats for HOLD_SECONDS. Free seats, expired holds and your own holds can be (re)held."""
    s, now = get_settings(), now or time.time()
    labels = _clean(labels)
    _exists(db, show_id, labels)
    already = db.scalar(select(func.count()).select_from(Seat).where(
        Seat.show_id == show_id, Seat.status == "held", Seat.held_by == user,
        Seat.hold_expires_at >= now, Seat.label.not_in(labels)))
    if already + len(labels) > s.max_seats_per_booking:
        raise BookingError(f"You can hold at most {s.max_seats_per_booking} seats", 422)
    expires = now + s.hold_seconds
    res = db.execute(
        update(Seat)
        .where(Seat.show_id == show_id, Seat.label.in_(labels),
               or_(Seat.status == "free",
                   and_(Seat.status == "held", or_(Seat.hold_expires_at < now, Seat.held_by == user))))
        .values(status="held", held_by=user, hold_expires_at=expires)
        .execution_options(synchronize_session=False))
    if res.rowcount != len(labels):          # someone else got at least one of them: undo all
        db.rollback()
        taken = taken_now(db, show_id, labels, user, now)
        _log(db, show_id, taken or labels, user, client, "hold_conflict", now)
        db.commit()
        raise BookingError("Sorry, someone just took " + ", ".join(taken or labels), 409, taken)
    _log(db, show_id, labels, user, client, "hold_ok", now)
    db.commit()
    return Result(labels, [Change(lab, "held", user, expires) for lab in labels], expires_at=expires)


def taken_now(db, show_id, labels, user, now) -> list[str]:
    rows = db.execute(select(Seat.label, Seat.status, Seat.held_by, Seat.hold_expires_at)
                      .where(Seat.show_id == show_id, Seat.label.in_(labels))).all()
    return [r.label for r in rows if r.status == "booked"
            or (r.status == "held" and r.held_by != user and (r.hold_expires_at or 0) >= now)]


@_retry
def release(db: Session, show_id: int, labels: list[str], user: str, client: str, now: float | None = None) -> Result:
    now = now or time.time()
    labels = _clean(labels)
    res = db.execute(update(Seat).where(Seat.show_id == show_id, Seat.label.in_(labels), Seat.status == "held",
                                        Seat.held_by == user)
                     .values(status="free", held_by=None, hold_expires_at=None)
                     .execution_options(synchronize_session=False))
    _log(db, show_id, labels, user, client, "release", now)
    db.commit()
    return Result(labels, [Change(lab, "free") for lab in labels] if res.rowcount else [])


def _existing_booking(db, key, user, show_id, labels):
    """Replay of an earlier request with the same key. Like Stripe: same key + different request = error,
    never a silent 'success' for a booking that is not what the caller asked for."""
    b = db.scalar(select(Booking).where(Booking.idempotency_key == key))
    if b is None:
        return None
    if b.user != user:
        raise BookingError("Idempotency key belongs to another user", 422)
    done = list(db.scalars(select(Seat.label).join(BookingSeat, BookingSeat.seat_id == Seat.id)
                           .where(BookingSeat.booking_id == b.id).order_by(Seat.label)).all())
    if b.show_id != show_id or done != sorted(labels):
        raise BookingError("This idempotency key was already used for a different booking", 409)
    return Result(done, booking_id=b.id, replay=True)


@_retry
def book(db: Session, show_id: int, labels: list[str], user: str, client: str, key: str,
         now: float | None = None) -> Result:
    """Turn YOUR live holds into a booking (the 'pay' step). Same idempotency key => same booking."""
    now = now or time.time()
    labels = _clean(labels)
    if not key or len(key) > 64:
        raise BookingError("idempotency_key (1-64 chars) is required", 422)
    if (prev := _existing_booking(db, key, user, show_id, labels)) is not None:
        return prev
    b = Booking(show_id=show_id, user=user, idempotency_key=key, mode="safe", created_at=now)
    db.add(b)
    try:
        db.flush()
    except IntegrityError:                    # same key raced in from a second click
        db.rollback()
        return _existing_booking(db, key, user, show_id, labels)
    res = db.execute(
        update(Seat)
        .where(Seat.show_id == show_id, Seat.label.in_(labels), Seat.status == "held",
               Seat.held_by == user, Seat.hold_expires_at >= now)
        .values(status="booked", booking_id=b.id, hold_expires_at=None)
        .execution_options(synchronize_session=False))
    if res.rowcount != len(labels):
        db.rollback()
        _log(db, show_id, labels, user, client, "book_fail", now)
        db.commit()
        raise BookingError("Your hold expired or the seats are not held by you. Please select again.", 409)
    seat_ids = db.scalars(select(Seat.id).where(Seat.show_id == show_id, Seat.label.in_(labels))).all()
    db.add_all(BookingSeat(booking_id=b.id, seat_id=sid) for sid in seat_ids)
    _log(db, show_id, labels, user, client, "book_ok", now)
    db.commit()
    return Result(labels, [Change(lab, "booked", user) for lab in labels], booking_id=b.id)


def book_naive(db: Session, show_id: int, labels: list[str], user: str, client: str, key: str,
               now: float | None = None, think_seconds: float = 0.02) -> Result:
    """THE BUG, for the demo only: check, then (after some 'work') write without re-checking.
    Two requests that both pass the check will both book the same seat."""
    now = now or time.time()
    labels = _clean(labels)
    seats = db.execute(select(Seat.id, Seat.status).where(Seat.show_id == show_id, Seat.label.in_(labels))).all()
    if len(seats) != len(labels):
        raise BookingError("No such seat", 404)
    if any(s.status == "booked" for s in seats):
        db.rollback()
        raise BookingError("Already booked", 409)
    time.sleep(think_seconds)                 # payment call, validation... the race window
    b = Booking(show_id=show_id, user=user, idempotency_key=key, mode="naive", created_at=now)
    db.add(b)
    db.flush()
    db.add_all(BookingSeat(booking_id=b.id, seat_id=s.id) for s in seats)
    db.execute(update(Seat).where(Seat.id.in_([s.id for s in seats]))
               .values(status="booked", booking_id=b.id, held_by=None, hold_expires_at=None)
               .execution_options(synchronize_session=False))
    _log(db, show_id, labels, user, client, "book_ok", now)
    db.commit()
    return Result(labels, [Change(lab, "booked", user) for lab in labels], booking_id=b.id)


def sweep_expired(db: Session, now: float | None = None) -> dict[int, list[Change]]:
    """Free holds whose time ran out (also treated as free lazily by hold())."""
    now = now or time.time()
    rows = db.execute(select(Seat.id, Seat.show_id, Seat.label, Seat.held_by)
                      .where(Seat.status == "held", Seat.hold_expires_at < now)).all()
    if not rows:
        return {}
    res = db.execute(update(Seat).where(Seat.id.in_([r.id for r in rows]), Seat.status == "held",
                                        Seat.hold_expires_at < now)
                     .values(status="free", held_by=None, hold_expires_at=None)
                     .execution_options(synchronize_session=False))
    out: dict[int, list[Change]] = {}
    if res.rowcount:
        for r in rows:
            out.setdefault(r.show_id, []).append(Change(r.label, "free"))
            db.add(SeatEvent(show_id=r.show_id, seat_label=r.label, user=r.held_by or "-", client_id="-",
                             action="expired", at=now))
    db.commit()
    return out


def seat_map(db: Session, show_id: int, now: float | None = None) -> list[dict]:
    now = now or time.time()
    rows = db.execute(select(Seat.label, Seat.status, Seat.held_by, Seat.hold_expires_at)
                      .where(Seat.show_id == show_id).order_by(Seat.id)).all()
    out = []
    for r in rows:
        live_hold = r.status == "held" and (r.hold_expires_at or 0) >= now
        status = "booked" if r.status == "booked" else ("held" if live_hold else "free")
        out.append({"label": r.label, "status": status,
                    "held_by": r.held_by if status != "free" else None,
                    "expires_at": r.hold_expires_at if live_hold else None})
    return out


def double_bookings(db: Session, show_id: int) -> list[dict]:
    """Seats that ended up in more than one booking. Must be [] in safe mode."""
    q = (select(Seat.label, func.count(BookingSeat.id).label("n"))
         .join(BookingSeat, BookingSeat.seat_id == Seat.id)
         .where(Seat.show_id == show_id).group_by(Seat.label).having(func.count(BookingSeat.id) > 1))
    return [{"seat": r.label, "bookings": r.n} for r in db.execute(q).all()]


def stats(db: Session, show_id: int, now: float | None = None) -> dict:
    m = seat_map(db, show_id, now)
    count = lambda st: sum(1 for x in m if x["status"] == st)  # noqa: E731
    seats_sold = db.scalar(select(func.count(BookingSeat.id)).join(Booking, Booking.id == BookingSeat.booking_id)
                           .where(Booking.show_id == show_id))
    ev = dict(db.execute(select(SeatEvent.action, func.count()).where(SeatEvent.show_id == show_id)
                         .group_by(SeatEvent.action)).all())
    return {"seats": len(m), "free": count("free"), "held": count("held"), "booked": count("booked"),
            "tickets_sold": seats_sold, "double_bookings": double_bookings(db, show_id), "events": ev}


def reset_show(db: Session, show_id: int):
    ids = db.scalars(select(Booking.id).where(Booking.show_id == show_id)).all()
    if ids:
        db.execute(delete(BookingSeat).where(BookingSeat.booking_id.in_(ids)))
        db.execute(delete(Booking).where(Booking.id.in_(ids)))
    db.execute(delete(SeatEvent).where(SeatEvent.show_id == show_id))
    db.execute(update(Seat).where(Seat.show_id == show_id)
               .values(status="free", held_by=None, hold_expires_at=None, booking_id=None))
    db.commit()
