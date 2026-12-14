# VOXERA

**Deterministic Voice AI Runtime, Hybrid RAG Knowledge Engine & Live Operations Platform for Indian Hinglish + Multilingual Businesses**

Voxera lets any small or mid-sized business—restaurants, clinics, salons, bike/auto repair bays, retail stores, or support desks—upload their catalogs, FAQs, and policy documents to launch a verified, cost-optimized Hinglish/Hindi/English voice agent in seconds.

It converts spoken customer calls into verified orders, appointments (`#VX-XXXX`), and grounded policy/order-status answers with sub-second voice turns, strict Python price/cart enforcement, pre-launch adversarial red-teaming, and a real-time operator command board.

---

## Real-World Problems Voxera Solves

1. **Multi-Domain Business Support (`order`, `appointment`, `general`):** Works for food/retail ordering, clinic/salon/repair slot booking, and FAQ/policy customer support.
2. **Zero Financial or Policy Hallucinations:** Python enforces exact `Decimal` catalog pricing, variant disambiguation (`Half` vs. `Full`), stock locks (`SELECT ... FOR UPDATE`), no-discount output guards, and 2-factor verified order status lookups (`check_order_status`).
3. **Zero-Typing Onboarding via Multi-Document Upload:** Owners upload price lists (`.csv`), policy/FAQ documents (`.pdf`, `.txt`, `.md`), or even scanned menu PDFs (with multimodal vision fallback) without manually typing everything.
4. **One Unified Architecture for Small & Large Catalogs:** Both 5-item and 500+ item businesses run through the same Hybrid RAG (`BM25 + cosine` / Neon `tsvector`) + Deterministic RapidFuzz pipeline, with minimum relevance thresholds so unrelated queries never inject noisy policies.
5. **Affordable Cloud Economics:** Combines fast, low-cost cloud models (`gpt-oss-20b`, `Gemma 4 26B-A4B`, `Gemini 2.5 Flash-Lite`, `llama-3.1-8b-instant`, `Gemma 4 31B` build-time compiler), an optional `budget_mode` STT clip path, 0ms Python affirmative commits, and an expanded 256-entry TTS cache.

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
    Owner["Owner Prompt + Multi-Doc Upload"] -->|"pypdf / CSV + Vision OCR Fallback"| Build["Build Compiler & 12-Case Red-Team (Gemma 4 31B / gpt-oss-120b)"]
    Build -->|"Catalog + Slots + KnowledgeChunks"| DB["Neon PostgreSQL (ACID + Hybrid RAG)"]
    Mic["Caller Mic (48kHz PCM / Budget Clip)"] -->|"WS / HTTP"| STT["Deepgram (nova-3/nova-2) / Groq Whisper"]
    STT -->|"Transcript"| RAG["Unified Hybrid RAG (knowledge_rag.py)"]
    RAG -->|"Filtered Items + Policy Chunks"| FSM["Deterministic FSM (order_fsm.py)"]
    FSM <-->|"Tool Loop (reasoning low/none)"| LLM["Groq gpt-oss-20b -> Gemma 4 26B-A4B / Flash-Lite"]
    FSM -->|"AWAITING_CONFIRM + Yes (0ms Fast-Path)"| DB
    FSM -->|"2FA Order Lookup (check_order_status)"| DB
    FSM -->|"Guarded Reply (output_guard.py)"| TTS["Edge-TTS (Cache=256) -> gTTS Fallback"]
    TTS --> Mic
    DB -->|"Live SSE & Outbox"| Ops["/ops/[agentId] & /developers/[agentId]"]
