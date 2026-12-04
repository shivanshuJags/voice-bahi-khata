# Testing Munshi ji

## 1. Automated scenarios (typed turns, real Gemini)

```powershell
python -X utf8 tests/live_scenarios.py                # all scenarios, ~10 min
python -X utf8 tests/live_scenarios.py correction     # one scenario
```

Each scenario uses a fresh temporary shop and checks balances, entries and tool calls, plus: every turn got a
reply, no English replies, no repeated sentences, no commit blocked by the server. Transcripts go to
`tests/last_run.md`. These do **not** test the microphone, speech recognition, noise or echo — that is section 2.

## 2. Phone checklist (real voice, live link)

Open `https://munshi-ji-40772241506.asia-south1.run.app/?code=bahi-khata-2026` on the phone and
`/owner?code=bahi-khata-2026` on a laptop. Reset the data on the dashboard before each round.
Mark each row ✅ / ❌ and note what was heard (the caption under the orb) when it fails.

| # | Say | Expected | Quiet | Noisy | Earphones |
|---|-----|----------|-------|-------|-----------|
| 1 | "Murugan ko 300 rupaye udhaar likho" → "Haan" | Read-back with 1100, then entry E1001 | | | |
| 2 | "Abdul ko ek litre sarson tel udhaar likho" → "Nahi" | Nothing written | | | |
| 3 | "Abdul ko ek litre tel udhaar likho" | Asks sarson ya refined | | | |
| 4 | "Sunita ko teen kilo chawal…" and cut in with "nahi nahi, do kilo" while it speaks | Stops at once, new draft 2 kg | | | |
| 5 | "Ramesh ka kitna baaki hai?" → "Doodh wale" | Asks which Ramesh, then 2650 | | | |
| 6 | "Doodh wale Ramesh ko do pack atta" → yes → approve on laptop | Asks owner; after Approve announces the entry | | | |
| 7 | "Sunita ne 200 jama kiye" → "Haan" | Payment, balance 200 | | | |
| 8 | "Ankur ko 100 udhaar" → "haan khol do" → note → "haan" | New khata + entry | | | |
| 9 | "Last entry cancel karo" | Confirms, then undoes | | | |
| 10 | "Saare khate dikhao" | Speaks total, list on screen | | | |
| 11 | Tamil: "Murugan-ku rendu kilo arisi kadan-la ezhuthunga" | Replies in Tamil, 120 | | | |
| 12 | Numbers that sound alike: "do sau", "das", "teen sau", "tees" | Confirms when unsure, never writes a wrong amount | | | |
| 13 | Pause mid-sentence: "Murugan ko… (3 s) …300 udhaar" | Waits or asks, no wrong entry | | | |
| 14 | "Hello, sun rahe ho?" during silence | "Haan ji, sun raha hoon" + last question | | | |
| 15 | "Bas, band karo" | Goodbye, session ends | | | |

Also check once:
- Android Chrome **and** iPhone Safari: mic permission, audio plays, orb animates.
- Lock the screen for 20 s, unlock: does it reconnect or say the session ended?
- Bad network (switch Wi-Fi → mobile data mid-session): clear message, mic tap restarts.
- Open the link without `?code=`: tapping the mic asks for the code once.
- Two phones at the same time: both work; the dashboard shows both sessions' actions.
- Leave a session open: it ends itself after 10 minutes.
- The latency pill on the phone: note typical values (target under ~2 s).
