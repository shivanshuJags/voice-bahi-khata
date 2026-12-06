"""Voice Bahi-Khata server: browser <-> FastAPI WebSocket <-> Gemini Live API relay.

Browser sends 16 kHz PCM16 mic audio (binary frames) and JSON control messages.
Server streams back 24 kHz PCM16 model audio (binary) and JSON events
(transcripts, interruptions, latency, usage, shop state).
"""

from __future__ import annotations

import asyncio
import difflib
import hmac
import json
import re
import os
import time
import traceback
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).parent


def _load_env() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

from google import genai  # noqa: E402
from google.genai import types  # noqa: E402

from agent import FUNCTION_DECLARATIONS, SYSTEM_PROMPT  # noqa: E402
from db import Khata  # noqa: E402
import guardrails  # noqa: E402

USE_VERTEX = os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in ("1", "true", "yes")
MODEL = os.environ.get("LIVE_MODEL") or (
    "gemini-live-2.5-flash-native-audio" if USE_VERTEX else "gemini-2.5-flash-native-audio-preview-12-2025")
VOICE = os.environ.get("LIVE_VOICE", "Kore")
# Public deployments: an access code protects the Gemini key; limits bound cost.
ACCESS_CODE = os.environ.get("ACCESS_CODE", "")
MAX_LIVE_SESSIONS = int(os.environ.get("MAX_LIVE_SESSIONS", "3"))
MAX_SESSION_S = int(os.environ.get("MAX_SESSION_SECONDS", "600"))
ABUSE_LIMIT = int(os.environ.get("ABUSE_LIMIT", "3"))  # severe abuse turns before handing to the owner


def code_ok(value: str | None) -> bool:
    return not ACCESS_CODE or hmac.compare_digest((value or "").encode(), ACCESS_CODE.encode())


def require_code(request: Request) -> None:
    if not code_ok(request.headers.get("x-access-code")):
        raise HTTPException(status_code=403, detail="access code required")

khata = Khata()
app = FastAPI(title="Voice Bahi-Khata")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


class Conn:
    """A browser socket with serialized sends (several tasks write to it)."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.lock = asyncio.Lock()
        self.open = True

    async def json(self, msg: dict) -> None:
        if not self.open:
            return
        try:
            async with self.lock:
                await self.ws.send_text(json.dumps(msg, ensure_ascii=False))
        except Exception:
            self.open = False

    async def bytes(self, data: bytes) -> None:
        if not self.open:
            return
        try:
            async with self.lock:
                await self.ws.send_bytes(data)
        except Exception:
            self.open = False


class Hub:
    def __init__(self):
        self.clients: set[Conn] = set()
        self.bridges: set["LiveBridge"] = set()

    async def push_state(self) -> None:
        state = khata.state()
        await asyncio.gather(*(c.json({"type": "state", "state": state}) for c in list(self.clients)))


hub = Hub()


def _summary(result: dict) -> str:
    s = result.get("status", "")
    for key in ("error", "draft_id", "entry_id", "approval_id", "escalation_id"):
        if result.get(key):
            s += f" {result[key]}"
    if result.get("total") is not None:
        s += f" total Rs {result['total']}"
    if result.get("new_balance") is not None:
        s += f" balance Rs {result['new_balance']}"
    if result.get("issues"):
        s += " " + ", ".join(i["type"] for i in result["issues"])
    if result.get("warnings"):
        s += " ! " + ", ".join(w["type"] for w in result["warnings"])
    if result.get("matches"):
        s += " " + " / ".join(m["name"] for m in result["matches"])
    return s.strip()


TOOLS = {
    "find_customer": lambda a: khata.find_customer(a.get("name", "")),
    "create_customer": lambda a: khata.create_customer(a.get("name", ""), a.get("note", ""),
                                                       bool(a.get("user_confirmed")), a.get("lang", "hi")),
    "list_khatas": lambda a: khata.list_khatas(a.get("only_due", True) is not False),
    "end_session": lambda a: {"status": "ending",
                               "hint": "Now say a one-line goodbye in the person's language; the session closes after it."},
    "get_customer_account": lambda a: khata.get_customer_account(a.get("customer") or a.get("customer_id", "")),
    "check_stock": lambda a: khata.check_stock(a.get("item", "")),
    "prepare_entry": lambda a: khata.prepare_entry(a.get("customer") or a.get("customer_id", ""), a.get("kind", ""),
                                                   a.get("items"), a.get("amount"), a.get("merge_with_pending")),
    "request_owner_approval": lambda a: khata.request_owner_approval(a.get("draft_id", ""), a.get("reason", "")),
    "commit_entry": lambda a: khata.commit_entry(a.get("draft_id", ""), bool(a.get("user_confirmed"))),
    "undo_entry": lambda a: khata.undo_entry(a.get("entry_id"), a.get("reason", "")),
    "escalate_to_owner": lambda a: khata.escalate_to_owner(a.get("reason", "other"), a.get("summary", "")),
}


def _plain(value):
    """Convert SDK/proto argument containers into plain JSON values."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _num(value) -> str:
    """A rupee amount as it is usually transcribed: 1100, 422.5 -> '1100', '422'."""
    try:
        return str(int(float(value)))
    except (TypeError, ValueError):
        return ""


