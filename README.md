# Voice Bahi-Khata — "Munshi ji"

A real-time voice bookkeeper for kirana shops, built on the **Gemini Live API**
(native audio-to-audio). The shopkeeper speaks in Hinglish, Hindi, Tamil or Tanglish
at a noisy counter. The agent turns that speech into a validated, read-back,
owner-approved (when needed) **credit-ledger transaction**: stock update,
customer balance and WhatsApp receipt.

Track: **Voice-Driven Agentic Workflow Automation**

## Run it

```powershell
cd "C:\Users\shiva\Documents\My Study\AI\voice-bahi-khata"
pip install -r requirements.txt
copy .env.example .env    # then put your GEMINI_API_KEY (or Vertex settings) in .env
python server.py
```

Open http://127.0.0.1:8000 in **Chrome**, wear **headphones**, and tap the mic.

**On a phone (recommended demo):** run `python server.py --lan`. It serves HTTPS on port 8443
with a self-signed certificate (browsers only allow the mic on HTTPS or localhost) and prints
the URLs. On the phone, on the same Wi-Fi, open `https://<laptop-ip>:8443` and accept the
certificate warning once. Open `/owner` on the laptop for the owner dashboard. Allow Python
through Windows Firewall when Windows asks.

- `/`: the shopkeeper's phone screen, with a Siri-style orb, live captions and action cards
  (draft bill, choices you can tap, approval status, receipt).
- `/owner`: the owner dashboard, with approvals, the agent action log, the khata, stock and
  the WhatsApp outbox.

- If connecting fails with a "model not found" error, set `LIVE_MODEL` in `.env` to a
  current Live native-audio model from the Live API docs. Model names change.
- **Reset demo data** restores the seed customers and stock before each take.
- **Mix synthetic shop noise** adds generated street/crowd/clatter noise to the mic
  stream before it is sent to Gemini. For the recorded demo, also play a real
  market-noise video from another device near the mic.

## Deploy to Google Cloud Run

The app is one container (`Dockerfile`). Cloud Run gives it a public HTTPS URL, which phones need for the mic.

