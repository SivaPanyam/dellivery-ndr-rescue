# Dellivery NDR Rescue Agent

Automated COD Non-Delivery Report (NDR) recovery service with deterministic multi-language NLU (`en`, `hinglish`, `hi`, `ta`, `tanglish`), idempotent TMS write-backs with a persistent Dead-Letter Queue (DLQ), brand policies, voice fallback provider & webhook lifecycle, real-time SSE ops console, and WhatsApp-style customer chat UI.

## Quickstart

```powershell
pip install -r requirements.txt
copy .env.example .env
$env:EVAL_HOOKS="1"; $env:OPS_TOKEN="change-me"
uvicorn app.main:app --port 8000
```

- Ops console: `http://localhost:8000/`
- Customer chat launcher: `http://localhost:8000/chat`
- Customer chat direct link: `http://localhost:8000/chat/<conversation_id>`
- Run tests: `pytest -v`
- Run 300-sample eval: `python -m eval.run`

## Layout

- `app/` — FastAPI app (`main.py`), conversation engine (`agent.py`), rules + optional LLM classifier (`nlu.py`), async TMS client (`tms.py`), SQLite `Repository` (`db.py`, `repository.py`), bounded SSE `EventBus` (`events.py`), `VoiceProvider` (`voice.py`), brand config (`config.py`), ops console (`ui.html`), customer chat (`chat.html`)
- `config/brands.json` — per-brand allowed `actions`, `languages`, `tone` (`warm`/`formal`/`concise`), and `voice_fallback`
- `data/ndr_events.jsonl` — 2,000 historical NDR events
- `docs/` — [discovery.md](docs/discovery.md), [walkthrough.md](docs/walkthrough.md), and `pilot_pack/` (`client_brief.md`, `kickoff_transcript.md`)
- `eval/` — 300-conversation evaluation harness (`run.py`, `sample_conversations.jsonl`)
- `tests/` — core, API, and adversarial test suites (`test_core.py`, `test_api.py`, `test_adversarial.py`)

## Key Endpoints

- **Health & Metrics:** `GET /healthz`, `GET /readyz`, `GET /metrics` (Prometheus text format; `METRICS_PUBLIC=1` or bearer/header auth via `OPS_TOKEN`)
- **Webhooks:** `POST /api/webhooks/tms` (`X-Webhook-Secret`), `POST /api/webhooks/voice` (`X-Webhook-Secret` vs `VOICE_WEBHOOK_SECRET` or `WEBHOOK_SECRET`)
- **Ops API (`Authorization: Bearer <OPS_TOKEN>` or `X-Ops-Token`):** `GET /api/ops`, `GET /api/ops/stream` (SSE), `GET /api/ops/dlq`, `POST /api/ops/dlq/{write_id}/retry`, `GET /api/ops/brands`, `GET /api/ops/export.csv`, `GET /api/ops/voice-calls`, `GET /api/ops/{cid}`, `POST /api/ops/{cid}/takeover`
- **Customer Chat:** `GET /chat`, `GET /chat/{cid}`, `GET /api/chat/{cid}`, `POST /api/chat/{cid}`

## Key Environment Variables

See `.env.example` for all options: `DB`, `TMS_URL`, `TMS_API_KEY`, `POLL`, `EVAL_HOOKS`, `OPS_TOKEN`, `WEBHOOK_SECRET`, `VOICE_WEBHOOK_SECRET`, `PII_HASH_SECRET`, `BRANDS_CONFIG`, `REMIND_MIN`, `VOICE_FALLBACK`, `METRICS_PUBLIC`, `DLQ_BASE_BACKOFF_S`, `DLQ_MAX_BACKOFF_S`, `ANTHROPIC_API_KEY`, `LLM_MODEL`, `INR_PER_LLM_CALL`, `WA_COST_PER_CONV_INR`.

## Operational Notes

- **Single worker only:** Rate-limit windows, per-conversation locks, SSE `EventBus`, and eval-hook TMS keys are held in-process. Mount `DB` on persistent storage in production.
- **Webhooks:** Prefer `POST /api/webhooks/tms` with `X-Webhook-Secret` header; legacy `/api/webhooks/tms/{secret}` is retained with access-log redaction.
- **Eval caveat:** `eval/run.py` tests against a fake TMS without LLM calls and uses the 300 in-sample conversations.
