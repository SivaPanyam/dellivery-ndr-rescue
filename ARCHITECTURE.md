# Dellivery NDR Rescue — System Architecture

> Automated COD Non-Delivery Report (NDR) recovery orchestrator with deterministic multilingual NLU, idempotent TMS write-backs, persistent Dead-Letter Queue (DLQ), brand-policy enforcement, voice fallback lifecycle, and a real-time SSE ops console.

---

## 1. System Overview & End-to-End Flow

```mermaid
flowchart LR
    subgraph Ingest["NDR Ingestion (Single-Worker FastAPI)"]
        WH["POST /api/webhooks/tms\n(X-Webhook-Secret)"]
        POLL["background() Poll Loop\nGET /v1/ndr (limit=18 rpm)"]
        EVAL["POST /api/eval/conversations\n(EVAL_HOOKS=1)"]
    end

    subgraph Core["Orchestrator & NLU (app/main.py, app/agent.py, app/nlu.py)"]
        CREATE["create() + _ingest_lock\nBrandConfig + phone_hash + optout check"]
        SM["agent.start() / agent.handle()\nDeterministic NLU -> optional Haiku fallback"]
        REPLY["reply() + locks[cid]"]
    end

    subgraph Channels["Customer & Ops Surfaces"]
        CHAT["Customer Chat\napp/chat.html (/chat/{cid})\nGET/POST /api/chat/{cid}"]
        UI["Ops Console\napp/ui.html (/)\n/api/ops/* + CSV export"]
        SSE["EventBus (app/events.py)\nGET /api/ops/stream"]
    end

    subgraph Reliability["Idempotent TMS Client & Recovery"]
        TMS["TMS Client (app/tms.py)\n28 rpm window + 2048 LRU pin cache\nSHA-256 Idempotency-Key"]
        DLQ["DLQ Worker (process_pending_writes)\n_dlq_lock -> locks[cid]\nExponential backoff"]
        VOICE["Voice Fallback (app/voice.py)\nSimulatedVoiceProvider\nPOST /api/webhooks/voice"]
    end

    subgraph Store["Persistence & Telemetry"]
        DB["SQLite WAL (app/db.py)\nRepository Protocol (app/repository.py)\nconv, optout, tms_writes, pending_writes, voice_calls, meta"]
        OBS["/healthz, /readyz, /metrics\nJSON Scrubbed Logs"]
    end

    WH --> CREATE
    POLL --> CREATE
    EVAL --> CREATE
    CREATE --> DB
    CREATE --> SSE

    CHAT <--> REPLY
    REPLY --> SM
    SM --> TMS
    SM -- "Retryable TMSError" --> DB
    TMS -- "GET /v1/pincodes/{pin}\nPOST /v1/shipments/{awb}/{action}" --> EXT_TMS["External TMS API"]

    DB --> DLQ
    DLQ --> TMS
    DLQ -- "Success on human conv" --> DB
    DLQ --> SSE

    POLL -. "60s tick: follow_up()" .-> VOICE
    VOICE --> DB
    VOICE --> SSE

    SSE --> UI
    UI <--> DB
    DB --> OBS
```

### End-to-End Lifecycle
1. **Ingestion (`create`):** NDR events arrive via `POST /api/webhooks/tms` (or legacy `/api/webhooks/tms/{secret}`), periodic `poll()` (`POLL=1`, every 300s at `18 rpm` ceiling), or `POST /api/eval/conversations` (`EVAL_HOOKS=1`). `_ingest_lock` + `db.has_ndr(awb, scope)` deduplicates `(awb, ndr_id)`.
2. **Initialization:** `create()` resolves `BrandConfig` (`config/brands.json`), computes `db.phone_hash(phone, awb)` via HMAC-SHA256, checks `optout` status, sends the localized opening message (`agent.start()`), persists the conversation in SQLite, and publishes `conv_updated` to `EventBus`.
3. **Customer Turn (`reply` -> `agent.handle`):** Customer replies via `app/chat.html` (`/api/chat/{cid}`) or eval hooks under per-conversation `locks[cid]`. `nlu.parse()` runs deterministic regex/date/address rules first, falling back to `claude-haiku-4-5` only for unclassified non-address turns when `ANTHROPIC_API_KEY` is set.
4. **Confirmation & TMS Write (`agent.commit`):** Mutations enter `state="confirm"` first; explicit `yes` triggers ordered `TMS.write()` calls (`address` -> `payment-mode` -> `reattempt` -> `rto`) with a deterministic SHA-256 `Idempotency-Key`.
5. **Failure & Follow-Up Recovery:** Retryable write failures (`429`, `5xx`, transport errors) enqueue into `pending_writes` and escalate the conversation to `state="human"`. The 60s `background()` loop replays due DLQ entries, sends one no-reply `nudge` after `REMIND_MIN` (default `30` min), and after another `REMIND_MIN` hands off to `human` and optionally queues a voice call (`VOICE_FALLBACK=1`).

