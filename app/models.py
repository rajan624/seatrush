from sqlalchemy import Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class Show(Base):
    __tablename__ = "shows"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    rows: Mapped[int] = mapped_column(Integer)
    cols: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[float] = mapped_column(Float)


class Seat(Base):
    """One row per seat. status: free | held | booked.
    A hold is only valid while hold_expires_at > now; an expired hold counts as free."""
    __tablename__ = "seats"
    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"), index=True)
    label: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(8), default="free")
    held_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    hold_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    booking_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (Index("ix_seat_show_label", "show_id", "label", unique=True),)


class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(ForeignKey("shows.id"), index=True)
    user: Mapped[str] = mapped_column(String(40))
    # same key sent twice (double click, network retry) => same booking, not two
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    mode: Mapped[str] = mapped_column(String(8), default="safe")  # safe | naive (demo)
    created_at: Mapped[float] = mapped_column(Float)


class BookingSeat(Base):
    """Which seats a booking got. Deliberately NO unique(seat_id) here so the naive demo can
    show a double booking; in production you would add it as a last line of defence."""
    __tablename__ = "booking_seats"
    id: Mapped[int] = mapped_column(primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"), index=True)


class SeatEvent(Base):
    """Append-only log of every attempt: feeds the live feed, the seat timeline and bot detection."""
    __tablename__ = "seat_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    show_id: Mapped[int] = mapped_column(Integer, index=True)
    seat_label: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    user: Mapped[str] = mapped_column(String(40), index=True)
    client_id: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(16))   # hold_ok hold_conflict book_ok book_fail release expired
    at: Mapped[float] = mapped_column(Float, index=True)
