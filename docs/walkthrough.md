# Dellivery NDR Rescue — FDE Pilot Walkthrough & Runbook

## 1. Incident Role-Play: Wrong-Reschedule Handling (Ritu Malhotra, Ops Head)

> **Scenario:** Brand reports a shipment was booked for the wrong delivery slot after customer chat.
>
> **Response to Ritu:**
> "Ritu, here is the exact audit trail for shipment **AWB `<id>`**:
> 1. **What happened:** On `<timestamp>`, the customer replied `<masked transcript>` and explicitly confirmed `<summary>` before we sent `POST /v1/shipments/<awb>/reattempt` with `Idempotency-Key: <12-char prefix>`. I've pulled the conversation timeline (`GET /api/ops/<cid>`) and `tms_writes` / `pending_writes` rows—there was no duplicate write.
> 2. **Immediate containment:** We've paused the affected NLU/brand path (or shifted the conversation to `human` takeover via `POST /api/ops/<cid>/takeover`), corrected the slot in TMS for the next courier run, and exported the filtered cohort (`GET /api/ops/export.csv`) to check blast radius.
> 3. **Root cause, blast radius & fix date:** The mismatch came from `<exact parser rule / brand config / date ambiguity>`, affecting `<N>` shipments out of `<total>` today. We've added a regression case to `tests/test_adversarial.py`, verified `eval/run.py` stays at `300/300`, and the fix ships `<date>`."

---

## 2. Scoping & Architecture Trade-Offs

| Decision | Chosen Approach | Alternative Rejected | Why This Fits the 5-Day Pilot |
| :--- | :--- | :--- | :--- |
| **NLU & PII Boundary** | Deterministic regex/rule engine first (`app/nlu.py`); optional LLM only classifies single-word intent on `mask()`ed text; addresses never leave process | End-to-end LLM conversation generation | Zero hallucinated refunds/discounts, <₹0.02/rescue cost, strict legal PII compliance |
| **Write Reliability** | Confirm-before-write state machine + deterministic SHA-256 `Idempotency-Key` + SQLite `pending_writes` DLQ with exponential backoff | Fire-and-forget or in-memory retry only | Survives TMS 500s/429s and restarts without double-booking courier runs or losing `STOP` opt-outs |
| **Persistence & Concurrency** | SQLite WAL + `threading.RLock` behind `Repository` protocol (`app/repository.py`) | External Postgres + Redis from day 1 | Zero external infra dependencies; single-worker lock order (`_dlq_lock -> locks[cid]`) prevents deadlocks |
| **Ops Live Updates** | In-process bounded `EventBus` (`app/events.py`) -> SSE (`fetch` + `ReadableStream` + Bearer auth) with 5s polling fallback | WebSockets or query-param token SSE | Works behind standard proxies without leaking `OPS_TOKEN` in URLs/logs |
| **Voice Fallback** | `VoiceProvider` protocol + `SimulatedVoiceProvider` + signed `/api/webhooks/voice` state machine | Hardcoded telephony vendor SDK | Safe pilot simulation with idempotent `call_id` and strict status transitions |

---

## 3. Week-1 Production Metrics & Alerting Thresholds

| Metric (Source) | Pilot Target / Healthy | Warning Threshold | Action Triggered |
| :--- | :--- | :--- | :--- |
| **RTO Rate** (`ndr_conversations_rto / resolved`) | `< 24%` (down from 31% baseline) | `> 26%` over 24h | Audit `CUSTOMER_REFUSED` & `ask_addr` drop-offs per brand |
| **Re-attempt Rescue %** (`rescued / contacted`) | `> 70%` | `< 60%` | Review `open -> human` handoff reasons & brand policies |
| **Median Time to Resolve** (`/api/ops` `median_minutes_to_resolve`) | `< 120 min` (first contact `< 30 min`) | `> 90 min` | Check `POLL=1` interval, TMS throttling, and `REMIND_MIN` |
| **Cost per Rescue** (`total_inr_per_rescue_est`, `ndr_llm_cost_inr_total`) | `< ₹10.00 / rescue` | `> ₹5.00 / rescue` | Inspect `ndr_llm_calls_total` spike; add deterministic rules |
| **DLQ Dead-Letters** (`ndr_dlq_writes{status="dead_letter"}`) | `0` | `>= 1` (especially `opt-out`) | Inspect `GET /api/ops/dlq`, verify `TMS_API_KEY`, trigger `/retry` |
| **TMS Error / 429 Rate** (`ndr_tms_errors_total`, `ndr_tms_rate_limited_total`) | `< 2%` of `ndr_tms_requests_total` | `> 5%` in 5 min | Lower poll RPM ceiling; check TMS sandbox/prod health |
| **Opt-out & Wrong-Write Rate** (`ndr_conversations_opted_out`, audit) | Opt-out `< 3%`, Wrong-write `0` | Opt-out `> 5%` or any wrong write | Pause affected template/brand via `config/brands.json` |

---

## 4. 20-Year Maintainability & Swap Boundaries

Every external dependency sits behind an explicit interface so the pilot can scale horizontally without rewriting domain logic (`app/agent.py`, `app/nlu.py`):

1. **Storage (`app/repository.py` -> `Repository` Protocol):** Swap `SQLiteRepository` (`app/db.py`) for a Postgres/asyncpg implementation once multi-worker deployment is required.
2. **Real-Time Events (`app/events.py` -> `EventBus`):** Swap the in-process `asyncio.Queue` fan-out for Redis Pub/Sub or NATS across workers without changing SSE framing or UI code.
3. **Voice Carrier (`app/voice.py` -> `VoiceProvider` Protocol):** Swap `SimulatedVoiceProvider` for Exotel/Twilio/Knowlarity implementing `place_call(*, call_id, conv_id, awb, lang, script_key)` while keeping `POST /api/webhooks/voice` intact.
4. **TMS Client (`app/tms.py`):** Rate-limit windows (`_windows`) and pincode TTL cache (`_pin_cache`) are isolated inside `TMS`; moving rate limits to Redis preserves exact `write(..., idem_key=...)` semantics.
5. **Security & Compliance Invariants:** Auth is header-only (`Authorization: Bearer` / `X-Ops-Token`, never URL query params), `tms_api_key` is never persisted to SQLite, `nlu.scrub_for_log()` sanitizes all error/log strings, CSV exports neutralize formula injection (`_csv_safe`), and UI templates ship with zero external CDNs.