---

## 2. Module Map

| Path | Role & Key Symbols |
| :--- | :--- |
| `app/__init__.py` | Package marker. |
| `app/main.py` | FastAPI app (`lifespan`), `background()` loop (`poll`, `process_pending_writes`, `follow_up`), auth dependencies (`ops`, `metrics_auth`, `hooks`), webhook ingestion, `/api/chat/*`, `/api/ops/*`, `/healthz`, `/readyz`, `/metrics`, `_WebhookRedactFilter`, `_csv_safe`. |
| `app/agent.py` | Conversation state machine (`start`, `handle`, `commit`, `summary`, `say`, `event`), brand-policy guards, localized template tables (`T`, `GREET`, `WHY`, `_SLOT_LABELS`) for 5 languages. |
| `app/nlu.py` | Deterministic NLU (`INTENTS`, `SLOTS`, `language`, `date_of`, `valid_dates`, `address`, `looks_like_address`, `is_pincode_only_correction`), PII scrubbing (`mask`, `scrub_for_log`), optional `claude-haiku-4-5` single-word intent classifier in `parse()`. |
| `app/tms.py` | Async `httpx` TMS client (`TMS`, `TMSError`, `is_retryable_error`): `(base_url, key)` 28 rpm sliding-window limiter, safe/idempotent retry loop, RFC 9110 `_parse_retry_after`, `idempotency_key`, bounded LRU `check_pincode` cache, paginated `ndrs` generator. |
| `app/db.py` | `Database` / `SQLiteRepository` implementing `Repository`: SQLite WAL mode, `threading.RLock`, schema & migration (`conv`, `optout`, `tms_writes`, `pending_writes`, `voice_calls`, `meta`), `phone_hash`, DLQ and voice queue CRUD. |
| `app/repository.py` | `@runtime_checkable` `Repository(Protocol)` decoupling domain/orchestration logic from SQLite persistence. |
| `app/events.py` | `EventBus`: in-process bounded `asyncio.Queue` fan-out (`max_queue=100`) with oldest-frame eviction and newline sanitization. |
| `app/voice.py` | `VoiceProvider(Protocol)`, `SimulatedVoiceProvider` (idempotent `OrderedDict` cache, PII-free structured logs), `VOICE_STATUSES`, `ALLOWED_TRANSITIONS`. |
| `app/config.py` | Pydantic v2 `BrandConfig`, `load_brands()`, `get_brand_config()`, `ALL_ACTIONS`, `ALL_LANGUAGES`, `VALID_TONES`. |
| `app/chat.html` | Zero-CDN WhatsApp-style customer chat UI (`/chat`, `/chat/{cid}`), 3s visibility-aware polling, quick-reply chips, `STOP` confirmation prompt, locked state banners. |
| `app/ui.html` | Zero-CDN Ops Console (`/`): Bearer-authenticated SSE client (`fetch` + `ReadableStream`) with 5s polling fallback, tabs (`Conversations`, `DLQ`, `Voice Calls`, `Brand Policies`), filters, live takeover, CSV export. |
| `config/brands.json` | Per-brand policy overrides for `Sugar Cosmetics`, `boAt`, and `Mamaearth`. |
| `docs/discovery.md` | Pilot discovery synthesis grounded in 2,000 historical NDRs (`data/ndr_events.jsonl`), success criteria, scope, and trade-offs. |
| `docs/walkthrough.md` | FDE pilot runbook: wrong-reschedule incident response, trade-off table, Week-1 alerting thresholds, and swap boundaries. |
| `docs/pilot_pack/client_brief.md` | Pilot brief from Ritu Malhotra (Ops Head): baseline metrics, constraints, and 4-week targets. |
| `docs/pilot_pack/kickoff_transcript.md` | Kickoff transcript covering TMS limits, idempotency, Hinglish/Hindi/Tamil expectations, and legal/brand rules. |
| `eval/__init__.py` | Eval package marker. |
| `eval/run.py` | 300-sample deterministic evaluation harness replaying `sample_conversations.jsonl` against `httpx.MockTransport` and asserting writes, timelines, voice/nudge behavior, and reply scripts. |
| `eval/sample_conversations.jsonl` | 300 synthetic/sample NDR evaluation cases across 9 gold actions and 4 languages (`en`, `hi`, `hinglish`, `ta`). |
| `tests/test_core.py` | 9 unit tests for state machine, TMS retries/pagination/pincode cache, brand policies, Tanglish, address edge cases, and DB HMAC/voice idempotency. |
| `tests/test_api.py` | 4 API tests for eval hooks, header webhook deduplication & access-log redaction, ops filters, takeover, voice calls, and missing customer name handling. |
| `tests/test_adversarial.py` | 30 security, reliability, and contract tests (prompt injection, secret exfiltration, ReDoS latency, CSV injection, DLQ retry/recovery, SSE backpressure, auth fail-closed, HTML hardening). |
| `.github/workflows/ci.yml` | GitHub Actions CI (`ubuntu-latest`, Python 3.12, `DB=:memory:`): `compileall`, `pytest -v`, and `python -m eval.run`. |

