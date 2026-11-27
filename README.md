# VOXERA

**Deterministic Voice AI Runtime & Live Operations Platform for Indian Hinglish + Multilingual Commerce**

Voxera turns spoken customer phone/web calls into verified, transactional orders and bookings (`#VX-XXXX`) with sub-second voice turns, strict Python price/cart enforcement, and a real-time operator command board.

---

## Screenshots

![Voxera Hero & Agent Studio](docs/images/landing.jpg)

<p align="center">
  <img src="docs/images/voice-modal.jpg" width="48%" alt="Voxera Live Voice Telephony Console" />
  <img src="docs/images/ops-board.jpg" width="48%" alt="Voxera Live Owner Ops Board" />
</p>

![Launch & Integrations (Telegram Ops Bot & Signed Webhooks)](docs/images/launch-integrations.jpg)

---

## Architecture Overview & Voice Pipeline

```mermaid
flowchart LR
    Mic["Browser Mic (48kHz Native PCM)"] -->|"1400ms Utterance Flush + WS"| DG["Deepgram STT (nova-3 multi / nova-2 fallback + Catalog Boosting)"]
    DG -->|"Transcript"| FSM["Deterministic Order Engine (order_fsm.py)"]
    FSM -->|"Tool Loop (reasoning_effort=low)"| LLM["Groq (gpt-oss-20b / 120b) -> Gemini Fallback"]
    LLM -->|"set_cart_items / set_item_quantity / set_customer_details"| FSM
    FSM -->|"AWAITING_CONFIRM + Bilingual Affirmative (0ms LLM Fast-Path)"| DB["Neon PostgreSQL ACID Commit (#VX-XXXX) + NotificationOutbox"]
    FSM -->|"Verified Guarded Reply"| TTS["Edge-TTS (hi-IN-SwaraNeural, Semaphore=2) -> gTTS Fallback"]
    TTS --> Mic
    DB -->|"Live SSE"| Ops["/ops/[agentId] & /developers/[agentId]"]
```

### Core Subsystems

- **STT (`backend/services/deepgram_stream.py`, `frontend/src/lib/deepgramClient.ts`):**
  - Native 48kHz Int16 PCM WebSocket streaming via Deepgram (`nova-3` + `language=multi`, with automatic `nova-2` fallback).
  - Dynamic per-agent catalog vocabulary boosting (`keyterm` / `keywords`) loaded cleanly from Neon catalog snapshots.
  - 1400ms client-side utterance flush timer for responsive turn-taking in noisy environments.
- **LLM & Deterministic Order Engine (`backend/services/order_fsm.py`, `backend/services/llm_router.py`):**
  - Groq tool-calling pipeline (`openai/gpt-oss-20b` / `openai/gpt-oss-120b` with `reasoning_effort="low"` and automatic Gemini Flash failover).
  - Declarative replace-mode `set_cart_items` and absolute `set_item_quantity` tools eliminate `+1` stacking on mid-call order edits.
  - Strict multi-variant disambiguation (`NEEDS_VARIANT`) prevents silent defaulting (e.g., never silently assuming Full vs. Half).
  - Post-LLM deterministic Python numeric & state guard (`enforce_verified_cart_total`) guarantees spoken line totals and cart totals match exact `Decimal` catalog math and never re-ask premature or post-commit prompts.
  - Bilingual (Latin + Devanagari Hindi) affirmative detector (`_is_pure_affirmative`) + spoken phone normalizer (`+91`, spaces, leading `0`, Devanagari digits) driving a deterministic `AWAITING_CONFIRM -> COMMITTED` fast-path with **0ms LLM guesswork**.
- **TTS (`backend/services/voice_io.py`, `frontend/src/components/AgentLiveSessionModal.tsx`):**
  - Parallel chunked Edge-TTS (`hi-IN-SwaraNeural`, frontend chunk concurrency 2) protected by `asyncio.Semaphore(2)` to prevent upstream WebSocket throttling.
  - Automatic server-side Indian `gTTS` fallback (`lang="hi", tld="co.in"`) so `/api/voice/tts` never silently drops audio during live calls.
- **State, Storage & Dispatch (`backend/services/context_memory.py`, `backend/services/order_commit.py`, `backend/database.py`):**
  - RAM-first `ContextWindowManager` mirrored to Upstash Redis (fail-open, 1.5s cap) + zero-DB JWT warm turn execution.
  - Neon PostgreSQL ACID order commits (`SELECT ... FOR UPDATE` stock/price re-verification, idempotency key protection, unique `#VX-XXXX` codes) paired with transactional `NotificationOutbox` delivery.
- **Live Operations & Developer Console:**
  - Real-time `/ops/[agentId]` live order board with SSE updates and instant menu stock toggles.
  - `/developers/[agentId]` webhook signing, trace inspection, and embeddable voice integration console.

---

## Performance & Verification Highlights

- **~1.1s warm voice turn latency** on cached catalog & RAM-first conversation memory (`[TURN_TIMING]`).
- **0ms LLM overhead** on deterministic `AWAITING_CONFIRM -> COMMITTED` confirmations (direct Python ACID commit path).
- **241 passing backend pytest tests** covering deterministic entity resolution, cart mutation & numeric guards, bilingual confirmation fast-path, ACID SQLite/Postgres commit locks, Deepgram WS framing, Edge-TTS/gTTS failover, Telegram ops, and SSE outbox dispatch.
- **Clean Next.js TypeScript production build** (`tsc --noEmit` and `next build`).

---

## Environment Variables

Configure `backend/.env` (see `.env.example` / `backend/config.py`):

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL connection string (`postgresql+asyncpg://...`, e.g., Neon) |
| `REDIS_URL` | Recommended | Upstash/Redis URL for cross-restart draft & conversation mirror (fails open to RAM) |
| `GROQ_API_KEY` | Yes | Groq API key for fast tool-calling & voice phrasing |
| `DEEPGRAM_API_KEY` | Yes | Deepgram API key for live 48kHz streaming STT |
| `DEEPGRAM_MODEL` | Optional | Deepgram model override (defaults to `nova-3` with `nova-2` fallback) |
| `DEEPGRAM_LANGUAGE` | Optional | Deepgram language setting (defaults to `multi` for Hinglish/Hindi/English) |
| `GEMINI_API_KEY` | Optional | Google Gemini API key for automatic LLM failover |
| `JWT_SECRET` | Yes | Signing secret for owner/dashboard JWT authentication |
| `FRONTEND_ORIGIN` | Optional | Comma-separated CORS origins (default `http://localhost:3000`) |

---

## Local Development & Verification

### Backend
```bash
cd backend
python -m venv venv
.\venv\Scripts\activate      # Windows (or: source venv/bin/activate on Linux/macOS)
pip install -r requirements.txt
uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Run the backend test suite:
```bash
backend\venv\Scripts\pytest backend/tests -v
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000) to use the Agent Studio, Live Voice Modal, `/ops/[agentId]`, and `/developers/[agentId]`.