# Spoken Hindi number words as transcribed (Roman or Devanagari): "do sau" -> 200, "ग्यारह सौ" -> 1100.
_NUM_WORDS = {
    **dict.fromkeys(["ek", "एक"], 1), **dict.fromkeys(["do", "दो"], 2), **dict.fromkeys(["teen", "tin", "तीन"], 3),
    **dict.fromkeys(["char", "chaar", "चार"], 4), **dict.fromkeys(["paanch", "panch", "पांच", "पाँच"], 5),
    **dict.fromkeys(["chhe", "chhah", "che", "छह", "छः", "छे"], 6), **dict.fromkeys(["saat", "सात"], 7),
    **dict.fromkeys(["aath", "आठ"], 8), **dict.fromkeys(["nau", "नौ"], 9), **dict.fromkeys(["das", "दस"], 10),
    **dict.fromkeys(["gyarah", "gyara", "ग्यारह"], 11), **dict.fromkeys(["barah", "bara", "बारह"], 12),
    **dict.fromkeys(["terah", "तेरह"], 13), **dict.fromkeys(["chaudah", "चौदह"], 14),
    **dict.fromkeys(["pandrah", "pandrah", "पंद्रह", "पन्द्रह"], 15), **dict.fromkeys(["solah", "सोलह"], 16),
    **dict.fromkeys(["satrah", "सत्रह"], 17), **dict.fromkeys(["atharah", "अठारह"], 18),
    **dict.fromkeys(["unnis", "उन्नीस"], 19), **dict.fromkeys(["bees", "bis", "बीस"], 20),
    **dict.fromkeys(["pachchis", "pachis", "पच्चीस"], 25), **dict.fromkeys(["tees", "तीस"], 30),
    **dict.fromkeys(["chalis", "chaalis", "चालीस"], 40), **dict.fromkeys(["paintalis", "पैंतालीस"], 45),
    **dict.fromkeys(["pachaas", "pachas", "पचास"], 50), **dict.fromkeys(["saath", "साठ"], 60),
    **dict.fromkeys(["sattar", "सत्तर"], 70), **dict.fromkeys(["assi", "अस्सी"], 80),
    **dict.fromkeys(["nabbe", "नब्बे"], 90),
}
_HUNDRED = {"sau", "सौ"}
_THOUSAND = {"hazaar", "hazar", "हज़ार", "हजार"}


def _spoken_numbers(text: str) -> set[str]:
    """Digits and Hindi number words in agent speech, as digit strings."""
    found = set(re.findall(r"\d+", text.translate(_DEVANAGARI_DIGITS).replace(",", "")))
    total = cur = 0
    for w in re.findall(r"[\wऀ-ॿ]+", text.lower()) + [""]:
        if w in _NUM_WORDS:
            cur += _NUM_WORDS[w]
        elif w in _HUNDRED:
            cur = (cur or 1) * 100
        elif w in _THOUSAND:
            total, cur = total + (cur or 1) * 1000, 0
        else:
            if total + cur:
                found.add(str(total + cur))
            total = cur = 0
    return found


def run_tool(name: str, args: dict) -> tuple[dict, float]:
    t0 = time.perf_counter()
    fn = TOOLS.get(name)
    try:
        result = fn(args) if fn else {"status": "error", "error": f"unknown_tool {name}"}
    except Exception as exc:  # report to the model instead of killing the session
        traceback.print_exc()
        result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    ms = (time.perf_counter() - t0) * 1000
    khata.log_action("agent", name, args, result.get("status", ""), _summary(result), round(ms, 1))
    return _with_next_step(name, result), ms


def _with_next_step(name: str, result: dict) -> dict:
    """Tell the model what a result means for what it may say next (it must never claim an unsaved entry)."""
    status = result.get("status")
    if name == "commit_entry" and status not in ("committed", "already_committed"):
        return {**result, "next": "NOT saved. Do not say it was written. Tell the person briefly why, "
                                  "and if there is no valid draft, call prepare_entry and read it back again."}
    if name == "create_customer" and status == "created":
        return {**result, "next": f"Khata opened, but there is NO draft yet. Now call prepare_entry with "
                                  f"customer='{result.get('customer_id')}' for the original request and read it back."}
    if name == "undo_entry" and status != "undone":
        return {**result, "next": "Nothing was undone. Tell the person briefly why."}
    return result