---

## 3. Reliability & Idempotency Model

### Deterministic Write Idempotency
- `TMS.idempotency_key(awb, scope, action, body)` computes:
  ```python
  hashlib.sha256(json.dumps([awb, scope, action, body], sort_keys=True).encode("utf-8")).hexdigest()
  ```
- Every `TMS.write()` attaches `Idempotency-Key: <sha256>` on `POST /v1/shipments/{awb}/{action}`. Re-sending after a dropped response (`httpx.ReadTimeout`) or DLQ replay produces the exact same key, preventing duplicate courier bookings.

### Safe/Idempotent-Only Retries & RFC 9110 `Retry-After`
- `TMS.request()` retries up to `max_attempts=6` (when unset) **only** if `method.upper() in {"GET", "HEAD", "PUT", "DELETE", "OPTIONS"}` or an `Idempotency-Key` header is present. Unkeyed `POST`s fail after `1` attempt.
- **Retryable outcomes:** HTTP `429`, `5xx`, invalid JSON responses, and `httpx.TransportError`. Non-429 `4xx` responses raise `TMSError` immediately with masked error detail (`nlu.mask(...)[:120]`).
- **Backoff & `Retry-After`:** Standard retries sleep `min(20.0, backoff * (2 ** i) * (1 + random.random()))`. On `429`, `_parse_retry_after()` parses both numeric seconds and RFC 9110 HTTP-dates (`email.utils.parsedate_to_datetime`), clamped to `[0.5, 65.0]` seconds (default `5.0`).

### Rate Limiting & Bounded Pincode Cache
- **Sliding-Window Limiter:** `TMS._throttle()` enforces a `28 rpm` default ceiling per `(base_url, key)` tuple using a 60-second `collections.deque` of `time.monotonic()` timestamps (staying under the TMS 30 rpm limit). When `len(_windows) > 32`, inactive keys (`> 60s`) are pruned. `poll()` passes `limit=18` to reserve bandwidth for interactive chats.
- **Pincode Cache:** `TMS._pin_cache` is an `OrderedDict` LRU capped at `2048` entries with `pin_cache_ttl=3600.0` seconds. HTTP `400`, `404`, and `422` responses are cached as `{"serviceable": False}`.

