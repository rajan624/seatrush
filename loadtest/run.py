"""Flash-sale load test: N users hit the same show at the same moment.

    python loadtest/run.py --url http://localhost:8000 --users 1000 --mode safe
    python loadtest/run.py --url http://localhost:8000 --users 1000 --mode naive

Each user wants 1-2 seats, mostly from the front rows (that's where the fight is). Safe mode = hold
then book (the real flow). Naive mode = the buggy check-then-write endpoint. A few bots also hammer
the server from several tabs so the AI bot detector has something to find.
Prints: requests, latency p50/p95/p99, throughput, tickets sold vs seats, double bookings."""
import argparse
import asyncio
import json
import sys
import random
import statistics
import time
import uuid

import httpx


def pick_seats(rows, cols, rng):
    row = min(int(rng.expovariate(0.9)), rows - 1)          # front rows are popular
    c = rng.randrange(cols)
    seats = [f"{chr(65 + row)}{c + 1}"]
    if rng.random() < 0.5 and c + 1 < cols:
        seats.append(f"{chr(65 + row)}{c + 2}")
    return seats


async def customer(cl, base, sid, i, rows, cols, mode, lat, outcome, rng):
    h = {"X-User": f"user{i}", "X-Client": f"tab{i}"}
    seats = pick_seats(rows, cols, rng)
    for attempt in range(3):                               # people retry other seats when they lose
        t0 = time.perf_counter()
        if mode == "naive":
            r = await cl.post(f"{base}/api/shows/{sid}/book_naive", headers=h,
                              json={"seats": seats, "idempotency_key": uuid.uuid4().hex})
            lat.append(time.perf_counter() - t0)
            if r.status_code == 201:
                outcome["booked"] += 1
                return
        else:
            r = await cl.post(f"{base}/api/shows/{sid}/hold", headers=h, json={"seats": seats})
            lat.append(time.perf_counter() - t0)
            if r.status_code == 200:
                t1 = time.perf_counter()
                b = await cl.post(f"{base}/api/shows/{sid}/book", headers=h,
                                  json={"seats": seats, "idempotency_key": f"{sid}-u{i}-{attempt}"})
                lat.append(time.perf_counter() - t1)
                if b.status_code == 201:
                    outcome["booked"] += 1
                    return
        if r.status_code >= 500:
            outcome["errors"] += 1
        else:
            outcome["lost"] += 1
        seats = pick_seats(rows, cols, rng)
    outcome["gave_up"] += 1


async def bot(cl, base, sid, name, rows, cols, rng):
    for k in range(30):
        h = {"X-User": name, "X-Client": f"{name}-tab{k % 6}"}
        await cl.post(f"{base}/api/shows/{sid}/hold", headers=h, json={"seats": pick_seats(rows, cols, rng)})
        await asyncio.sleep(0.01)


async def main(a):
    rng = random.Random(a.seed)
    limits = httpx.Limits(max_connections=a.concurrency, max_keepalive_connections=a.concurrency)
    async with httpx.AsyncClient(timeout=60, limits=limits) as cl:
        show = (await cl.post(f"{a.url}/api/shows", json={"name": f"Load test {a.mode}", "rows": a.rows,
                                                          "cols": a.cols})).json()
        sid = show["id"]
        print(f"Watch it live: {a.url}/?show={sid}", file=sys.stderr)
        await asyncio.sleep(a.wait)
        lat, outcome = [], {"booked": 0, "lost": 0, "gave_up": 0, "errors": 0}
        t0 = time.perf_counter()
        tasks = [customer(cl, a.url, sid, i, a.rows, a.cols, a.mode, lat, outcome, random.Random(rng.random()))
                 for i in range(a.users)]
        tasks += [bot(cl, a.url, sid, f"bot{j}", a.rows, a.cols, random.Random(j)) for j in range(a.bots)]
        await asyncio.gather(*tasks)
        wall = time.perf_counter() - t0
        st = (await cl.get(f"{a.url}/api/shows/{sid}/stats")).json()
        sus = (await cl.get(f"{a.url}/api/shows/{sid}/suspicious")).json()
    lat.sort()
    q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))] * 1000  # noqa: E731
    res = {
        "mode": a.mode, "users": a.users, "bots": a.bots, "seats": st["seats"], "requests": len(lat),
        "wall_s": round(wall, 2), "req_per_s": round(len(lat) / wall, 1),
        "p50_ms": round(q(0.50), 1), "p95_ms": round(q(0.95), 1), "p99_ms": round(q(0.99), 1),
        "mean_ms": round(statistics.mean(lat) * 1000, 1),
        "tickets_sold": st["tickets_sold"], "seats_marked_booked": st["booked"],
        "double_booked_seats": len(st["double_bookings"]), "customers_booked": outcome["booked"],
        "server_errors": outcome["errors"],
        "flagged_users": [(s["user"], s["verdict"], s["risk"]) for s in sus],
    }
    print(json.dumps(res, indent=2))
    return res


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=1000)
    p.add_argument("--bots", type=int, default=3)
    p.add_argument("--rows", type=int, default=5)
    p.add_argument("--cols", type=int, default=10)
    p.add_argument("--mode", choices=["safe", "naive"], default="safe")
    p.add_argument("--concurrency", type=int, default=200)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--wait", type=float, default=0, help="seconds to wait so you can open the live page first")
    asyncio.run(main(p.parse_args()))