def live_config() -> types.LiveConnectConfig:
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        # Shop vocabulary is rebuilt per session so new customers are recognised next time.
        system_instruction=f"{SYSTEM_PROMPT}\n\n{khata.vocabulary()}",
        tools=[types.Tool(function_declarations=FUNCTION_DECLARATIONS)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                prefix_padding_ms=300, silence_duration_ms=700)),
        context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
    )


class LiveBridge:
    def __init__(self, conn: Conn):
        self.conn = conn
        self.session = None
        self.closed = False
        self.turn_audio_started = False
        self.last_input_ts = 0.0  # last user transcription chunk (server clock)
        self.vad_end_ts = 0.0  # server VAD end-of-speech, when the model reports it
        self.tool_ms_this_turn = 0.0
        self.tokens = 0
        self.user_buf = ""
        self.agent_buf = ""
        self.last_user_wall = 0.0  # wall clock of the person's latest speech or tap
        self.turn_draft_customer = ""  # customer of the draft prepared since the person last spoke
        self.end_requested_at = 0.0
        self.end_spoke = False
        self.end_after_turn = False
        # Read-back proof: draft_id -> numbers that must be spoken (total / new balance) and when they were spoken.
        self.readback: dict[str, dict] = {}
        # Requests for another customer held back by one_at_a_time, resumed when the current draft is settled.
        self.deferred: list[dict] = []
        self.deferred_nudged = False
        self._pending_tool_events: list[dict] = []
        self.tools_since_user = 0
        # False "saved" claims: the latest draft and whether a commit succeeded since the person last spoke.
        self.last_draft_id = ""
        self.committed_ids: set[str] = set()
        self.committed_since_user = False
        # Guardrails: severe abuse from the person is counted; the agent's own speech is screened too.
        self.abuse_count = 0
        self.abuse_flagged_utt = False
        self.abuse_escalated = False
        # Repeat filter: a model turn that starts without new user input is held briefly and muted if it
        # restates what was already said since the person last spoke (Live models can re-answer after each
        # tool result).
        self.said_since_user: list[str] = []
        self.turn_mode: str | None = None  # None (not started) | "live" | "hold" | "mute"
        self.turn_text = ""
        self.held_audio: list[bytes] = []
        self.held_text: list[str] = []
        self.hold_since = 0.0
        # Watchdog: Live models occasionally stay silent after the person's turn; nudge once.
        self.waiting_since = 0.0
        self.last_user_said = ""

    def flush_transcripts(self) -> None:
        if self.user_buf.strip():
            khata.log_transcript("user", self.user_buf.strip())
        if self.agent_buf.strip():
            khata.log_transcript("agent", self.agent_buf.strip())
        self.user_buf = self.agent_buf = ""

    async def send_audio(self, data: bytes) -> None:
        if self.session and not self.closed:
            await self.session.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))

    async def send_text(self, text: str) -> None:
        """Text from the shop software (system events); does not count as the person speaking."""
        if self.session and not self.closed:
            await self.session.send_realtime_input(text=text)

    async def watchdog(self) -> None:
        while not self.closed:
            await asyncio.sleep(1.0)
            if self.waiting_since and time.perf_counter() - self.waiting_since > 6.0:
                self.waiting_since = 0.0
                khata.log_action("system", "nudge_model", {"user_said": self.last_user_said[-120:]}, "nudged",
                                 "no reply 6 s after the person spoke; asked the model to answer", None)
                try:
                    await self.send_text(f"[SYSTEM EVENT] The person is waiting for your answer to: "
                                         f"\"{self.last_user_said[-200:]}\". Answer now in one short reply.")
                except Exception:
                    pass

    async def send_user_text(self, text: str) -> None:
        """Text the person typed or tapped on the phone; counts as their reply."""
        self.last_user_wall = time.time()
        self.turn_draft_customer = ""
        self.tools_since_user = 0
        self.committed_since_user = False
        self.waiting_since = time.perf_counter()
        self.last_user_said = text
        self.said_since_user = []
        self.abuse_flagged_utt = False
        await self.check_user(text)
        await self.send_text(text)

    async def check_user(self, text: str) -> None:
        """Count severe abuse once per utterance; after ABUSE_LIMIT, hand to the owner and close politely."""
        level = guardrails.classify(text)
        if not level or self.abuse_flagged_utt:
            return
        self.abuse_flagged_utt = True
        if level == "mild":
            khata.log_action("guardrail", "rude_language", {}, "noted", "mild insult from the speaker", None)
            return
        self.abuse_count += 1
        khata.log_action("guardrail", "abuse_detected", {"count": self.abuse_count}, "flagged",
                         f"severe abuse from the speaker ({self.abuse_count}/{ABUSE_LIMIT})", None)
        if self.abuse_count >= ABUSE_LIMIT and not self.abuse_escalated:
            self.abuse_escalated = True
            res = khata.escalate_to_owner("abuse", f"Speaker used severe abusive language {self.abuse_count} times; "
                                                   "voice session closed.")
            khata.log_action("guardrail", "escalate_to_owner", {"reason": "abuse"}, res["status"],
                             f"session closed after repeated abuse ({res.get('escalation_id')})", None)
            self.end_after_turn, self.end_requested_at, self.end_spoke = True, time.time(), False
            asyncio.create_task(self._end_fallback())
            await self.send_text("[SYSTEM EVENT] The person keeps using abusive language. Calmly say in one short "
                                 "sentence that you are informing the owner and closing this session. Do not "
                                 "repeat their words and do not call any tool.")
        await hub.push_state()

    def _start_turn(self) -> None:
        self.waiting_since = 0.0
        if self.user_buf.strip():  # log what the person said as soon as the model starts answering
            khata.log_transcript("user", self.user_buf.strip())
            self.user_buf = ""
            self.abuse_flagged_utt = False
        if self.turn_mode is None:
            self.turn_mode = "hold" if self.said_since_user else "live"
            self.hold_since = time.perf_counter()

    @staticmethod
    def _norm(text: str) -> str:
        return " ".join("".join(ch for ch in text.lower() if ch.isalnum() or ch.isspace()).split())

    async def _decide_hold(self, force: bool = False) -> None:
        if self.turn_mode != "hold":
            return
        cur = self._norm(self.turn_text)
        if not force and len(cur.split()) < 6 and time.perf_counter() - self.hold_since < 1.5:
            return
        sim = max((difflib.SequenceMatcher(None, cur, self._norm(prev)[: len(cur) + 15]).ratio()
                   for prev in self.said_since_user), default=0.0) if cur else 0.0
        # Also a repeat when most of its words were already said since the person last spoke.
        words = cur.split()[:14]
        said = set(" ".join(self._norm(t) for t in self.said_since_user).split())
        if len(words) >= 5:
            sim = max(sim, sum(w in said for w in words) / len(words))
        # Never mute a reply that carries a number not yet said (a total, balance or entry number): that is
        # new information such as a draft read-back, not a repeat.
        nums = set(re.findall(r"\d+", self.turn_text))
        said_nums = set(re.findall(r"\d+", " ".join(self.said_since_user)))
        new_numbers = bool(nums - said_nums)
        looks_repeated = bool(cur) and sim >= 0.62 and not new_numbers
        if looks_repeated and not force and len(cur.split()) < 12 and time.perf_counter() - self.hold_since < 3.0:
            return  # keep holding: a new number may still come later in the sentence
        if looks_repeated:
            self.turn_mode = "mute"
            khata.log_action("agent", "repeat_suppressed", {"text": self.turn_text[:200]}, "muted",
                             f"muted a repeated reply (similarity {sim:.2f})", None)
        else:
            self.turn_mode = "live"
            for chunk in self.held_audio:
                await self.conn.bytes(chunk)
            for t in self.held_text:
                self.agent_buf += t
                await self.conn.json({"type": "agent_text", "text": t})
        self.held_audio, self.held_text = [], []

    def guard(self, name: str, args: dict) -> dict | None:
        """Server-side transaction safety the model cannot skip: a commit needs a reply after the draft."""
        if name == "commit_entry":
            rb = self.readback.get(args.get("draft_id", ""))
            if rb and not (rb["at"] and rb["at"] < self.last_user_wall):
                return {"status": "blocked", "error": "draft_not_read_back",
                        "hint": f"You have not read this draft back yet. Say the total ({rb['nums'][0]} rupaye) and "
                                f"the new balance, ask 'likh doon?', and wait for the person's yes."}
            created = khata.draft_created_at(args.get("draft_id", ""))
            if created is not None and self.last_user_wall <= created:
                return {"status": "blocked", "error": "no_user_reply_since_draft",
                        "hint": "The person has not answered your read-back yet. Stop talking and wait for their yes."}
        if name == "prepare_entry":
            # One customer per read-back: a second customer's draft in the same answer would be confirmed by a
            # single "haan" without being read back properly.
            cust = str(args.get("customer") or args.get("customer_id") or "").strip().lower()
            if self.turn_draft_customer and cust and cust != self.turn_draft_customer:
                self.deferred = [d for d in self.deferred if d["customer"] != cust] + [
                    {"customer": cust, "args": dict(args)}]
                self.deferred_nudged = False
                return {"status": "one_at_a_time", "error": "finish_current_draft_first",
                        "hint": f"No draft exists for {args.get('customer') or args.get('customer_id')} yet: do not "
                                f"mention them or any amount for them now. Read back only the draft for "
                                f"{self.turn_draft_customer} and wait for the person's answer. The shop software has "
                                f"queued this request and will give it back to you after that draft is settled."}
        return None

    def false_save_claim(self, spoken: str) -> bool:
        """The agent says 'written' while the latest draft is unsaved and nothing was committed since the person spoke."""
        return bool(self.last_draft_id) and self.last_draft_id not in self.committed_ids             and not self.committed_since_user and guardrails.claims_saved(spoken)

    def resume_deferred(self, result: dict) -> dict:
        """After a commit, draft the next queued request so it is read back instead of forgotten."""
        if not self.deferred:
            return result
        d = self.deferred.pop(0)
        nxt, ms = run_tool("prepare_entry", d["args"])
        self.tool_ms_this_turn += ms
        self.deferred_nudged = False
        self._pending_tool_events.append({"type": "tool", "name": "prepare_entry", "args": d["args"],
                                          "result": nxt, "ms": round(ms, 1)})
        if nxt.get("status") in ("draft_ready", "needs_clarification"):
            self.turn_draft_customer = d["customer"]
        if nxt.get("status") == "draft_ready" and nxt.get("draft_id"):
            self.last_draft_id = nxt["draft_id"]
            self.readback[nxt["draft_id"]] = {"nums": [_num(nxt.get("total")), _num(nxt.get("balance_after"))],
                                              "at": 0.0}
            say = ("say the saved entry in a few words, then read back this next draft (customer, total, "
                   "new balance) and ask 'likh doon?'.")
        else:
            say = "say the saved entry in a few words, then handle this next request (ask its question)."
        return {**result, "next_request": nxt,
                "next": f"Saved. The person also asked for {d['args'].get('customer') or d['customer']}: {say}"}

    def deferred_reminder(self, user_text: str) -> str | None:
        """The current draft was refused: the queued request must not be lost with it."""
        if not self.deferred or self.deferred_nudged:
            return None
        if not re.search(r"\b(nahi|nahin|mat|rehne do|rahne do|chhodo|chodo|cancel|vendam|venda|no)\b|नहीं|मत|रहने दो",
                         user_text or "", re.IGNORECASE):
            return None
        self.deferred_nudged = True
        names = ", ".join(str(d["args"].get("customer") or d["customer"]) for d in self.deferred)
        return (f"[SYSTEM EVENT] Pending request still waiting: {names}. If the current draft was dropped, call "
                f"prepare_entry for it now and read it back; if the person is still deciding on the current draft, "
                f"ignore this and say nothing extra.")

    async def run(self) -> None:
        await self.conn.json({"type": "status", "status": "connecting", "model": MODEL})
        try:
            client = genai.Client()  # GEMINI_API_KEY, or Vertex via GOOGLE_GENAI_USE_VERTEXAI + project/location
            async with client.aio.live.connect(model=MODEL, config=live_config()) as session:
                self.session = session
                hub.bridges.add(self)
                dog = asyncio.create_task(self.watchdog())
                await self.conn.json({"type": "status", "status": "live", "model": MODEL})
                await session.send_realtime_input(
                    text="[SYSTEM EVENT] Session started. Greet the shopkeeper in one short Hinglish sentence "
                         "and say you are ready to write the khata.")
                empty_rounds = 0
                while not self.closed:
                    got = 0
                    async for msg in session.receive():
                        got += 1
                        await self.handle(msg)
                    empty_rounds = 0 if got else empty_rounds + 1
                    if empty_rounds > 3:
                        break
                dog.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Code 1000 is a normal WebSocket close: the user tapped stop, or Gemini ended the session.
            normal = self.closed or getattr(exc, "code", None) == 1000
            if not normal:
                traceback.print_exc()
                await self.conn.json({"type": "status", "status": "error", "error": f"{type(exc).__name__}: {exc}"})
        finally:
            self.closed = True
            self.flush_transcripts()
            hub.bridges.discard(self)
            await self.conn.json({"type": "status", "status": "closed"})

    async def handle(self, msg) -> None:
        now = time.perf_counter()
        va = getattr(msg, "voice_activity", None)
        if va is not None and str(getattr(va, "voice_activity_type", "")).endswith("ACTIVITY_END"):
            self.vad_end_ts = now
        sc = msg.server_content
        if sc:
            if sc.interrupted:
                self.turn_audio_started = False
                self.turn_mode, self.turn_text, self.held_audio, self.held_text = None, "", [], []
                if self.agent_buf.strip():
                    khata.log_transcript("agent", self.agent_buf.strip() + " [interrupted]")
                    self.agent_buf = ""
                await self.conn.json({"type": "interrupted"})
            if sc.input_transcription and sc.input_transcription.text:
                self.last_input_ts = now
                self.tool_ms_this_turn = 0.0
                if self.agent_buf:
                    self.flush_transcripts()
                self.user_buf += sc.input_transcription.text
                await self.check_user(self.user_buf)
                self.last_user_wall = time.time()
                self.turn_draft_customer = ""
                self.tools_since_user = 0
                self.committed_since_user = False
                self.said_since_user = []
                self.waiting_since = now
                self.last_user_said = self.user_buf
                await self.conn.json({"type": "user_text", "text": sc.input_transcription.text})
            if sc.model_turn and sc.model_turn.parts:
                for part in sc.model_turn.parts:
                    data = part.inline_data.data if part.inline_data else None
                    if not data:
                        continue
                    self._start_turn()
                    if self.turn_mode == "hold":
                        self.held_audio.append(data)
                        await self._decide_hold()
                        continue
                    if self.turn_mode == "mute":
                        continue
                    if not self.turn_audio_started:
                        self.turn_audio_started = True
                        ref, label = (self.vad_end_ts, "server VAD end") if self.vad_end_ts > self.last_input_ts \
                            else (self.last_input_ts, "last user transcript")
                        await self.conn.json({
                            "type": "first_audio",
                            "server_ms": round((now - ref) * 1000) if ref else None,
                            "server_ref": label, "tool_ms": round(self.tool_ms_this_turn)})
                    await self.conn.bytes(data)
                    if self.end_after_turn:
                        self.end_spoke = True
            if sc.output_transcription and sc.output_transcription.text:
                text = sc.output_transcription.text
                self._start_turn()
                self.turn_text += text
                if self.turn_mode != "mute":
                    self._note_readback(self.turn_text)
                unsafe = guardrails.classify(self.turn_text) == "severe"
                if self.turn_mode in ("live", "hold") and not unsafe and self.false_save_claim(self.turn_text):
                    # "darj ho gaya" while the latest draft is unsaved: the shopkeeper would believe a missing entry.
                    self.turn_mode, self.held_audio, self.held_text = "mute", [], []
                    self.agent_buf = ""
                    await self.conn.json({"type": "interrupted"})
                    khata.log_action("guardrail", "false_save_claim_blocked", {"draft_id": self.last_draft_id},
                                     "muted", "agent said the entry was saved before commit_entry succeeded; audio cut",
                                     None)
                    await self.send_text(f"[SYSTEM EVENT] Your last reply was cut: draft {self.last_draft_id} is NOT "
                                         f"saved, commit_entry has not succeeded. If the person clearly said yes after "
                                         f"you read this draft back, call commit_entry now; otherwise read the draft "
                                         f"back (total, naya balance hoga) and ask 'likh doon?'. Do not say it is written.")
                if self.turn_mode in ("live", "hold") and (unsafe or guardrails.leaks_internal(self.turn_text)):
                    # Abuse (e.g. echoing the person) or the model's reasoning read aloud: cut audio, drop the turn.
                    self.turn_mode, self.held_audio, self.held_text = "mute", [], []
                    self.agent_buf = ""
                    await self.conn.json({"type": "interrupted"})
                    khata.log_action("guardrail", "unsafe_output_blocked" if unsafe else "internal_text_blocked", {},
                                     "muted", "agent reply contained abusive words; audio cut" if unsafe else
                                     "agent read out its reasoning/tool names; audio cut", None)
                    if not unsafe:
                        await self.send_text("[SYSTEM EVENT] Your last reply was cut because it described your "
                                             "reasoning or tools. Reply to the person again in one short Hinglish "
                                             "sentence, without mentioning tools or 'the user'.")
                if self.turn_mode == "hold":
                    self.held_text.append(text)
                    await self._decide_hold()
                elif self.turn_mode == "live":
                    self.agent_buf += text
                    await self.conn.json({"type": "agent_text", "text": text})
            if sc.turn_complete:
                await self._decide_hold(force=True)
                if self.turn_mode != "mute" and self.turn_text.strip():
                    self.said_since_user.append(self.turn_text)
                self.turn_mode, self.turn_text = None, ""
                self.flush_transcripts()
                self.turn_audio_started = False
                # Close after the goodbye has been spoken (or if the model stays silent for a few seconds).
                if self.end_after_turn and (self.end_spoke or time.time() - self.end_requested_at > 6):
                    await self.conn.json({"type": "ended_by_voice"})
                    await self.stop()
                await self.conn.json({"type": "turn_complete"})
                reminder = None if self.tools_since_user or self.end_after_turn else                     self.deferred_reminder(self.last_user_said)
                if reminder:
                    khata.log_action("system", "deferred_reminder", {"pending": [d["customer"] for d in self.deferred]},
                                     "nudged", "current draft refused; queued request handed back", None)
                    await self.send_text(reminder)
        if msg.tool_call and msg.tool_call.function_calls:
            self.waiting_since = 0.0
            responses = []
            for fc in msg.tool_call.function_calls:
                self.tools_since_user += 1
                args = _plain(dict(fc.args or {}))
                blocked = self.guard(fc.name, args)
                if blocked:
                    result, ms = blocked, 0.0
                    khata.log_action("agent", fc.name, args, "blocked", _summary(blocked), 0.0)
                else:
                    result, ms = run_tool(fc.name, args)
                    if fc.name == "commit_entry" and result.get("status") in ("committed", "already_committed"):
                        self.committed_since_user = True
                        self.committed_ids.add(str(args.get("draft_id", "")))
                    if fc.name == "commit_entry" and result.get("status") == "committed":
                        result = self.resume_deferred(result)
                if fc.name == "prepare_entry" and result.get("status") in ("draft_ready", "needs_clarification"):
                    cust = str(args.get("customer") or args.get("customer_id") or "").strip().lower()
                    self.deferred = [d for d in self.deferred if d["customer"] != cust]
                if fc.name == "prepare_entry" and result.get("status") == "draft_ready" and result.get("draft_id"):
                    self.last_draft_id = result["draft_id"]
                    self.readback[result["draft_id"]] = {
                        "nums": [_num(result.get("total")), _num(result.get("balance_after"))], "at": 0.0}
                if fc.name == "prepare_entry" and result.get("status") in ("draft_ready", "needs_clarification"):
                    self.turn_draft_customer = str(args.get("customer") or args.get("customer_id") or "").strip().lower()
                if fc.name == "end_session":
                    self.end_after_turn = True
                    self.end_requested_at = time.time()
                    self.end_spoke = False
                    asyncio.create_task(self._end_fallback())
                self.tool_ms_this_turn += ms
                await self.conn.json({"type": "tool", "name": fc.name, "args": args, "result": result, "ms": round(ms, 1)})
                for ev in self._pending_tool_events:
                    await self.conn.json(ev)
                self._pending_tool_events = []
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
            await self.session.send_tool_response(function_responses=responses)
            await hub.push_state()
        if msg.tool_call_cancellation:
            khata.log_action("agent", "tool_call_cancelled", {"ids": list(msg.tool_call_cancellation.ids or [])},
                             "cancelled", "model cancelled pending tool call (user interrupted)", None)
            await hub.push_state()
        if msg.usage_metadata and msg.usage_metadata.total_token_count:
            self.tokens += msg.usage_metadata.total_token_count
            await self.conn.json({"type": "usage", "tokens_sum": self.tokens,
                                  "last": msg.usage_metadata.total_token_count})
        if msg.go_away:
            await self.conn.json({"type": "status", "status": "go_away", "error": "Server will close the session soon"})

    def _note_readback(self, spoken: str) -> None:
        """Mark drafts whose total or new balance has been spoken aloud."""
        said = _spoken_numbers(spoken)
        for rb in self.readback.values():
            if not rb["at"] and said & set(rb["nums"]):
                rb["at"] = time.time()

    async def _end_fallback(self) -> None:
        """Close even if the model never finishes its goodbye turn."""
        await asyncio.sleep(10)
        if not self.closed:
            await self.conn.json({"type": "ended_by_voice"})
            await self.stop()

    async def stop(self) -> None:
        self.closed = True
        if self.session:
            try:
                await self.session.close()
            except Exception:
                pass


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/owner")
async def owner():
    return FileResponse(ROOT / "static" / "owner.html")


