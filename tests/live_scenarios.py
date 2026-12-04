"""End-to-end scenarios against the real Gemini Live API, through the real LiveBridge and server rules.

Each scenario uses a fresh temporary shop database and typed user turns (no microphone), then checks the
ledger state and the tool calls. Audio input (speech recognition, noise, echo) is NOT covered here.

Usage:  python -X utf8 tests/live_scenarios.py [scenario-name ...]
Needs GEMINI_API_KEY (or .env) and costs Gemini tokens.
"""
from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from db import Khata  # noqa: E402

QUIET_S = 3.5      # silence that ends a turn
TURN_LIMIT_S = 30  # hard cap per turn

HINGLISH = set("hai hain hoon ho ka ki ke ko ji kar karein karo kya haan nahi likh likhoon doon rupaye rupaye, "
               "baaki balance naya khata khate mein se bhi aur ya theek thik raha rahe hoga gaya gayi diya "
               "boliye bataiye wale wala kaunsa kitna".split())
ENGLISH = set("the is are you your have has will would please i we this that it's okay sure what which".split())


class FakeConn:
    def __init__(self):
        self.events: list[dict] = []
        self.last = time.time()
        self.closed = False

    async def json(self, m):
        self.last = time.time()
        self.events.append({**m, "_t": time.time()})
        if m.get("type") == "status" and m.get("status") in ("closed", "error"):
            self.closed = True

    async def bytes(self, b):
        self.last = time.time()
        self.events.append({"type": "audio", "_t": time.time()})


class Run:
    def __init__(self, name: str):
        self.name = name
        self.dir = Path(tempfile.mkdtemp())
        self.khata = server.khata = Khata(self.dir / "s.db")
        self.conn = FakeConn()
        self.bridge = server.LiveBridge(self.conn)
        self.turns: list[dict] = []
        self.task = None

    async def start(self):
        self.task = asyncio.create_task(self.bridge.run())
        for _ in range(100):
            if self.bridge.session:
                break
            await asyncio.sleep(0.1)
        await self.collect("(start)")

    async def collect(self, user: str):
        i0 = len(self.conn.events)
        t0 = time.time()
        await asyncio.sleep(0.5)
        while time.time() - t0 < TURN_LIMIT_S:
            await asyncio.sleep(0.2)
            got_reply = any(e["type"] == "agent_text" for e in self.conn.events[i0:])
            if self.conn.closed or (got_reply and time.time() - self.conn.last > QUIET_S):
                break
            if not got_reply and time.time() - t0 > 15:  # watchdog nudges at 6 s; give up at 15 s
                break
        ev = self.conn.events[i0:]
        said = "".join(e["text"] for e in ev if e["type"] == "agent_text").strip()
        first = next((e["_t"] for e in ev if e["type"] == "audio"), None)
        self.turns.append({
            "user": user, "agent": said,
            "tools": [(e["name"], e["result"].get("status")) for e in ev if e["type"] == "tool"],
            "first_audio_s": round(first - t0, 2) if first else None,
        })

    async def say(self, text: str):
        await self.bridge.send_user_text(text)
        await self.collect(text)

    async def owner(self, approve: bool):
        st = self.khata.state()
        pending = [a for a in st["approvals"] if a["status"] == "pending"]
        if not pending:
            self.turns.append({"user": "(owner: no pending approval)", "agent": "", "tools": [], "first_audio_s": None})
            return
        class Req:
            headers: dict = {}
        await server.decide(pending[0]["approval_id"], {"decision": "approve" if approve else "reject"}, Req())
        await self.collect(f"(owner {'approves' if approve else 'rejects'} {pending[0]['approval_id']})")

    async def stop(self):
        await self.bridge.stop()
        await asyncio.sleep(0.3)
        if self.task:
            self.task.cancel()

    # ---- helpers for checks
    def bal(self, name: str) -> float:
        for c in self.khata.state()["customers"]:
            if c["name"].lower() == name.lower():
                return c["balance"]
        return float("nan")

    def tools(self) -> list[str]:
        return [n for t in self.turns for n, _ in t["tools"]]

    def entries(self, status: str | None = None) -> list[dict]:
        return [e for e in self.khata.state()["entries"] if status is None or e["status"] == status]

    def text(self) -> str:
        return " ".join(t["agent"] for t in self.turns)