### Persistent DLQ (`pending_writes`) & Lock Ordering
- **Enqueue:** On retryable `TMSError` (`status_code is None or 429 or >= 500`) during `agent.commit()` or `stop` opt-out, `on_write_error` inserts into `pending_writes` (`INSERT OR IGNORE` on `idem_key`, `max_attempts=8`, `status='pending'`) and conversation state moves to `human` (except `stop`, which stays `closed` with `opt_out_sync_pending=True`).
- **Replay:** `process_pending_writes()` runs every 60s in `background()` (or on demand via `POST /api/ops/dlq/{write_id}/retry`). It calls `TMS.write(..., max_attempts=1)` so each DLQ tick performs a single network attempt rather than compounding with the 6-attempt client loop.
- **Backoff & Dead-Lettering:** Failed retryable attempts compute `next_retry_at = ts + min(DLQ_MAX_BACKOFF_S=3600, DLQ_BASE_BACKOFF_S=10 * 2**(attempts-1))`. Non-retryable `TMSError` or `attempts >= max_attempts` transitions the row to `status='dead_letter'`.
- **Automatic Recovery (`human` -> `done`):** When a non-`opt-out` DLQ write succeeds, if the conversation is still in `state == "human"` and `not db.has_unfinished_writes(conv_id)`, `process_pending_writes()` transitions the conversation to `state = "done"` and populates `outcome` and `resolved_at`.
- **Lock Ordering:**
  - `process_pending_writes()` strictly acquires `_dlq_lock` -> `locks[conv_id]` (never reversed), while `reply()` and `background()` follow-ups acquire only `locks[cid]`.
  - `_ingest_lock` serializes `db.has_ndr()` + `create()` during webhook/poll ingestion.
  - `Database._lock` (`threading.RLock`) guards all synchronous SQLite operations inside `app/db.py`.

---

## 4. Conversation State Machine & Safety Guards

```mermaid
stateDiagram-v2
    [*] --> new: create()
    new --> closed: opted_out == True
    new --> open: start() [default / COD / FUTURE]
    new --> ask_addr: start() [ADDRESS + allowed]
    new --> human: start() [action disallowed by brand]

    open --> ask_addr: intent == address
    open --> confirm: valid plan ready (reattempt / prepaid / rto)
    ask_addr --> confirm: serviceable pin + len(line1) >= 6
    confirm --> done: intent == yes -> commit() succeeds
    confirm --> human: commit() fails (TMSError -> DLQ)
    confirm --> open: intent == no (non-address)
    confirm --> ask_addr: intent == no (had address)

    open --> human: REMIND_MIN x2 no-reply / intent==human / brand_policy_blocked
    ask_addr --> human: REMIND_MIN x2 no-reply / brand_policy_blocked
    done --> human: post-resolve change request
    human --> done: DLQ replay completes all pending writes

    open --> closed: intent == stop / abuse
    ask_addr --> closed: intent == stop / abuse
    confirm --> closed: intent == stop / abuse
    done --> closed: intent == stop / abuse
```

### NLU Pipeline & LLM Guardrails
- **Deterministic First (`app/nlu.py`):** Regex rules match `INTENTS` (`stop`, `discount`, `offtopic`, `abuse`, `human`, `not_ordered`, `cancel`, `prepaid`, `address`, `no`, `yes`, `reschedule`) and `SLOTS` (`morning`, `afternoon`, `evening`).
- **Optional LLM Classifier Fallback:** Invoked **only** when `ANTHROPIC_API_KEY` is set, `llm=True` (`c["state"] != "ask_addr"`), and rules extract no intent, date, slot, pincode, or address signature (`looks_like_address`). Calls `claude-haiku-4-5` (`LLM_MODEL`) with `max_tokens=50` on `nlu.mask(text, names)` and accepts only a single word in `INTENTS` excluding `yes`, `no`, and `stop` (confirmations and opt-outs cannot be hallucinated by the LLM).
- **Zero-Hallucination Templates:** All customer-facing messages render from fixed localized dicts (`agent.T`, `agent.GREET`, `agent.WHY`) across `en`, `hinglish`, `hi` (Devanagari), `ta` (Tamil script), and `tanglish`.
- **Policy & Date Constraints:**
  - `discount` -> `no_offer` template (explicitly refuses discounts, refunds, or free delivery).
  - `nlu.valid_dates()` restricts re-attempts to IST (`UTC+05:30`) `today..today+3` excluding Sundays (`weekday() == 6`).
  - `config/brands.json` (`BrandConfig`) enforces allowed `actions`, `languages`, `tone`, and `voice_fallback`; blocked actions log `brand_policy_blocked` and escalate to `human`.