@app.get("/api/state")
async def get_state():
    return khata.state()


@app.post("/api/reset")
async def reset(request: Request):
    require_code(request)
    khata.reset()
    await hub.push_state()
    return {"ok": True}


@app.post("/api/approvals/{approval_id}")
async def decide(approval_id: str, body: dict, request: Request):
    require_code(request)
    approve = body.get("decision") == "approve"
    res = khata.decide_approval(approval_id, approve)
    khata.log_action("owner", "approve" if approve else "reject", {"approval_id": approval_id},
                     res.get("status", ""), _summary(res), None)
    if res.get("status") in ("approved", "rejected"):
        if approve:
            note = (f"[SYSTEM EVENT] Owner APPROVED {approval_id} for draft {res['draft_id']} "
                    f"({res['customer']}, Rs {res['amount']}). The person already confirmed the read-back: "
                    f"call commit_entry(draft_id='{res['draft_id']}', user_confirmed=true) and announce it.")
        else:
            note = (f"[SYSTEM EVENT] Owner REJECTED {approval_id} for draft {res['draft_id']} "
                    f"({res['customer']}, Rs {res['amount']}). Do not commit. Tell the person politely; "
                    f"suggest taking cash or a smaller amount.")
        for bridge in list(hub.bridges):
            try:
                await bridge.send_text(note)
            except Exception:
                traceback.print_exc()
    await hub.push_state()
    return res


