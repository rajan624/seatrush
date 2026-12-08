# SeatRush

**Live demo:** https://seatrush-e0lz.onrender.com

_Free hosting: the first request after a quiet spell can take about a minute, and demo data resets on restart (the live copy uses SQLite)._

A flash-sale seat booking backend. Hundreds of people click "Book" on the same seats in the same second, and **no seat is ever sold twice**. It includes a live seat map, a "race demo" that shows the classic overselling bug next to the fix, and a bot detector that uses AI to explain why a customer looks like a bot.

![Live seat map during a 1000-user load test](docs/07-load-test-live.png)

## What it does

- **Hold, then pay.** You pick seats and the server holds them for you for 5 minutes, like BookMyShow. Pay before the timer ends or the seats go back on sale.
- **Race-safe.** Each hold and each booking is a single conditional `UPDATE`, so the database decides who wins. A request for several seats gets all of them or none of them.
- **Live seat map.** Every change is pushed to all open browsers over WebSockets. With Redis pub/sub this works across many server processes.
- **Idempotent payments.** If the "Pay" request is retried (double click, network retry), the same idempotency key returns the same booking instead of charging twice. Re-using a key for a *different* booking is rejected with 409.
- **Bot watch.** Rules score each customer (requests per second, gap between clicks, number of tabs, unpaid holds, lost races). Gemini only *explains* the score in plain English. It cannot change the verdict, and it only ever sees a pseudonym (`user_3`), never the real name.
- **Seat story.** "Who got seat C5?" shows every attempt on that seat in order, with millisecond timing.
- **Race demo.** Fires 20 buyers at one seat. Safe mode sells it once; naive mode (check, then write) sells it several times.

## Measured results

Load test: 1000 customers + 3 bots on a 50-seat show. Customers who lose a seat try other seats up to 3 times.
Setup: one cloud machine with 4 CPUs, uvicorn with 4 workers, Postgres 16, Redis 7. **The load generator ran on the same machine**, so latency includes the client fighting the server for CPU.

| | Safe mode | Naive mode (the bug) |
|---|---|---|
| Requests | 2,974 | 2,893 |
| Throughput | 205 req/s | 301 req/s |
| p50 / p95 latency | 1.4 s / 11.0 s | 0.9 s / 7.0 s |
| Tickets sold for 50 seats | **50** | **79** |
| Seats sold more than once | **0** | **12** |
| Server errors | 0 | 0 |
| Bots flagged (3 real bots) | 3, no false positives | 3, no false positives |

Raw output: [`loadtest/result-safe.json`](loadtest/result-safe.json), [`loadtest/result-naive.json`](loadtest/result-naive.json).

Honest notes:
- Naive mode is "faster" only because it skips the safety work and oversells 29 tickets.
- Latency is high because 1000 users arrive in the same instant on one small machine with the load generator on it. This test is about **correctness under contention**, not raw speed.
- There is also a test that sends 100 threads at the same seat on real Postgres: exactly 1 winner.

## Screenshots

| Two buyers, live | Race demo: naive | Race demo: safe |
|---|---|---|
| ![](docs/01-hold-live.png) | ![](docs/04-race-naive.png) | ![](docs/05-race-safe.png) |

| Seat story | Bot watch |
|---|---|
| ![](docs/03-booked-and-seat-story.png) | ![](docs/08-bot-watch.png) |

## How it works

```
 Browser ──HTTP──> FastAPI worker 1 ─┐              ┌─> Postgres  (seat state: the single source of truth)
 Browser ──HTTP──> FastAPI worker 2 ─┼─ SQLAlchemy ─┤
 Browser <──WS──── FastAPI worker N ─┘              └─> Redis pub/sub (seat changes fan out to every worker's WebSockets)
                          │
                          └─> Gemini (optional): explains bot scores, pseudonyms only
```

The key line, in `app/booking.py`:

```sql
UPDATE seats SET status='held', held_by=:me, hold_expires_at=:now+300
WHERE show_id=:show AND label IN (:seats)
  AND (status='free' OR (status='held' AND (hold_expires_at < :now OR held_by=:me)))
```

If the number of rows updated is not equal to the number of seats asked for, someone else got at least one of them: roll back and return `409` with the list of taken seats. The check and the write are one atomic statement, so two requests cannot both pass the check. Booking works the same way (`WHERE status='held' AND held_by=:me AND hold_expires_at >= :now`).

Expired holds count as free straight away (in the `WHERE` above), and a background sweeper also releases them every few seconds so the map stays accurate.

## Run it

Quick start (SQLite, no Docker):

```bash
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env                                  # Windows: copy .env.example .env
uvicorn app.main:app --reload
# open http://localhost:8000  (open a second browser window to see live updates)
```

With Postgres + Redis + 4 workers (closest to production):

```bash
docker compose up --build
# open http://localhost:8000
```

Load test (in another terminal while the server runs):

```bash
python loadtest/run.py --url http://localhost:8000 --users 1000 --mode safe --wait 5
# it prints a link like http://localhost:8000/?show=3 : open it within 5 s to watch seats fill up live
python loadtest/run.py --url http://localhost:8000 --users 1000 --mode naive
```

Tests:

```bash
pytest -q                                                       # SQLite
PG_TEST_URL=postgresql+psycopg2://seat:seat@localhost:5432/seattest pytest -q   # + the Postgres race test
```

AI explanations are optional: put a free Gemini key in `.env` as `GEMINI_API_KEY`. Without it the bot watch still works and uses rule-based text.

## API

| Method | Path | What it does |
|---|---|---|
| GET | `/api/shows` | List shows |
| POST | `/api/shows` | Create a show (`name`, `rows`, `cols`) |
| GET | `/api/shows/{id}/seats` | Seat map |
| POST | `/api/shows/{id}/hold` | Hold seats for 5 minutes (`409` + taken seats if you lose) |
| POST | `/api/shows/{id}/release` | Give your held seats back |
| POST | `/api/shows/{id}/book` | Pay for your held seats (`idempotency_key` required) |
| POST | `/api/shows/{id}/book_naive` | The buggy version, only when `DEMO_UNSAFE=1` |
| GET | `/api/shows/{id}/stats` | Free / held / booked / double-booked |
| GET | `/api/shows/{id}/suspicious?explain=1` | Bot scores (+ AI explanation) |
| GET | `/api/shows/{id}/seats/{label}/timeline` | Every attempt on one seat |
| WS | `/ws/shows/{id}` | Live seat changes |

The caller is identified by the `X-User` header (and `X-Client` for the tab).

## Limitations (on purpose, to keep the project small)

- No real login or payment gateway: `X-User` is trusted, and "Pay" just confirms the hold. In production this would be a JWT and a payment webhook.
- Admin endpoints (reset, bot scan, naive booking) have no auth. Set `DEMO_UNSAFE=0` outside a demo.
- Bot rules are hand-tuned on simulated traffic, not trained on real data.
- One Postgres primary. For a much bigger sale I would shard by show and put a Redis queue (a "waiting room") in front of the hold step.

## Tech

Python 3.12, FastAPI, SQLAlchemy 2, Postgres 16 (SQLite for quick start), Redis pub/sub, WebSockets, Gemini API (free tier), pytest, Docker, GitHub Actions.
