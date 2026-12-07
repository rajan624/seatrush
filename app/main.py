import asyncio
import contextlib
import re
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app import ai, booking
from app.booking import BookingError
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.live import hub
from app.models import Show

STATIC = Path(__file__).parent / "static"
NAME = re.compile(r"^[A-Za-z0-9 _.\-]{1,40}$")


def ensure_demo_show():
    with SessionLocal() as db:
        if db.scalar(select(Show.id).limit(1)) is None:
            booking.create_show(db, "Flash Sale: Demo Concert", 5, 10)


async def sweeper():
    while True:
        await asyncio.sleep(get_settings().sweep_every_seconds)
        try:
            freed = await run_in_threadpool(_sweep)
            for show_id, changes in freed.items():
                await hub.publish(show_id, {"type": "seats", "changes": [c.__dict__ for c in changes]})
        except Exception:  # never let the sweeper die
            pass


def _sweep():
    with SessionLocal() as db:
        return booking.sweep_expired(db)


@contextlib.asynccontextmanager
async def lifespan(_app):
    init_db(seed=ensure_demo_show)
    await hub.start()
    task = asyncio.create_task(sweeper())
    yield
    task.cancel()
    await hub.stop()


app = FastAPI(title="SeatRush", lifespan=lifespan)


def who(x_user: str = Header(...), x_client: str = Header("web")) -> tuple[str, str]:
    if not NAME.match(x_user.strip()):
        raise HTTPException(422, "X-User: 1-40 letters, digits, space, _ . -")
    return x_user.strip(), x_client[:40]


class SeatsIn(BaseModel):
    seats: list[str] = Field(..., max_length=20)


class BookIn(SeatsIn):
    idempotency_key: str = Field(..., min_length=1, max_length=64)


class ShowIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    rows: int = 5
    cols: int = 10


async def _run(fn, *args):
    def work():
        with SessionLocal() as db:
            return fn(db, *args)
    try:
        return await run_in_threadpool(work)
    except BookingError as e:
        raise HTTPException(e.status, {"message": str(e), "taken": e.taken}) from None


async def _publish(show_id, res):
    if res.changes:
        await hub.publish(show_id, {"type": "seats", "changes": [c.__dict__ for c in res.changes]})


def _show_or_404(db, show_id):
    s = db.get(Show, show_id)
    if not s:
        raise BookingError("Show not found", 404)
    return s


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
def health():
    s = get_settings()
    return {"ok": True, "db": s.database_url.split(":")[0], "live": "redis" if s.redis_url else "in-process",
            "ai": "gemini" if s.gemini_api_key else "rules-only", "hold_seconds": s.hold_seconds,
            "demo_unsafe": s.demo_unsafe}


@app.get("/api/shows")
async def list_shows():
    def q(db):
        return [{"id": s.id, "name": s.name, "rows": s.rows, "cols": s.cols}
                for s in db.scalars(select(Show).order_by(Show.id)).all()]
    return await _run(q)


@app.post("/api/shows", status_code=201)
async def create_show(body: ShowIn):
    s = await _run(booking.create_show, body.name, body.rows, body.cols)
    return {"id": s.id, "name": s.name, "rows": s.rows, "cols": s.cols}


@app.get("/api/shows/{show_id}/seats")
async def seats(show_id: int):
    def q(db):
        s = _show_or_404(db, show_id)
        return {"show": {"id": s.id, "name": s.name, "rows": s.rows, "cols": s.cols},
                "seats": booking.seat_map(db, show_id), "server_time": time.time(),
                "viewers": hub.viewers(show_id)}
    return await _run(q)


@app.post("/api/shows/{show_id}/hold")
async def hold(show_id: int, body: SeatsIn, u=Depends(who)):
    res = await _run(booking.hold, show_id, body.seats, *u)
    await _publish(show_id, res)
    return {"held": res.seats, "expires_at": res.expires_at}


@app.post("/api/shows/{show_id}/release")
async def release(show_id: int, body: SeatsIn, u=Depends(who)):
    res = await _run(booking.release, show_id, body.seats, *u)
    await _publish(show_id, res)
    return {"released": res.seats}


@app.post("/api/shows/{show_id}/book", status_code=201)
async def book(show_id: int, body: BookIn, u=Depends(who)):
    res = await _run(booking.book, show_id, body.seats, *u, body.idempotency_key)
    await _publish(show_id, res)
    return {"booking_id": res.booking_id, "seats": res.seats, "repeat": res.replay}


@app.post("/api/shows/{show_id}/book_naive", status_code=201)
async def book_naive(show_id: int, body: BookIn, u=Depends(who)):
    if not get_settings().demo_unsafe:
        raise HTTPException(404, "Disabled")
    res = await _run(booking.book_naive, show_id, body.seats, *u, body.idempotency_key)
    await _publish(show_id, res)
    return {"booking_id": res.booking_id, "seats": res.seats}


@app.post("/api/shows/{show_id}/reset")
async def reset(show_id: int):
    if not get_settings().demo_unsafe:
        raise HTTPException(404, "Disabled")
    await _run(booking.reset_show, show_id)
    await hub.publish(show_id, {"type": "reset"})
    return {"ok": True}


@app.get("/api/shows/{show_id}/stats")
async def show_stats(show_id: int):
    return await _run(booking.stats, show_id)


@app.get("/api/shows/{show_id}/suspicious")
async def show_suspicious(show_id: int, explain: bool = Query(False)):
    return await _run(ai.suspicious, show_id, explain)


@app.get("/api/shows/{show_id}/seats/{label}/timeline")
async def timeline(show_id: int, label: str):
    return await _run(ai.seat_timeline, show_id, label)


@app.websocket("/ws/shows/{show_id}")
async def ws_show(ws: WebSocket, show_id: int):
    await ws.accept()
    hub.join(show_id, ws)
    try:
        while True:
            await ws.receive_text()   # keepalive pings from the browser; updates go server -> client
    except WebSocketDisconnect:
        pass
    finally:
        hub.leave(show_id, ws)
