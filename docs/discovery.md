# Discovery Note: Dellivery NDR Rescue

**Context & Inputs.** Synthesized from [client_brief.md](pilot_pack/client_brief.md), [kickoff_transcript.md](pilot_pack/kickoff_transcript.md), and 2,000 historical NDR events in `data/ndr_events.jsonl`.

**Users.** Ritu Malhotra (Ops Head, accountable), Fatima and a 40-person NDR desk in Gurugram, Karan (TMS engineering), COD customers, and D2C brands (paying ₹150–200 two-way freight per RTO).

**Baseline.** About 18% of COD shipments fail first attempt. The desk calls from spreadsheets and reaches ~35%, often after couriers mark shipments for return.

**Verified Data (`data/ndr_events.jsonl`, 2,000 NDRs).**
- **Reason codes:** `CUSTOMER_NOT_REACHABLE` 757 (37.9%), `ADDRESS_ISSUE` 462 (23.1%), `FUTURE_DELIVERY_REQUESTED` 270 (13.5%), `CUSTOMER_REFUSED` 266 (13.3%; 130 carry `"not ordered"` in `courier_remark`), `COD_NOT_READY` 245 (12.3%).
- **Attempt split (`attempt_no`):** Attempt 1 = 985 (49.3%), Attempt 2 = 1,015 (50.8%) — half of NDRs are already on attempt 2, making <30 min outreach critical.
- **Language (`preferred_language`):** `hi` 675 (33.8%), `en` 452 (22.6%), `ta` 260 (13.0%), missing/`null` 613 (30.7%, inferred from city/first reply).

**Success Criteria (4 Weeks).** Pilot brand RTO 31% → <24%; re-attempt success >70%; median resolve <2 h; first contact <30 min; cost per rescue <₹10 (keep 10% holdout). Guardrails: wrong-write rate, opt-out rate.

**In Scope.**
- Multi-language chat (`en`, `hinglish`, `hi`, `ta`, `tanglish`) with per-brand `actions`, `languages`, and `tone` (`warm`, `formal`, `concise`) via `config/brands.json`.
- Flows: delivery re-attempt (today to +3 days, no Sunday; `morning`/`afternoon`/`evening`), address + pincode validation (`/v1/pincodes/{pin}`), prepaid switch, and RTO — always confirmed before TMS write.
- One reminder (`REMIND_MIN`), then ops handoff + optional simulated voice fallback queue (`VOICE_FALLBACK=1` → `voice_calls` table, `/api/ops/voice-calls`).
- Ops console (`/`) with token auth, filters, live takeover, metrics (including estimated ₹/rescue), and `STOP` opt-out blocking.

**Out of Scope.** Refunds, discounts, sending payment links directly (TMS sends links), live telephony carrier integration, courier routing.

**Architecture & Trade-Offs.**
- **Local rules first + optional LLM fallback:** Deterministic NLU keeps PII/addresses local (`mask()` scrubs phones, emails/UPI, AWBs, URLs, names), prevents hallucinated promises, and bounds cost well under ₹10/rescue. Weaknesses: unseen phrasing when `ANTHROPIC_API_KEY` is unset.
- **Confirm before write + Idempotency:** Extra turn eliminates premature writes; deterministic SHA-256 `Idempotency-Key` prevents double-booking on retries or lost responses.
- **HMAC-SHA256 opt-out & SQLite WAL:** Customer identifiers are HMAC-hashed (`PII_HASH_SECRET` or persisted `meta` secret) in `optout`, `tms_writes`, and `voice_calls` tables.
- **Polling + header-authenticated webhook:** Polling `/v1/ndr` (18 rpm cap) is the source of truth against dropped webhooks; `POST /api/webhooks/tms` validates `X-Webhook-Secret` via `hmac.compare_digest` (legacy path-secret logs redacted).

**Operational Caveats & Risks.**
- **Single-worker constraint:** Rate-limiter windows, per-conversation asyncio locks, and `keys` map are in-process; run 1 worker with persistent SQLite disk.
- **Sandbox assumptions:** Live TMS payload shapes and WhatsApp template/session fees (`WA_COST_PER_CONV_INR`) must be verified against production credentials.

**Week 1 Rollout & Incident Response.** Start with 1 brand (10–20% NDRs), audit unresolved/taken-over chats and `tms_writes` daily. On a wrong write: *"Shipment X was booked for the wrong slot. Here is the chat, confirmation, and exact write. We corrected it and paused that path. Cause, affected count, and fix date are ___."*
