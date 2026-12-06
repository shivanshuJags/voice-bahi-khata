"""Error handling of the FastAPI server: bad client messages, access code, limits, bad owner actions,
Gemini failures. Most checks need no Gemini; the two Gemini-failure checks open (and fail) a real connection.

Usage:  python -X utf8 tests/server_errors.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402
from db import Khata  # noqa: E402

CODE = "test-code"


def fresh() -> TestClient:
    server.khata = Khata(Path(tempfile.mkdtemp()) / "t.db")
    server.ACCESS_CODE = CODE
    server.hub.bridges.clear()
    server.hub.clients.clear()
    return TestClient(server.app)


def recv_until(ws, pred, limit=12.0) -> list[dict]:
    """Read JSON events until pred(event) is true; returns all events read."""
    out, t0 = [], time.time()
    while time.time() - t0 < limit:
        m = ws.receive()
        if m.get("type") == "websocket.close":
            out.append({"type": "_closed"})
            return out
        if m.get("text"):
            e = json.loads(m["text"])
            out.append(e)
            if pred(e):
                return out
    out.append({"type": "_timeout"})
    return out


def is_status(*names):
    return lambda e: e.get("type") == "status" and e.get("status") in names


# ----------------------------------------------------------------------------- websocket
def t_bad_json_keeps_connection():
    with fresh().websocket_connect("/ws") as ws:
        recv_until(ws, lambda e: e["type"] == "state")
        ws.send_text("this is not json")
        ws.send_text("[1, 2, 3]")
        ws.send_text(json.dumps({"type": "start", "code": "wrong"}))
        ev = recv_until(ws, is_status("error"))
        assert ev[-1].get("auth"), f"connection did not survive bad JSON: {ev[-1]}"


def t_messages_before_start_are_ignored():
    with fresh().websocket_connect("/ws") as ws:
        recv_until(ws, lambda e: e["type"] == "state")
        ws.send_bytes(b"\x00\x01" * 256)                       # audio before a session
        ws.send_text(json.dumps({"type": "text", "text": "Murugan ko 300"}))
        ws.send_text(json.dumps({"type": "stop"}))
        ws.send_text(json.dumps({"type": "something_else"}))
        ws.send_text(json.dumps({"type": "start", "code": "wrong"}))
        ev = recv_until(ws, is_status("error"))
        assert ev[-1].get("auth"), f"server stopped answering: {ev[-1]}"


def t_wrong_and_missing_code():
    with fresh().websocket_connect("/ws") as ws:
        recv_until(ws, lambda e: e["type"] == "state")
        for msg in ({"type": "start"}, {"type": "start", "code": ""}, {"type": "start", "code": CODE + "x"}):
            ws.send_text(json.dumps(msg))
            ev = recv_until(ws, is_status("closed"))
            assert any(e.get("auth") for e in ev), f"{msg} was not rejected: {ev}"


def t_session_limit():
    c = fresh()
    server.hub.bridges.update({object() for _ in range(server.MAX_LIVE_SESSIONS)})
    with c.websocket_connect("/ws") as ws:
        recv_until(ws, lambda e: e["type"] == "state")
        ws.send_text(json.dumps({"type": "start", "code": CODE}))
        ev = recv_until(ws, is_status("error"))
        assert "bahut log" in ev[-1].get("error", ""), f"limit not enforced: {ev[-1]}"
    server.hub.bridges.clear()


def t_session_time_limit():
    """A live session is stopped after MAX_SESSION_SECONDS (Gemini replaced by a fake bridge)."""
    c = fresh()
    real_run, real_max = server.LiveBridge.run, server.MAX_SESSION_S

    async def fake_run(self):
        await self.conn.json({"type": "status", "status": "live"})
        while not self.closed:
            await asyncio.sleep(0.05)
        await self.conn.json({"type": "status", "status": "closed"})

    server.LiveBridge.run, server.MAX_SESSION_S = fake_run, 1
    try:
        with c.websocket_connect("/ws") as ws:
            recv_until(ws, lambda e: e["type"] == "state")
            ws.send_text(json.dumps({"type": "start", "code": CODE}))
            ev = recv_until(ws, is_status("closed"), limit=6)
            assert any("minute" in e.get("error", "") for e in ev), f"session was not time-limited: {ev}"
    finally:
        server.LiveBridge.run, server.MAX_SESSION_S = real_run, real_max


def t_gemini_bad_model_reports_error():
    c = fresh()
    real = server.MODEL
    server.MODEL = "models/no-such-live-model"
    try:
        with c.websocket_connect("/ws") as ws:
            recv_until(ws, lambda e: e["type"] == "state")
            ws.send_text(json.dumps({"type": "start", "code": CODE}))
            ev = recv_until(ws, is_status("closed"), limit=20)
            assert any(e.get("status") == "error" for e in ev), f"no error shown for a bad model: {ev}"
            ws.send_text(json.dumps({"type": "start", "code": "wrong"}))
            assert recv_until(ws, is_status("error"))[-1].get("auth"), "server stuck after Gemini failure"
    finally:
        server.MODEL = real


def t_gemini_missing_key_reports_error():
    c = fresh()
    saved = {k: os.environ.pop(k) for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY") if k in os.environ}
    try:
        with c.websocket_connect("/ws") as ws:
            recv_until(ws, lambda e: e["type"] == "state")
            ws.send_text(json.dumps({"type": "start", "code": CODE}))
            ev = recv_until(ws, is_status("closed"), limit=10)
            assert any(e.get("status") == "error" for e in ev), f"no error shown without an API key: {ev}"
    finally:
        os.environ.update(saved)


# ----------------------------------------------------------------------------- owner REST API
def t_owner_actions_need_code():
    c = fresh()
    assert c.post("/api/reset").status_code == 403
    assert c.post("/api/reset", headers={"X-Access-Code": "nope"}).status_code == 403
    assert c.post("/api/reset", headers={"X-Access-Code": CODE}).status_code == 200


def t_unknown_approval_and_escalation():
    c = fresh()
    h = {"X-Access-Code": CODE}
    r = c.post("/api/approvals/A999", json={"decision": "approve"}, headers=h)
    assert r.status_code < 500, f"unknown approval -> {r.status_code}"
    r = c.post("/api/escalations/X999/resolve", headers=h)
    assert r.status_code < 500, f"unknown escalation -> {r.status_code}"
    r = c.post("/api/approvals/A999", content=b"not json", headers={**h, "Content-Type": "application/json"})
    assert r.status_code < 500, f"bad approval body -> {r.status_code}"


def t_approval_decided_twice():
    c = fresh()
    k = server.khata
    d = k.prepare_entry("Ramesh Yadav", "credit_sale", [{"item": "atta", "quantity": 2}])
    assert d.get("requires_owner_approval"), d
    a = k.request_owner_approval(d["draft_id"])
    h = {"X-Access-Code": CODE}
    r1 = c.post(f"/api/approvals/{a['approval_id']}", json={"decision": "approve"}, headers=h)
    r2 = c.post(f"/api/approvals/{a['approval_id']}", json={"decision": "reject"}, headers=h)
    assert r1.status_code == 200 and r2.status_code < 500, (r1.status_code, r2.status_code)
    st = c.get("/api/state").json()
    assert [x["status"] for x in st["approvals"]] == ["approved"], st["approvals"]


def t_pages_and_state():
    c = fresh()
    for p in ("/", "/owner", "/api/state", "/static/app.js", "/static/owner.js"):
        assert c.get(p).status_code == 200, p


TESTS = [v for k, v in dict(globals()).items() if k.startswith("t_")]

if __name__ == "__main__":
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
            if not isinstance(exc, AssertionError):
                traceback.print_exc(limit=3)
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)