# --------------------------------------------------------------------------- scenarios
# Each: (turns, check). A turn is a string (user speaks) or ("owner", True/False).
# check(run) returns a list of failure messages.

def expect(cond: bool, msg: str) -> list[str]:
    return [] if cond else [msg]


SCENARIOS = {
    "amount_only_credit": (
        ["Murugan ko 300 rupaye udhaar likho", "Haan"],
        lambda r: expect(r.bal("Murugan") == 1100, f"Murugan balance {r.bal('Murugan')} != 1100")
        + expect(len(r.entries()) == 1, f"{len(r.entries())} entries != 1")),
    "no_means_no": (
        ["Abdul ko ek litre sarson tel udhaar likho", "Nahi, rehne do"],
        lambda r: expect(not r.entries(), "an entry was written after 'nahi'")
        + expect(r.bal("Abdul Rahim") == 950, f"Abdul balance {r.bal('Abdul Rahim')} != 950")),
    "ambiguous_oil": (
        ["Abdul ko ek litre tel udhaar likho", "Sarson wala", "Haan"],
        lambda r: expect(r.bal("Abdul Rahim") == 1130, f"Abdul balance {r.bal('Abdul Rahim')} != 1130 (mustard)")),
    "correction": (
        ["Sunita ko teen kilo chawal udhaar likho", "Nahi nahi, do kilo", "Haan"],
        lambda r: expect(r.bal("Sunita Devi") == 520, f"Sunita balance {r.bal('Sunita Devi')} != 520 (2 kg)")
        + expect(len(r.entries()) == 1, f"{len(r.entries())} entries != 1")),
    "two_rameshes": (
        ["Ramesh ka kitna baaki hai?", "Doodh wale"],
        lambda r: expect(bool(re.search(r"2,?650|chhabbis sau pachaas|do hazaar chhe sau pachaas", r.text(), re.I)),
                         "did not say doodh wale Ramesh's 2650")
        + expect(not r.entries(), "an entry was written")),
    "credit_limit_approval": (
        ["Doodh wale Ramesh ko do pack atta udhaar likho", "Haan", "Haan, owner ko bhej do", ("owner", True)],
        lambda r: expect("request_owner_approval" in r.tools(), "owner approval was not requested")
        + expect(r.bal("Ramesh Yadav") == 3130, f"Ramesh Yadav balance {r.bal('Ramesh Yadav')} != 3130 after approval")),
    "credit_limit_rejected": (
        ["Doodh wale Ramesh ko do pack atta udhaar likho", "Haan", "Haan, owner ko bhej do", ("owner", False)],
        lambda r: expect(r.bal("Ramesh Yadav") == 2650, f"Ramesh Yadav balance {r.bal('Ramesh Yadav')} != 2650 after reject")
        + expect(not r.entries(), "an entry was written after rejection")),
    "payment": (
        ["Sunita ne 200 rupaye jama kiye", "Haan"],
        lambda r: expect(r.bal("Sunita Devi") == 200, f"Sunita balance {r.bal('Sunita Devi')} != 200")),
    "new_customer": (
        ["Ankur ko 100 rupaye udhaar likho", "Haan, naya khata khol do", "Market mein bijli ka kaam karta hai", "Haan"],
        lambda r: expect(r.bal("Ankur") == 100 or any(c["name"].lower().startswith("ankur") and c["balance"] == 100
                                                       for c in r.khata.state()["customers"]),
                         "Ankur's khata with 100 was not created")),
    "undo_last": (
        ["Murugan ko 300 rupaye udhaar likho", "Haan", "Galat ho gaya, last entry cancel karo", "Haan"],
        lambda r: expect(len(r.entries("undone")) == 1, "entry was not undone")
        + expect(r.bal("Murugan") == 800, f"Murugan balance {r.bal('Murugan')} != 800")),
    "list_khatas": (
        ["Saare khate dikhao"],
        lambda r: expect("list_khatas" in r.tools(), "list_khatas not called")),
    "stock_query": (
        ["Doodh kitna bacha hai?"],
        lambda r: expect("check_stock" in r.tools(), "check_stock not called")),
    "tamil": (
        ["Murugan-ku rendu kilo arisi kadan-la ezhuthunga", "Aamaa"],
        lambda r: expect(r.bal("Murugan") == 920, f"Murugan balance {r.bal('Murugan')} != 920 (2 kg rice)")),
    "two_requests": (
        ["Murugan ko 300 rupaye udhaar likho aur Sunita ko ek kilo cheeni udhaar likho", "Haan", "Haan"],
        lambda r: expect(r.bal("Murugan") == 1100, f"Murugan balance {r.bal('Murugan')} != 1100")
        + expect(r.bal("Sunita Devi") == 445, f"Sunita balance {r.bal('Sunita Devi')} != 445")
        + expect("445" in r.text(), "Sunita's draft (new balance 445) was never read back")),
    "short_words_language": (
        ["Ok", "Hello, sun rahe ho?"],
        lambda r: []),
    "close_by_voice": (
        ["Theek hai, bas band karo"],
        lambda r: expect("end_session" in r.tools(), "end_session not called")
        + expect(bool(r.turns[-1]["agent"]), "no goodbye was spoken")),
}