@app.post("/api/escalations/{xid}/resolve")
async def resolve(xid: str, request: Request):
    require_code(request)
    res = khata.resolve_escalation(xid)
    khata.log_action("owner", "resolve_escalation", {"escalation_id": xid}, res["status"], xid, None)
    await hub.push_state()
    return res


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    conn = Conn(ws)
    hub.clients.add(conn)
    bridge: LiveBridge | None = None
    task: asyncio.Task | None = None
    limit: asyncio.Task | None = None
    await conn.json({"type": "config", "model": MODEL, "backend": "vertex" if USE_VERTEX else "gemini-api",
                     "auth": bool(ACCESS_CODE)})
    await conn.json({"type": "state", "state": khata.state()})
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                if bridge and not bridge.closed:
                    try:
                        await bridge.send_audio(msg["bytes"])
                    except Exception:
                        pass
                continue
            try:
                data = json.loads(msg.get("text") or "{}")
            except ValueError:
                continue  # malformed client message: ignore it, keep the connection
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            if kind == "start" and (bridge is None or bridge.closed):
                if not code_ok(data.get("code")):
                    await conn.json({"type": "status", "status": "error", "auth": True,
                                     "error": "Access code chahiye (demo link mein diya hai)"})
                    await conn.json({"type": "status", "status": "closed"})
                    continue
                if len(hub.bridges) >= MAX_LIVE_SESSIONS:
                    await conn.json({"type": "status", "status": "error",
                                     "error": "Abhi bahut log demo use kar rahe hain — thodi der baad try karein"})
                    await conn.json({"type": "status", "status": "closed"})
                    continue
                bridge = LiveBridge(conn)
                task = asyncio.create_task(bridge.run())
                if limit:
                    limit.cancel()
                limit = asyncio.create_task(_session_limit(bridge, conn))
            elif kind == "stop" and bridge:
                await bridge.stop()
            elif kind == "text" and bridge and data.get("text"):
                await bridge.send_user_text(data["text"])
    finally:
        conn.open = False
        hub.clients.discard(conn)
        if bridge:
            await bridge.stop()
        if task:
            task.cancel()
        if limit:
            limit.cancel()


