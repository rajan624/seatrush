"""Bot detection. Rules compute the risk score from measured behaviour; the LLM only explains the
result in plain English for an ops person. If Gemini is off or fails, a template explanation is used.
Only aggregated numbers and a pseudonym (user_3) are sent to the LLM, never names."""
import re
import time
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.llm import gemini_json
from app.models import SeatEvent

REQUEST_ACTIONS = {"hold_ok", "hold_conflict", "book_ok", "book_fail", "release"}


def _signals(events: list) -> dict:
    """events: one user's SeatEvents sorted by time. Several seats in one request share a timestamp,
    so a 'request' = distinct (timestamp, action)."""
    reqs = sorted({(e.at, e.action) for e in events if e.action in REQUEST_ACTIONS})
    times = [t for t, _ in reqs]
    burst, j = 0, 0
    for i, t in enumerate(times):           # max requests inside any 1-second window
        while t - times[j] > 1.0:
            j += 1
        burst = max(burst, i - j + 1)
    gaps = [b - a for a, b in zip(times, times[1:]) if b > a]
    count = lambda act: sum(1 for e in events if e.action == act)  # noqa: E731
    return {
        "requests": len(reqs),
        "devices_or_tabs": len({e.client_id for e in events if e.action in REQUEST_ACTIONS}),
        "max_requests_per_second": burst,
        "fastest_gap_ms": int(min(gaps) * 1000) if gaps else None,
        "seats_held": count("hold_ok"),
        "lost_races": count("hold_conflict"),
        "seats_booked": count("book_ok"),
        "holds_expired_unpaid": count("expired"),
    }


def score(sig: dict) -> tuple[int, list[str]]:
    pts, why = 0, []
    if sig["max_requests_per_second"] >= 10:
        pts += 40
        why.append(f"{sig['max_requests_per_second']} requests within one second (a person manages 2-3)")
    elif sig["max_requests_per_second"] >= 5:
        pts += 15
        why.append(f"{sig['max_requests_per_second']} requests within one second")
    if sig["fastest_gap_ms"] is not None and sig["fastest_gap_ms"] < 80 and sig["requests"] >= 5:
        pts += 20
        why.append(f"actions only {sig['fastest_gap_ms']} ms apart")
    if sig["devices_or_tabs"] >= 4:
        pts += 25
        why.append(f"used {sig['devices_or_tabs']} different tabs/devices")
    if sig["holds_expired_unpaid"] >= 4:
        pts += 25
        why.append(f"held {sig['holds_expired_unpaid']} seats and let them expire without paying (seat hoarding)")
    if sig["lost_races"] >= 10 and sig["lost_races"] > 2 * max(1, sig["seats_held"]):
        pts += 15
        why.append(f"lost {sig['lost_races']} seat races (keeps hammering taken seats)")
    return min(100, pts), why


def verdict(points: int) -> str:
    return "likely_bot" if points >= 60 else "suspicious" if points >= 30 else "normal"


def _template(alias: str, v: str, why: list[str]) -> str:
    if v == "normal":
        return f"{alias} behaves like a normal customer."
    head = "very likely an automated bot" if v == "likely_bot" else "showing unusual behaviour"
    return f"{alias} is {head}: " + "; ".join(why) + "."


def _llm_explain(alias: str, sig: dict, points: int, v: str, why: list[str]) -> str | None:
    prompt = (
        "You help the operations team of a ticket booking site during a flash sale.\n"
        "A rule engine (not you) already scored one customer. Explain the result in 2-3 plain English "
        "sentences for a non-technical person, then suggest ONE proportionate action "
        "(e.g. show a CAPTCHA, rate-limit, cancel unpaid holds, or no action). Do not change the verdict.\n"
        f"Customer: {alias}\nVerdict: {v} (risk {points}/100)\nRules that fired: {why or 'none'}\n"
        f"Measured behaviour: {sig}\n"
        'Reply as JSON: {"explanation": "...", "action": "..."}')
    out, _ = gemini_json(prompt)
    if not out or not isinstance(out.get("explanation"), str):
        return None
    action = out.get("action") if isinstance(out.get("action"), str) else ""
    return (out["explanation"].strip() + (f" Suggested action: {action.strip()}" if action else ""))[:800]


_cache: dict[tuple, str] = {}


def suspicious(db: Session, show_id: int, explain: bool = False, min_points: int = 30,
               since: float | None = None) -> list[dict]:
    q = select(SeatEvent).where(SeatEvent.show_id == show_id)
    if since:
        q = q.where(SeatEvent.at >= since)
    by_user: dict[str, list] = defaultdict(list)
    for e in db.scalars(q.order_by(SeatEvent.at)).all():
        by_user[e.user].append(e)
    aliases = {u: f"user_{i + 1}" for i, u in enumerate(by_user)}
    out = []
    for user, evs in by_user.items():
        sig = _signals(evs)
        points, why = score(sig)
        if points < min_points:
            continue
        v = verdict(points)
        text, source = _template(user, v, why), "rules"
        if explain:
            key = (user, tuple(sorted(sig.items())))
            if key not in _cache:
                llm = _llm_explain(aliases[user], sig, points, v, why)
                if llm:
                    _cache[key] = llm
            if key in _cache:   # the LLM only ever saw the pseudonym; put the real name back for the admin
                text = re.sub(rf"\b{re.escape(aliases[user])}\b", user, _cache[key])
                source = "gemini"
        out.append({"user": user, "risk": points, "verdict": v, "reasons": why, "signals": sig,
                    "explanation": text, "explained_by": source})
    return sorted(out, key=lambda x: -x["risk"])


def seat_timeline(db: Session, show_id: int, label: str) -> dict:
    """Who tried to get this seat, in what order, and who won. Plain-English story from the log."""
    evs = db.scalars(select(SeatEvent).where(SeatEvent.show_id == show_id, SeatEvent.seat_label == label.upper())
                     .order_by(SeatEvent.at, SeatEvent.id)).all()
    items = [{"at": e.at, "user": e.user, "action": e.action} for e in evs]
    if not evs:
        return {"seat": label.upper(), "events": [], "story": f"Nobody has tried to get {label.upper()} yet."}
    t0 = evs[0].at
    lines = []
    for e in evs:
        dt = f"+{(e.at - t0) * 1000:.0f} ms" if e.at - t0 < 10 else time.strftime("%H:%M:%S", time.localtime(e.at))
        lines.append({"hold_ok": f"{dt}: {e.user} got the hold",
                      "hold_conflict": f"{dt}: {e.user} tried but it was already taken",
                      "book_ok": f"{dt}: {e.user} paid and booked it",
                      "book_fail": f"{dt}: {e.user} tried to pay but their hold had expired",
                      "release": f"{dt}: {e.user} released it",
                      "expired": f"{dt}: {e.user}'s hold expired, seat freed"}.get(e.action, f"{dt}: {e.action}"))
    winners = [e.user for e in evs if e.action == "book_ok"]
    losers = {e.user for e in evs if e.action == "hold_conflict"}
    story = (f"{label.upper()}: {len(losers)} other people lost the race. " if losers else "") + \
        (f"Booked by {winners[-1]}." if winners else "Not booked yet.")
    return {"seat": label.upper(), "events": items, "lines": lines, "story": story}