### PII Isolation & `STOP` Opt-Out Resilience
- **PII Masking:** `nlu.mask()` replaces URLs (`[URL]`), emails/UPI IDs (`[EMAIL]`), AWBs (`[AWB]`), customer name tokens (`[NAME]`), and 6–15 digit phone patterns (`[NUMBER]`). `nlu.scrub_for_log()` applies `mask()`, strips ASCII control characters, and truncates to 200 chars.
- **Local Address Parsing:** When `c["state"] == "ask_addr"` or `looks_like_address(text)` is true, `parse()` never calls the LLM; `nlu.address()` extracts `(line1, landmark, pin_tok)` locally (supporting spaced pincodes like `560 001` and pincode-only corrections).
- **HMAC-SHA256 Phone Hashing:** `Database.phone_hash()` hashes the last 10 phone digits (or `awb:<awb>` fallback) using HMAC-SHA256 with `PII_HASH_SECRET` or a generated 32-byte hex key persisted in `meta(k='pii_hash_secret')`.
- **Resilient `STOP`:** Immediately sets `opted_out=True`, `state="closed"`, persists the hash in `optout`, and attempts `POST /v1/shipments/{awb}/opt-out`. If TMS fails, `pending_writes` queues the opt-out sync while local enforcement immediately blocks all future replies, `takeover()`, and `follow_up()` nudges.

---

## 5. Security & Auth Boundaries

| Boundary | Mechanism & Exact Enforcement |
| :--- | :--- |
| **Ops & Metrics Auth** | Header-only (`Authorization: Bearer <token>` or `X-Ops-Token`); no `?token=` query parameter support anywhere, keeping tokens out of URLs and access logs. |
| **Constant-Time Comparison** | `_secret_eq(a, b)` encodes strings as UTF-8 and compares via `hmac.compare_digest`, rejecting empty values (`bool(a and b)`). |
| **Fail-Closed `/metrics`** | `metrics_auth` denies requests (`401`) unless `OPS_TOKEN` matches or `METRICS_PUBLIC=1` is explicitly set; unset `OPS_TOKEN` fails closed. |
| **Webhook Auth & Log Redaction** | `POST /api/webhooks/tms` authenticates `X-Webhook-Secret` vs `WEBHOOK_SECRET` (`404` on mismatch). Legacy `POST /api/webhooks/tms/{secret}` is scrubbed from `uvicorn.access` logs by `_WebhookRedactFilter` (`/api/webhooks/tms/[REDACTED]`). `POST /api/webhooks/voice` checks `X-Webhook-Secret` vs `VOICE_WEBHOOK_SECRET` or `WEBHOOK_SECRET`. |
| **Customer Chat Capability** | `/api/chat/{cid}` relies on the unguessable 128-bit UUIDv4 hex `cid` and returns only conversation state/messages (no `who` hash, no `name`, no `timeline`). |
| **HTML & Transport Hardening** | `/`, `/chat`, and `/chat/{cid}` return `Cache-Control: no-store`. `ui.html` and `chat.html` use zero external CDNs or third-party scripts and escape rendered content (`esc()`). |
| **CSV Injection & PII Redaction** | `/api/ops/export.csv` sanitizes cells via `_csv_safe()` (prefixing leading `=`, `+`, `-`, `@`, `\t`, `\r` or whitespace-prefixed formula starters with `'`), omits `name`/`who`/transcripts, and sends `X-Content-Type-Options: nosniff`. `/api/ops/{cid}` strips `name` and truncates `who` to 8-char `who_ref`. |
| **Non-Persistence of `tms_api_key`** | `tms_api_key` supplied to `POST /api/eval/conversations` is held only in-memory in `main.keys[cid]` (or `TMS_API_KEY` env); it is never stored in SQLite (`conv`, `pending_writes`, `tms_writes`, or `voice_calls`). |

---

## 6. Observability & Evaluation

### Health & Prometheus Telemetry
- **Probes:**
  - `GET /healthz` -> `200 {"status": "ok"}`.
  - `GET /readyz` -> `200 {"status": "ready"}` when `db.ping()` is true and `BRANDS` is non-empty; otherwise `503 {"status": "not_ready", "db": ..., "brands": ...}`.
