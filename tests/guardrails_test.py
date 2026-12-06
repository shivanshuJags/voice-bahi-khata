"""Guardrail tests without Gemini: the abuse classifier and the bridge's counting / escalation.

Usage:  python -X utf8 tests/guardrails_test.py
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import guardrails  # noqa: E402
import server  # noqa: E402
from db import Khata  # noqa: E402

SEVERE = ["Chutiya hai kya tu", "chuuutiya", "तू चूतिया है", "bc jaldi kar", "BSDK", "behen chod nahi, behenchod",
          "teri maa ki", "Otha", "ஓத்தா", "fuck off", "Motherfucker", "madarchod!!", "भोसड़ीके", "you bitch"]
MILD = ["pagal ho kya", "bewakoof", "पागल है क्या", "idiot machine", "kamine", "ullu ke pattha", "loosu"]
CLEAN = ["Murugan ko 300 rupaye udhaar likho", "Abdul ko ek litre sarson tel", "maa ki dawai ke paise jama",
         "Gandhi nagar wale Ramesh", "class mein", "abc", "Sunita ne 200 diye", "बहन के लिए चीनी", "doodh wale",
         "Lakshmi Iyer", "Murugan-ku rendu kilo arisi", "ok", "haan likh do", "nahi rehne do", "Dhoti", "lundi road"]


def t_classifier():
    fails = []
    fails += [f"severe missed: {t!r} -> {guardrails.classify(t)}" for t in SEVERE if guardrails.classify(t) != "severe"]
    fails += [f"mild missed: {t!r} -> {guardrails.classify(t)}" for t in MILD if guardrails.classify(t) != "mild"]
    fails += [f"false positive: {t!r} -> {guardrails.classify(t)}" for t in CLEAN if guardrails.classify(t)]
    assert not fails, "\n    ".join(fails)


class FakeSession:
    def __init__(self):
        self.sent: list[str] = []

    async def send_realtime_input(self, text=None, audio=None):
        if text:
            self.sent.append(text)

    async def close(self):
        pass


class FakeConn:
    def __init__(self):
        self.events = []

    async def json(self, m):
        self.events.append(m)

    async def bytes(self, b):
        pass


def bridge():
    server.khata = Khata(Path(tempfile.mkdtemp()) / "g.db")
    b = server.LiveBridge(FakeConn())
    b.session = FakeSession()
    return b


def t_abuse_counted_once_per_utterance():
    async def go():
        b = bridge()
        b.abuse_flagged_utt = False
        for chunk in ("tu ", "tu chutiya ", "tu chutiya hai"):   # one utterance arriving in pieces
            await b.check_user(chunk)
        assert b.abuse_count == 1, b.abuse_count
        await b.send_user_text("ok Murugan ko 300 likho")       # a new clean utterance
        assert b.abuse_count == 1
    asyncio.run(go())


def t_repeated_abuse_escalates_and_closes():
    async def go():
        b = bridge()
        for t in ("chutiya", "bc", "madarchod"):
            await b.send_user_text(t)
        st = server.khata.state()
        assert b.abuse_count == 3 and b.abuse_escalated
        assert [x["reason"] for x in st["escalations"]] == ["abuse"], st["escalations"]
        assert b.end_after_turn, "session not set to close"
        assert any("informing the owner" in s for s in b.session.sent), b.session.sent
        await b.send_user_text("bhosdike")                        # no second escalation
        assert len(server.khata.state()["escalations"]) == 1
        names = [a["name"] for a in st["actions"]]
        assert names.count("abuse_detected") == 3, names
    asyncio.run(go())


def t_mild_is_logged_not_counted():
    async def go():
        b = bridge()
        await b.send_user_text("pagal ho kya")
        assert b.abuse_count == 0
        assert any(a["name"] == "rude_language" for a in server.khata.state()["actions"])
    asyncio.run(go())


def t_agent_abuse_is_muted():
    """Feed the bridge an output transcription containing abuse; its audio must be cut."""
    class SC:
        def __init__(self, text):
            self.interrupted = False
            self.input_transcription = None
            self.model_turn = None
            self.output_transcription = type("T", (), {"text": text})()
            self.turn_complete = False
            self.generation_complete = None

    class Msg:
        def __init__(self, text):
            self.server_content = SC(text)
            self.tool_call = None
            self.tool_call_cancellation = None
            self.usage_metadata = None
            self.go_away = None

    async def go():
        b = bridge()
        await b.handle(Msg("Theek hai, tum "))
        await b.handle(Msg("chutiya ho"))
        assert b.turn_mode == "mute", b.turn_mode
        assert {"type": "interrupted"} in b.conn.events
        sent = "".join(e.get("text", "") for e in b.conn.events if e.get("type") == "agent_text")
        assert "chutiya" not in sent, sent
        assert any(a["name"] == "unsafe_output_blocked" for a in server.khata.state()["actions"])
    asyncio.run(go())


def t_internal_leak():
    leak = ["The user confirmed creating a new account", "I need to call create_customer first",
            "Calling prepare_entry with draft_id D101", "As per the system instruction I should ask",
            "Tell them the owner will look into it, and nothing has been recorded."]
    ok = ["Murugan ke khate mein 300 rupaye, likh doon?", "Ankur ka khata khol diya", "Entry E1001 darj ho gayi",
          "Kaunsa tel, sarson ya refined?", "Owner ko bhej diya hai, intezaar kar raha hoon", "user"]
    bad = [t for t in leak if not guardrails.leaks_internal(t)] + [t for t in ok if guardrails.leaks_internal(t)]
    assert not bad, bad


def t_commit_needs_spoken_readback():
    """A draft whose amount was never spoken cannot be committed, even after the person said 'haan'."""
    import time as _t
    b = bridge()
    d = server.khata.prepare_entry("Sunita Devi", "credit_sale", [{"item": "cheeni", "quantity": 1}])
    b.readback[d["draft_id"]] = {"nums": [server._num(d["total"]), server._num(d["balance_after"])], "at": 0.0}
    b.last_user_wall = _t.time() + 1                                  # person said "haan"
    blocked = b.guard("commit_entry", {"draft_id": d["draft_id"]})
    assert blocked and blocked["error"] == "draft_not_read_back", blocked
    b._note_readback("Sunita Devi ka ek kilo cheeni, naya balance चार सौ पैंतालीस रुपये होगा, likh doon?")  # words
    b.last_user_wall = _t.time() + 2                                  # "haan" after the read-back
    assert b.guard("commit_entry", {"draft_id": d["draft_id"]}) is None


def t_deferred_request_resumed_after_commit():
    """'Murugan ko chawal, Sunita ko cheeni': Sunita is held back, then drafted when Murugan's entry is saved."""
    import time as _t
    b = bridge()
    d = server.khata.prepare_entry("Murugan", "credit_sale", [{"item": "chawal", "quantity": 1}])
    b.turn_draft_customer = "murugan"
    sunita = {"customer": "Sunita", "kind": "credit_sale", "items": [{"item": "cheeni", "quantity": 1}]}
    held = b.guard("prepare_entry", sunita)
    assert held and held["status"] == "one_at_a_time", held
    assert held is b.guard("prepare_entry", sunita) or len(b.deferred) == 1, b.deferred   # deduped
    b.last_user_wall = _t.time() + 1
    res, _ = server.run_tool("commit_entry", {"draft_id": d["draft_id"], "user_confirmed": True})
    res = b.resume_deferred(res)
    nxt = res.get("next_request") or {}
    assert nxt.get("status") == "draft_ready", res
    assert "Sunita" in res["next"] and not b.deferred and b.turn_draft_customer == "sunita"
    assert nxt["draft_id"] in b.readback                         # its read-back is still enforced
    assert b._pending_tool_events and b._pending_tool_events[0]["name"] == "prepare_entry"


