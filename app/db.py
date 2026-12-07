from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(eng, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
        return eng
    # flash sale = many short concurrent transactions: give the pool room
    return create_engine(url, pool_size=30, max_overflow=30, pool_pre_ping=True)


engine = make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db(eng=None, seed=None):
    """Create tables (and optional seed data). With several uvicorn workers starting at once on
    Postgres, a session-level advisory lock makes sure only one of them does it at a time."""
    from app import models  # noqa: F401  (register tables)
    eng = eng or engine
    if eng.dialect.name != "postgresql":
        Base.metadata.create_all(eng)
        if seed:
            seed()
        return
    with eng.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(727001)"))
        try:
            Base.metadata.create_all(conn)
            conn.commit()
            if seed:
                seed()
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(727001)"))
            conn.commit()