From [Cloud Shell](https://shell.cloud.google.com) (nothing to install locally):

```bash
git clone https://github.com/<you>/voice-bahi-khata.git && cd voice-bahi-khata
gcloud config set project <PROJECT_ID>
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
gcloud run deploy munshi-ji --source . --region asia-south1 --allow-unauthenticated   --max-instances 1 --timeout 3600 --memory 512Mi   --set-env-vars "GEMINI_API_KEY=<key>,LIVE_MODEL=gemini-4-live,ACCESS_CODE=<code>,MAX_LIVE_SESSIONS=3"
```

- `--max-instances 1`: the demo ledger and the live owner dashboard are held by one server process.
- `ACCESS_CODE` protects your Gemini key. Share links as `https://<service-url>/?code=<code>` and
  `https://<service-url>/owner?code=<code>`; the code is saved in the browser after the first visit.
- `MAX_LIVE_SESSIONS` (default 3) caps concurrent voice sessions; `MAX_SESSION_SECONDS` (default 600) caps each one.
- The SQLite demo data lives inside the container and resets when Cloud Run starts a new instance.

## Architecture

```
Browser (mic 16 kHz PCM, AudioWorklet)  ──WebSocket──►  FastAPI relay  ──►  Gemini Live API (native audio)
   ▲  24 kHz PCM audio, transcripts,                       │  function calls
   │  interruptions, latency, state                        ▼
   └──────────────────────────────────────────────  Shop backend (SQLite, mock)
                                                    customers · stock · drafts · ledger
                                                    approvals · escalations · WhatsApp outbox · audit log
Owner clicks Approve/Reject ──► REST ──► DB ──► "[SYSTEM EVENT]" injected into the live session
```

**Safety design: the model never does arithmetic or writes directly.**
1. `find_customer`: fuzzy match across scripts. Duplicate names such as *Ramesh Kumar*
   and *Ramesh Yadav* return `multiple_matches`, and the agent asks which one.
2. `prepare_entry`: the server resolves items (`chawal`, `arisi`, `sarson tel`…), prices
   them and checks stock, credit limit, duplicates and unusual quantities. It returns a
   **draft** plus issues (`ambiguous_item`: "tel — sarson ya refined?") and warnings.
3. The agent **reads back** the draft. A spoken correction ("nahi, 3 kilo") produces a new
   draft, and the old one is superseded.
4. `commit_entry(user_confirmed=true)` is refused unless the draft is current, and unless
   an owner approval exists when the credit limit would be crossed.
5. `undo_entry` reverses balance and stock and sends a correction message.
6. `escalate_to_owner` handles unclear audio after two tries, disputes or out-of-policy requests.

Every tool call is logged with arguments, outcome and execution time, and is shown live
in the **Agent actions** panel. Owner actions are highlighted separately.

## 2-minute demo script

| # | Say (with noise on) | Shows |
|---|---|---|
| 1 | "Munshi ji, Ramesh ko 2 kilo chawal aur ek litre tel udhaar mein likh do" | Hinglish, multi-step tools |
| 2 | Agent: "Kaunse Ramesh — teacher wale ya doodh wale?" → "Teacher wale" | duplicate-name exception |
| 3 | Agent: "Tel kaunsa — sarson ya refined?" → "Sarson" | ambiguous-item exception |
| 4 | While it is reading back: **"Nahi nahi, chawal 3 kilo"** | interruption + spoken correction |
| 5 | "Haan, likh do" | confirmation → commit → WhatsApp receipt |
| 6 | "Doodh wale Ramesh ko do packet atta" | credit limit crossed → **owner approval** → click Approve → agent commits |
| 7 | Tamil: "Murugan anna 300 rupees kuduthaar, account-la podunga" | second language, payment |
| 8 | "Last entry galat ho gayi, cancel karo" | undo |
| 9 | Mumble an unclear name twice | escalation to owner |

Keep the header in frame. It shows the **voice→voice latency** of every turn, its median,
the server-side latency, tokens and the no-human rate.

## Submission answers

**1. Target user and setting.** Owners and counter staff at India's kirana stores
(about 12–13 million by common industry estimates; verify the figure you cite). They stand
at a crowded counter, one hand on goods and the other on a phone, and speak Hindi or
regional languages mixed with English. Many customers buy on *udhaar* (credit) recorded
in a paper bahi-khata.

**2. Operational friction.** Credit sales are written on paper, or typed later into an app,
between customers. Entries get missed, quantities and prices are wrong, names are confused
(two Rameshes), credit limits are ignored, and customers dispute balances because they
never received a receipt. Typing English menus does not fit the counter.

**3. Action execution path.** Voice → Gemini Live (understanding, language, interruption)
→ `find_customer` → `prepare_entry` (business rules on the server: pricing, stock, credit
limit, duplicates) → spoken read-back and confirmation or correction → (owner approval if
the limit is crossed) → `commit_entry` (ledger, stock, balance) → WhatsApp receipt → spoken
confirmation. Undo and escalation are first-class tools. The full trail is in the actions log.

**4. Commercial viability.** These are illustrative assumptions; replace them with your own
measurements.
- Time: an estimated ~20 s saved per entry versus writing and later typing, × ~80 credit
  entries/day ≈ ~27 min/day per shop.
- Leakage: unrecorded or forgotten udhaar is a direct loss. Recovering even 1% of monthly
  credit sales usually exceeds the subscription.
- Cost per transaction = (tokens per committed entry, shown live in the UI) × the current
  Gemini Live price from the Google Cloud pricing page. Measure it during the demo and
  report the real number.
- Pricing idea: ₹99–199/month per shop, and later lending partnerships, since the ledger
  becomes a credit-history signal.

## Metrics the UI measures

| Metric | How it is measured |
|---|---|
| Voice→voice latency | Browser clock: end of the user's speech (clean-mic energy VAD) → first agent audio byte received. Includes network and any tool time. |
| Server-side latency | Server clock: Gemini's end-of-speech signal, or else the last user transcript chunk → first audio chunk. Tool execution time is shown separately. |
| Tool latency | Per-call execution time in the actions log |
| No-human rate | (committed − owner approvals) / (committed + escalations) |
| Tokens | Sum of the `usage_metadata.total_token_count` values Gemini reports during the session |

## Known limitations

- The shop backend and WhatsApp are mocked (SQLite + outbox table), as the challenge allows.
- The synthetic noise is generated, not recorded; use real noise for the final video.
- A Live session has a maximum duration. Context-window compression is enabled, but
  session resumption is not implemented; click Start again if the session closes.
- Firefox may reject a 16 kHz capture context. Use Chrome or Edge.