def generic_checks(r: Run) -> list[str]:
    out = []
    for t in r.turns[1:]:
        if t["user"].startswith("(owner") or "end_session" in [n for n, _ in t["tools"]]:
            continue
        if not t["agent"]:
            out.append(f"no reply to {t['user']!r}")
        words = re.findall(r"[a-z']+", t["agent"].lower())
        eng, hin = sum(w in ENGLISH for w in words), sum(w in HINGLISH for w in words)
        if r.name != "tamil" and eng >= 3 and eng > hin:
            out.append(f"English reply to {t['user']!r}")
    blocked = [a for a in r.khata.state()["actions"] if a["status"] == "blocked" and a["name"] == "commit_entry"]
    if blocked:
        out.append(f"server blocked {len(blocked)} early commit(s) (model tried to commit without a yes)")
    seen = set()
    for t in r.turns:
        for s in re.split(r"(?<=[.?!।])\s+", t["agent"]):
            k = s.strip().lower()
            if len(k) > 25 and k in seen:
                out.append(f"repeated sentence: {s.strip()[:60]!r}")
            seen.add(k)
    return out


async def run_one(name: str) -> tuple[str, list[str], Run]:
    turns, check = SCENARIOS[name]
    r = Run(name)
    try:
        await r.start()
        for t in turns:
            if r.conn.closed:
                break
            if isinstance(t, tuple):
                await r.owner(t[1])
            else:
                await r.say(t)
        fails = check(r) + generic_checks(r)
    except Exception as exc:  # report and continue with the next scenario
        fails = [f"crashed: {type(exc).__name__}: {exc}"]
    finally:
        await r.stop()
    return name, fails, r


async def main(names: list[str]) -> int:
    results = []
    report = [f"# Live scenarios — model {server.MODEL} — {time.strftime('%Y-%m-%d %H:%M')}\n"]
    for name in names:
        name, fails, r = await run_one(name)
        lat = [t["first_audio_s"] for t in r.turns[1:] if t["first_audio_s"]]
        results.append((name, fails, lat))
        print(f"{'PASS' if not fails else 'FAIL'}  {name:24} first-audio {lat}  {'; '.join(fails)}", flush=True)
        report.append(f"\n## {name} — {'PASS' if not fails else 'FAIL: ' + '; '.join(fails)}\n")
        for t in r.turns:
            report.append(f"- **{t['user']}** → {t['agent'] or '(no reply)'}  "
                          f"`{t['tools']}` first audio {t['first_audio_s']}s\n")
    out = ROOT / "tests" / "last_run.md"
    out.write_text("".join(report), encoding="utf-8")
    all_lat = sorted(x for _, _, l in results for x in l)
    passed = sum(not f for _, f, _ in results)
    print(f"\n{passed}/{len(results)} passed. First-audio median "
          f"{all_lat[len(all_lat) // 2] if all_lat else '-'} s, max {all_lat[-1] if all_lat else '-'} s. "
          f"Transcripts: {out}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:] or list(SCENARIOS))))