def t_deferred_request_reminded_after_refusal():
    b = bridge()
    b.turn_draft_customer = "murugan"
    b.guard("prepare_entry", {"customer": "Sunita", "kind": "payment", "amount": 200})
    assert b.deferred_reminder("haan ek minute") is None         # not a refusal
    r = b.deferred_reminder("nahi rehne do")
    assert r and "Sunita" in r, r
    assert b.deferred_reminder("nahi") is None                    # only once
    b.guard("prepare_entry", {"customer": "Murugan", "kind": "payment", "amount": 1})  # same customer: no queue
    assert [d["customer"] for d in b.deferred] == ["sunita"]


def t_false_save_claim():
    """'300 rupaye darj ho gaye' with no successful commit is muted; after a real commit it is allowed."""
    b = bridge()
    assert not b.false_save_claim("entry ho gayi")                    # no draft at all: nothing to misreport
    b.last_draft_id = "D101"
    assert b.false_save_claim("Murugan ke khate mein 300 rupaye darj ho gaye hain")
    assert not b.false_save_claim("Murugan ke khate mein 300 rupaye, naya balance 1100 hoga, likh doon?")
    b.committed_since_user, b.committed_ids = True, {"D101"}
    assert not b.false_save_claim("Entry E1001 darj ho gayi")
    b.committed_since_user = False                                     # person spoke again ("ok")
    assert not b.false_save_claim("Ji, entry ho gayi hai")             # the latest draft really is saved
    for claim in ("लिख दिया है", "300 jud gaye", "save ho gaya", "300 rupaye Jama ho gaye", "likh diye", "do sau rupaye dard ho gaye hain"):
        assert guardrails.claims_saved(claim), claim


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
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)
