import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import ai
from app.config import get_settings
from app.main import app
from app.models import SeatEvent


@pytest.fixture()
def client(db_factory):
    with TestClient(app) as c:
        yield c


def H(user, tab="t1"):
    return {"X-User": user, "X-Client": tab}


def test_full_flow_with_live_updates(client):
    show = client.get("/api/shows").json()[0]
    sid = show["id"]
    assert len(client.get(f"/api/shows/{sid}/seats").json()["seats"]) == 50
    with client.websocket_connect(f"/ws/shows/{sid}") as ws:
        r = client.post(f"/api/shows/{sid}/hold", json={"seats": ["C3", "C4"]}, headers=H("Rajan"))
        assert r.status_code == 200 and r.json()["held"] == ["C3", "C4"]
        msg = json.loads(ws.receive_text())
        assert msg["type"] == "seats" and {c["label"] for c in msg["changes"]} == {"C3", "C4"}
        clash = client.post(f"/api/shows/{sid}/hold", json={"seats": ["C4"]}, headers=H("Amit", "t9"))
        assert clash.status_code == 409 and clash.json()["detail"]["taken"] == ["C4"]
        b = client.post(f"/api/shows/{sid}/book", json={"seats": ["C3", "C4"], "idempotency_key": "k1"},
                        headers=H("Rajan"))
        assert b.status_code == 201
        assert json.loads(ws.receive_text())["changes"][0]["status"] == "booked"
    again = client.post(f"/api/shows/{sid}/book", json={"seats": ["C3", "C4"], "idempotency_key": "k1"},
                        headers=H("Rajan"))
    assert again.json()["repeat"] is True and again.json()["booking_id"] == b.json()["booking_id"]
    st = client.get(f"/api/shows/{sid}/stats").json()
    assert st["booked"] == 2 and st["tickets_sold"] == 2 and st["double_bookings"] == []
    tl = client.get(f"/api/shows/{sid}/seats/c4/timeline").json()
    assert "Booked by Rajan" in tl["story"] and "1 other people lost" in tl["story"]


def test_bad_user_header_rejected(client):
    r = client.post("/api/shows/1/hold", json={"seats": ["A1"]}, headers={"X-User": "<script>"})
    assert r.status_code == 422


def _bot_events(db, sid):
    t = 5000.0
    for i in range(30):                      # 30 requests in ~0.6 s from 5 tabs
        db.add(SeatEvent(show_id=sid, seat_label=f"A{i % 10 + 1}", user="speedy", client_id=f"tab{i % 5}",
                         action="hold_conflict" if i % 3 else "hold_ok", at=t + i * 0.02))
    for i in range(5):
        db.add(SeatEvent(show_id=sid, seat_label=f"B{i + 1}", user="speedy", client_id="-", action="expired",
                         at=t + 400))
    db.add_all([SeatEvent(show_id=sid, seat_label="C1", user="normal", client_id="x", action="hold_ok", at=t),
                SeatEvent(show_id=sid, seat_label="C1", user="normal", client_id="x", action="book_ok", at=t + 40)])
    db.commit()


def test_bot_detection_rules(db):
    from app import booking
    sid = booking.create_show(db, "T", 2, 10).id
    _bot_events(db, sid)
    out = ai.suspicious(db, sid)
    assert [x["user"] for x in out] == ["speedy"]
    s = out[0]
    assert s["verdict"] == "likely_bot" and s["risk"] >= 60 and s["explained_by"] == "rules"
    assert s["signals"]["devices_or_tabs"] == 5 and s["signals"]["holds_expired_unpaid"] == 5


@respx.mock
def test_gemini_explains_but_cannot_change_verdict(db, monkeypatch):
    from app import booking
    monkeypatch.setattr(get_settings(), "gemini_api_key", "test-key")
    ai._cache.clear()
    route = respx.post(url__regex=r".*generativelanguage.*").mock(return_value=httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": json.dumps(
            {"explanation": "user_1 clicks faster than any human.", "action": "Show a CAPTCHA",
             "verdict": "normal"})}]}}]}))
    sid = booking.create_show(db, "T", 2, 10).id
    _bot_events(db, sid)
    s = ai.suspicious(db, sid, explain=True)[0]
    assert s["explained_by"] == "gemini" and s["verdict"] == "likely_bot"
    assert "CAPTCHA" in s["explanation"] and s["explanation"].startswith("speedy clicks")  # real name shown to admin
    sent = json.loads(route.calls[0].request.content)["contents"][0]["parts"][0]["text"]
    assert "speedy" not in sent and "user_1" in sent          # pseudonym only


@respx.mock
def test_gemini_down_falls_back_to_rules(db, monkeypatch):
    from app import booking
    monkeypatch.setattr(get_settings(), "gemini_api_key", "test-key")
    ai._cache.clear()
    respx.post(url__regex=r".*generativelanguage.*").mock(return_value=httpx.Response(503))
    sid = booking.create_show(db, "T", 2, 10).id
    _bot_events(db, sid)
    s = ai.suspicious(db, sid, explain=True)[0]
    assert s["explained_by"] == "rules" and "requests within one second" in s["explanation"]