```

### Core Subsystems

- **STT (`backend/services/deepgram_stream.py`, `backend/services/voice_io.py`, `frontend/src/lib/deepgramClient.ts`):**
  - Live 48kHz Int16 PCM WebSocket streaming via Deepgram (`nova-3` + `language=multi`, with automatic `nova-2` fallback) and prioritized per-agent catalog boosting (`keyterm` / `keywords`).
  - Optional `budget_mode` clip transcription via Groq `whisper-large-v3-turbo` (`$0.04/hr`) or Deepgram `nova-2`, plus a 1400ms client-side utterance flush timer.
- **Cost-Tier LLM Router (`backend/services/llm_router.py`, `backend/services/context_memory.py`):**
  - **Build & 12-Case Red-Team Judge (`BUILDER_AND_JUDGE`):** `gemma-4-31b-it` primary with automatic failover to `openai/gpt-oss-120b`, `gpt-oss-20b`, `qwen3.8-27b`, and `gemini-2.5-flash-lite`.
  - **Live Voice (`VOICE_REALTIME`):** `openai/gpt-oss-20b` (`reasoning_effort="low"`) primary, with fast fallbacks to `gemma-4-26b-a4b-it` (MoE) and `gemini-2.5-flash-lite` (`reasoning_effort="none"`).
  - **Background Summarization (`SUMMARIZER`):** `llama-3.1-8b-instant` and `gemini-2.5-flash-lite`.
- **Unified Hybrid RAG & Deterministic Order Engine (`backend/services/knowledge_rag.py`, `backend/services/order_fsm.py`, `backend/services/entity_resolver.py`):**
  - Indexes all catalog items, policies, FAQs, and uploaded docs into `knowledge_chunks` using BM25 + normalized token/character-trigram cosine scoring (with Neon `tsvector` pre-ranking and Hinglish synonym expansion).
  - Enforces minimum relevance thresholds (`MIN_ITEM_SCORE`, `MIN_POLICY_SCORE`) so unrelated queries never pollute the prompt.
  - Declarative `set_cart_items` and `set_item_quantity` prevent `+1` stacking on mid-call corrections; `NEEDS_VARIANT` blocks silent guessing; broadened Devanagari normalization resolves non-food terms (clinic, salon, bike repair, retail).
  - `check_order_status` enforces **2-factor identity verification** (requiring at least two matching details among `order_code`, full 10-digit `customer_phone`, and `customer_name`) before returning order details.
  - Post-LLM Python guard (`output_guard.py`) strips `<think>` tags, blocks prompt leaks, blocks unapproved discounts, and verifies every currency amount against the `Decimal` catalog whitelist.
  - Bilingual (Latin + Devanagari Hindi) affirmative detector (`_is_pure_affirmative`) drives a deterministic `AWAITING_CONFIRM -> COMMITTED` fast-path with **0ms LLM overhead**.
- **Multi-Document Ingestion & Scanned-PDF Fallback (`backend/services/catalog_parser.py`, `frontend/src/components/PromptCommandDeck.tsx`):**
  - Supports multi-file uploads (`/api/catalog/parse-multi`) across `.pdf`, `.txt`, `.md`, and `.csv` with no 6k/12k truncation on knowledge documents.
  - Uses fast `$0` `pypdf`/CSV parsing first, falling back to cloud multimodal vision only when `pypdf` extracts empty text (scanned/image PDFs).
- **Owner Persona & Voice Controls (`backend/services/combat_graph.py`, `backend/schemas.py`, `frontend/src/components/PromptCommandDeck.tsx`):**
  - Clean `default` balanced preset plus optional custom `persona_config` (`calmness`, `confidence`, `voice_id`, `speaking_rate`) updatable via `PATCH /api/agents/{agent_id}/persona` without ever overriding `BASELINE_RULES`.
- **TTS (`backend/services/voice_io.py`, `frontend/src/components/AgentLiveSessionModal.tsx`):**
  - Chunked Edge-TTS (`hi-IN-SwaraNeural`, `asyncio.Semaphore(2)`) backed by a 256-entry, 1-hour in-memory `_TTS_CACHE` and automatic Indian `gTTS` (`lang="hi", tld="co.in"`) fallback.
- **State, Storage & Live Ops (`backend/services/context_memory.py`, `backend/services/order_commit.py`, `backend/database.py`):**
  - RAM-first `ContextWindowManager` mirrored to Upstash Redis + Neon PostgreSQL ACID commits (`SELECT ... FOR UPDATE`, idempotency keys, `#VX-XXXX` codes) + transactional `NotificationOutbox` driving `/ops/[agentId]`, `/developers/[agentId]`, Telegram alerts, and signed webhooks.

---

## Performance & Verification Highlights

- **Sub-second warm voice turns** on cached catalog & RAM-first conversation memory (`[TURN_TIMING]`).
- **0ms LLM overhead** on deterministic `AWAITING_CONFIRM -> COMMITTED` confirmations.
- **250 passing backend pytest tests** covering unified Hybrid RAG (small & large catalogs, relevance threshold filtering, paraphrase recall), 2-factor verified order lookup, non-food Devanagari resolution, cost-tier routing, multi-doc & vision fallback parsing, persona controls, ACID commit locks, Deepgram WS framing, Edge-TTS/gTTS failover, Telegram ops, and SSE outbox dispatch.
- **Clean Next.js TypeScript production build** (`tsc --noEmit` and `next build`).

---

## Environment Variables

Configure `backend/.env` (see `backend/.env.example` / `backend/config.py`):

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL connection string (`postgresql://...` or `postgresql+asyncpg://...`, e.g., Neon) |
| `REDIS_URL` | Recommended | Upstash/Redis URL for cross-restart draft & conversation mirror (fails open to RAM) |
| `GROQ_API_KEY` | Yes | Groq API key for fast tool-calling & Whisper clip STT |
| `GEMINI_API_KEY` | Recommended | Google Gemini API key for `Gemma 4 31B`, `Gemma 4 26B-A4B`, `Flash-Lite`, and scanned-PDF vision |
| `DEEPGRAM_API_KEY` | Yes | Deepgram API key for live 48kHz streaming STT |
| `DEEPGRAM_MODEL` | Optional | Deepgram model override (defaults to `nova-3` with `nova-2` fallback) |
| `DEEPGRAM_LANGUAGE` | Optional | Deepgram language setting (defaults to `multi` for Hinglish/Hindi/English) |
| `JWT_SECRET` | Yes | Signing secret for owner/dashboard JWT authentication |
| `FRONTEND_ORIGIN` | Optional | Comma-separated CORS origins (default `http://localhost:3000`) |
| `CEREBRAS_API_KEY` | Optional | Optional Cerebras API key for extra build/judge failover |
| `ELEVENLABS_API_KEY` | Optional | Optional ElevenLabs key (used when strict Indian-voice mode is disabled) |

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