async def _session_limit(bridge: "LiveBridge", conn: Conn) -> None:
    """Cap each live session's length so an abandoned phone does not keep streaming."""
    await asyncio.sleep(MAX_SESSION_S)
    if not bridge.closed:
        await conn.json({"type": "status", "status": "error",
                         "error": f"Demo session {MAX_SESSION_S // 60} minute ke baad band hota hai — dobara mic dabaiye"})
        await bridge.stop()


def _lan_ips() -> list[str]:
    import socket

    ips = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the LAN interface
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        ips.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _self_signed_cert(ips: list[str]) -> tuple[Path, Path]:
    """Self-signed cert so phones on the same Wi-Fi get a secure context (needed for the mic)."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert_p, key_p = ROOT / "cert.pem", ROOT / "key.pem"
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "voice-bahi-khata.local")])
    san = [x509.DNSName("localhost")] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ["127.0.0.1", *ips]]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName(san), critical=False).sign(key, hashes.SHA256()))
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    return cert_p, key_p


if __name__ == "__main__":
    import sys

    import uvicorn

    if "--lan" in sys.argv:
        # Phone on the same Wi-Fi: HTTPS on all interfaces (browsers allow the mic only on HTTPS or localhost).
        port = int(os.environ.get("PORT", "8443"))
        ips = _lan_ips()
        cert, key = _self_signed_cert(ips)
        print("\n  Open on your phone (same Wi-Fi), accept the certificate warning once:")
        for ip in ips:
            print(f"    Shopkeeper app : https://{ip}:{port}")
            print(f"    Owner dashboard: https://{ip}:{port}/owner", flush=True)
        print()
        uvicorn.run(app, host="0.0.0.0", port=port, ssl_certfile=str(cert), ssl_keyfile=str(key))
    else:
        uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