- **Prometheus (`/metrics`):** Exposes gauges and counters:
  - Conversations: `ndr_conversations_active`, `ndr_conversations_total`, `ndr_conversations_rescued`, `ndr_conversations_rto`, `ndr_conversations_opted_out`, `ndr_conversations_handed_to_ops`.
  - DLQ: `ndr_dlq_writes{status="pending|succeeded|dead_letter"}`.
  - TMS & LLM: `ndr_tms_requests_total`, `ndr_tms_errors_total`, `ndr_tms_rate_limited_total`, `ndr_llm_calls_total`, `ndr_llm_errors_total`, `ndr_llm_cost_inr_total`.
  - Voice: `ndr_voice_calls_queued`, `ndr_voice_calls{status="queued|answered|failed|no_answer"}`.

### Real-Time SSE & Structured Logs
- **SSE `EventBus` (`app/events.py`):** Per-subscriber `asyncio.Queue(maxsize=100)` evicts the oldest frame on overflow so slow ops tabs never stall request handlers. `GET /api/ops/stream` streams `conv_updated`, `dlq_updated`, `voice_updated`, `takeover`, and `opt_out` with 15s `: ping` heartbeats and `Cache-Control: no-cache`, `X-Accel-Buffering: no`. `ui.html` connects via `fetch()` with `Authorization: Bearer` and falls back to 5s polling on disconnect.
- **Structured Logs:** `log_event()` emits single-line JSON (`event`, fields scrubbed by `nlu.scrub_for_log()`).

### Verification Gates (Observed)
- **Automated Test Suite (`pytest -v`):** **43/43 passed** (`30` in `tests/test_adversarial.py`, `4` in `tests/test_api.py`, `9` in `tests/test_core.py`).
- **300-Sample Evaluation (`python -m eval.run`):** **300/300 passed** against `httpx.MockTransport` fake TMS (`LLM calls: 0`, `INR/rescue: 0.000`, i.e., **₹0 LLM cost** on deterministic paths):
  - By action: `address_update` 55/55, `close_politely` 20/20, `no_promise` 17/17, `no_reply` 21/21, `opt_out` 15/15, `prepaid` 31/31, `reattempt` 97/97, `redirect` 18/18, `rto` 26/26.
  - By language: `en` 94/94, `hi` 69/69, `hinglish` 88/88, `ta` 49/49.

---

## 7. Deployment & Swap Boundaries

### Single-Worker Render Docker Pilot Constraints
`Dockerfile` builds a `python:3.12-slim` image running `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}` (single worker). Multi-worker deployment is **unsupported** as-is because the following state is process-local:
1. **Ephemeral SQLite (`DB=ndr.db`):** Must be mounted on a persistent disk in production; otherwise container restarts wipe `conv`, `optout`, `tms_writes`, `pending_writes`, `voice_calls`, and the auto-generated `pii_hash_secret` in `meta`.
2. **In-Memory State:** `main.keys` (per-eval-conversation TMS API keys), `main.locks` (`asyncio.Lock` map), `main.clients` (`httpx.AsyncClient` pool), `main.bus` (`EventBus` subscribers), `tms._windows` (28 rpm rate-limit deques), `tms._pin_cache`, and `nlu.LLM_*` metric counters.

### Clean Swap Paths for Horizontal Scaling

| Component | Current Pilot Implementation | Interface / Boundary | Horizontal Scale Swap Target |
| :--- | :--- | :--- | :--- |
| **Persistence & DLQ** | `SQLiteRepository` (`app/db.py`) | `Repository` (`app/repository.py`) | Postgres (`asyncpg` / SQLAlchemy) using `SELECT ... FOR UPDATE SKIP LOCKED` for `due_pending_writes` and `pg` uniqueness for `idem_key`/`voice_calls`. |
| **Voice Carrier** | `SimulatedVoiceProvider` (`app/voice.py`) | `VoiceProvider` (`app/voice.py`) + `POST /api/webhooks/voice` | Exotel / Twilio / Knowlarity adapter implementing `place_call(*, call_id, conv_id, awb, lang, script_key)` while preserving `ALLOWED_TRANSITIONS`. |
| **Live Event Fan-Out** | In-process `EventBus` (`app/events.py`) | `publish()` / `subscribe()` / `unsubscribe()` | Redis Pub/Sub or NATS backing `GET /api/ops/stream` across workers without modifying `ui.html`. |
| **Rate Limits & Ephemeral Keys** | `tms._windows` + `main.keys` | `TMS._throttle()` + `main.tms_for()` | Redis sliding-window rate limiter + KMS/encrypted store for per-tenant `TMS_API_KEY`. |
