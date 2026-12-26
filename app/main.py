"""FastAPI service for NDR recovery, TMS polling/webhooks, DLQ retries, SSE stream, and ops/chat UIs."""
from __future__ import annotations

import asyncio
import collections
import csv
import hmac
import io
import json
import logging
import os
import re
import statistics
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import agent, nlu, tms as tms_mod
from .config import BrandConfig, get_brand_config, load_brands
from .db import Database
from .events import EventBus
from .repository import Repository
from .tms import TMS, TMSError, is_retryable_error
from .voice import ALLOWED_TRANSITIONS, SimulatedVoiceProvider, VoiceProvider

logger = logging.getLogger("ndr.main")
_APP_DIR = Path(__file__).resolve().parent
_UI_PATH = _APP_DIR / "ui.html"
_CHAT_PATH = _APP_DIR / "chat.html"
_WEBHOOK_SECRET_RE = re.compile(r"/api/webhooks/tms/[^/\s?\"]+")


class _WebhookRedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _WEBHOOK_SECRET_RE.sub("/api/webhooks/tms/[REDACTED]", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _WEBHOOK_SECRET_RE.sub("/api/webhooks/tms/[REDACTED]", a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: _WEBHOOK_SECRET_RE.sub("/api/webhooks/tms/[REDACTED]", v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


logging.getLogger("uvicorn.access").addFilter(_WebhookRedactFilter())


def log_event(event_name: str, **fields) -> None:
    payload = {"event": event_name}
    for k, v in fields.items():
        payload[k] = nlu.scrub_for_log(v) if isinstance(v, str) else v
    logger.info(json.dumps(payload, ensure_ascii=False))


class EvalStartRequest(BaseModel):
    awb: str = Field(..., min_length=1)
    tms_api_key: str = Field(..., min_length=1)


class MessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)


class TakeoverRequest(BaseModel):
    text: str | None = Field(default=None, max_length=2000)


class VoiceWebhookRequest(BaseModel):
    call_id: str = Field(..., min_length=1)
    status: Literal["queued", "answered", "failed", "no_answer"]


db: Repository = Database()
bus = EventBus()
voice_provider: VoiceProvider = SimulatedVoiceProvider()
BRANDS = load_brands()
CITY_LANG = {
    "Chennai": "ta",
    "Coimbatore": "ta",
    "Delhi": "hinglish",
    "Lucknow": "hinglish",
    "Patna": "hinglish",
    "Jaipur": "hinglish",
}
locks: dict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)
clients: dict[str, TMS] = {}
keys: dict[str, str] = {}
_ingest_lock = asyncio.Lock()
_dlq_lock = asyncio.Lock()


def client(key: str) -> TMS:
    if key not in clients:
        clients[key] = TMS(key)
    return clients[key]


def load(cid: str) -> dict:
    c = db.load_conv(cid)
    if not c:
        raise HTTPException(404)
    return c


def tms_for(c: dict) -> TMS:
    key = keys.get(c["id"]) or os.getenv("TMS_API_KEY")
    if not key:
        raise HTTPException(409, "no TMS key for this conversation")
    return client(key)


def _extract_token(authorization: str = "", x_ops_token: str = "") -> str:
    auth = authorization.strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return x_ops_token.strip()


def _secret_eq(a: str, b: str) -> bool:
    return bool(a and b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _csv_safe(value: object) -> str:
    s = str("" if value is None else value)
    if not s:
        return ""
    if s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + s
    return s


def _public_dlq_row(row: dict) -> dict:
    return {
        k: row.get(k)
        for k in (
            "id",
            "idem_key",
            "conv_id",
            "awb",
            "scope",
            "action",
            "attempts",
            "max_attempts",
            "next_retry_at",
            "status",
            "last_error",
            "created_at",
            "updated_at",
        )
    }


def _backoff_delay(attempts: int) -> float:
    base = float(os.getenv("DLQ_BASE_BACKOFF_S", "10"))
    cap = float(os.getenv("DLQ_MAX_BACKOFF_S", "3600"))
    exp = max(0, int(attempts) - 1)
    return min(cap, base * (2 ** exp))


def _filter_convs(
    cs: list[dict],
    *,
    state: str = "",
    reason: str = "",
    lang: str = "",
    brand: str = "",
    q: str = "",
) -> list[dict]:
    return [
        c
        for c in cs
        if (not state or c["state"] == state)
        and (not reason or reason.lower() in c["reason"].lower())
        and (not lang or c["lang"] == lang)
        and (not brand or brand.lower() in str(c.get("brand", "")).lower())
        and (not q or q.lower() in c["awb"].lower())
    ]


def _llm_cost_inr() -> float:
    if nlu.LLM_COST_INR:
        return float(nlu.LLM_COST_INR)
    return float(nlu.LLM_CALLS) * float(os.getenv("INR_PER_LLM_CALL", "0.02"))


async def create(awb: str, key: str, n: dict | None = None, fresh: bool = True) -> dict:
    if n is None:
        async for x in client(key).ndrs(awb=awb):
            if x.get("awb") == awb and x.get("status") in (None, "open"):
                n = x
                break
    if not n:
        raise HTTPException(404, "no NDR for awb")

    s: dict = {}
    if fresh:
        try:
            res = await client(key).request("GET", f"/v1/shipments/{awb}")
            s = res.get("shipment", res) if isinstance(res, dict) else {}
        except TMSError as e:
            if e.status_code != 404:
                raise
            s = {}

    who, addr = n.get("customer") or {}, n.get("address") or {}
    brand_name = n.get("brand")
    brand_cfg = get_brand_config(BRANDS, brand_name)
    brand_dict = brand_cfg.model_dump()

    raw_lang = str(who.get("preferred_language") or CITY_LANG.get(addr.get("city"), "en")).lower()
    lang = {"hindi": "hi", "tamil": "ta", "english": "en"}.get(raw_lang, raw_lang)
    if lang not in agent.T:
        lang = "en"
    allowed_langs = brand_dict.get("languages") or list(agent.T)
    if lang not in allowed_langs:
        lang = allowed_langs[0] if allowed_langs[0] in agent.T else "en"

    h = db.phone_hash(who.get("phone"), awb)
    opted = bool(n.get("opted_out")) or bool(s.get("opted_out")) or db.is_opted_out(h)

    c = {
        "id": uuid.uuid4().hex,
        "awb": awb,
        "scope": str(n.get("ndr_id", "")),
        "brand": brand_name or "",
        "brand_config": brand_dict,
        "reason": str(n.get("reason_code", "")),
        "remark": str(n.get("courier_remark", "")),
        "city": addr.get("city", ""),
        "lang": lang,
        "name": who.get("name"),
        "who": h,
        "state": "new",
        "plan": {},
        "messages": [],
        "timeline": [],
        "opted_out": opted,
        "outcome": None,
        "created_at": time.time(),
        "resolved_at": None,
        "reminded_at": None,
    }
    agent.event(c, "ndr", reason=c["reason"])
    keys[c["id"]] = key
    if not c["opted_out"]:
        agent.start(c)
    db.save_conv(c)
    bus.publish(
        "conv_updated",
        {"conv_id": c["id"], "awb": awb, "brand": c["brand"], "state": c["state"]},
    )
    log_event(
        "conv_created",
        cid=c["id"],
        awb=awb,
        brand=c["brand"],
        reason=c["reason"],
        opted_out=c["opted_out"],
    )
    return c


async def reply(cid: str, text: str) -> list[str]:
    load(cid)
    async with locks[cid]:
        c = load(cid)

        def on_write(idem_key: str, action: str, status: str) -> None:
            db.record_write(idem_key, c["id"], c["awb"], c["scope"], action, status)

        def on_write_error(idem_key: str, action: str, payload: dict, err: TMSError) -> None:
            db.enqueue_pending_write(
                idem_key,
                c["id"],
                c["awb"],
                c["scope"],
                action,
                payload,
                last_error=str(err),
            )
            bus.publish(
                "dlq_updated",
                {"conv_id": c["id"], "awb": c["awb"], "action": action, "status": "pending"},
            )

        tms_client = None if (c["opted_out"] or c["state"] in ("human", "closed")) else tms_for(c)
        out = await agent.handle(
            c,
            text,
            tms_client,
            on_write=on_write,
            on_write_error=on_write_error,
        )
        if c["opted_out"]:
            db.add_optout(c["who"])
        db.save_conv(c)
        bus.publish(
            "conv_updated",
            {"conv_id": c["id"], "awb": c["awb"], "brand": c.get("brand", ""), "state": c["state"]},
        )
        if c["opted_out"]:
            bus.publish("opt_out", {"conv_id": c["id"], "awb": c["awb"], "brand": c.get("brand", "")})
        return out


async def process_pending_writes(
    *,
    now: float | None = None,
    limit: int = 50,
    force_id: str | None = None,
) -> dict:
    summary = {"processed": 0, "succeeded": 0, "retried": 0, "dead_letter": 0, "deferred": 0}
    async with _dlq_lock:
        ts = time.time() if now is None else float(now)
        if force_id is not None:
            item = db.get_pending_write(force_id)
            rows = [item] if item else []
        else:
            rows = db.due_pending_writes(now=ts, limit=limit)

        for row in rows:
            if force_id is not None and row["status"] == "succeeded":
                continue
            summary["processed"] += 1
            conv_id = row["conv_id"]
            key = keys.get(conv_id) or os.getenv("TMS_API_KEY")
            if not key:
                next_at = ts + _backoff_delay(max(1, row["attempts"] + 1))
                db.update_pending_write(
                    row["id"],
                    status=row["status"],
                    attempts=row["attempts"],
                    next_retry_at=next_at,
                    last_error="missing TMS_API_KEY",
                )
                summary["deferred"] += 1
                continue

            attempts = row["attempts"] + 1
            try:
                await client(key).write(
                    row["awb"],
                    row["action"],
                    row["payload"],
                    row["scope"],
                    idem_key=row["idem_key"],
                    max_attempts=1,
                )
                db.update_pending_write(
                    row["id"],
                    status="succeeded",
                    attempts=attempts,
                    next_retry_at=ts,
                    last_error="",
                )
                db.record_write(
                    row["idem_key"],
                    conv_id,
                    row["awb"],
                    row["scope"],
                    row["action"],
                    "ok",
                )
                async with locks[conv_id]:
                    c = db.load_conv(conv_id)
                    if c:
                        if row["action"] == "opt-out":
                            c.pop("opt_out_sync_pending", None)
                        agent.event(
                            c,
                            "tms_write",
                            action=row["action"],
                            idem_key=row["idem_key"][:12],
                            source="dlq_retry",
                        )
                        if (
                            row["action"] != "opt-out"
                            and c.get("state") == "human"
                            and not db.has_unfinished_writes(conv_id)
                        ):
                            c["state"] = "done"
                            c["outcome"] = agent.summary(c)
                            c["resolved_at"] = time.time()
                        db.save_conv(c)
                summary["succeeded"] += 1
                bus.publish(
                    "dlq_updated",
                    {
                        "write_id": row["id"],
                        "conv_id": conv_id,
                        "awb": row["awb"],
                        "action": row["action"],
                        "status": "succeeded",
                    },
                )
                bus.publish("conv_updated", {"conv_id": conv_id, "awb": row["awb"]})
            except TMSError as e:
                err_msg = nlu.scrub_for_log(str(e))
                if not is_retryable_error(e) or attempts >= row["max_attempts"]:
                    new_status = "dead_letter"
                    next_at = ts
                    summary["dead_letter"] += 1
                else:
                    new_status = "pending"
                    next_at = ts + _backoff_delay(attempts)
                    summary["retried"] += 1
                db.update_pending_write(
                    row["id"],
                    status=new_status,
                    attempts=attempts,
                    next_retry_at=next_at,
                    last_error=err_msg,
                )
                async with locks[conv_id]:
                    c = db.load_conv(conv_id)
                    if c:
                        agent.event(
                            c,
                            "dlq_retry_failed",
                            action=row["action"],
                            status=new_status,
                            error=err_msg,
                        )
                        db.save_conv(c)
                bus.publish(
                    "dlq_updated",
                    {
                        "write_id": row["id"],
                        "conv_id": conv_id,
                        "awb": row["awb"],
                        "action": row["action"],
                        "status": new_status,
                    },
                )
    return summary


def follow_up(c: dict, now: float) -> bool:
    """One reminder, then hand to ops (and optionally queue simulated voice call). Returns True if mutated."""
    wait = 60 * float(os.getenv("REMIND_MIN", "30"))
    if c["opted_out"] or c["state"] not in ("open", "ask_addr") or any(m["from"] == "customer" for m in c["messages"]):
        return False
    if not c.get("reminded_at"):
        if now - c["created_at"] > wait:
            agent.say(c, "nudge")
            c["reminded_at"] = now
            return True
        return False
    if now - c["reminded_at"] > wait:
        c["state"] = "human"
        agent.event(c, "handed_to_ops")
        brand_vf = (c.get("brand_config") or {}).get("voice_fallback")
        voice_enabled = brand_vf if brand_vf is not None else (os.getenv("VOICE_FALLBACK", "1") == "1")
        if voice_enabled and not any(e.get("kind") == "voice_call_queued" for e in c["timeline"]):
            agent.event(c, "voice_call_queued", lang=c["lang"], script_key="ndr_no_reply")
        return True
    return False


async def poll(key: str) -> None:
    # 18 rpm ceiling leaves headroom for live chats; the NDR list already has all we need.
    async for n in client(key).ndrs(status="open", limit=18):
        awb = n.get("awb")
        if not awb:
            continue
        scope = str(n.get("ndr_id", ""))
        async with _ingest_lock:
            if not db.has_ndr(awb, scope):
                await create(awb, key, n, fresh=False)


async def background() -> None:
    last = 0.0
    while True:
        try:
            key = os.getenv("TMS_API_KEY")
            if key and os.getenv("POLL") == "1" and time.time() - last > 300:
                try:
                    await poll(key)
                    last = time.time()
                except Exception as e:
                    log_event("poll_error", err=type(e).__name__, detail=str(e))
            await process_pending_writes()
            for row in db.all_convs():
                voice_info: tuple[str, str, str, str] | None = None
                mutated = False
                conv_state = row.get("state", "")
                async with locks[row["id"]]:
                    c = db.load_conv(row["id"])
                    if not c:
                        continue
                    if follow_up(c, time.time()):
                        mutated = True
                        conv_state = c["state"]
                        if any(e.get("kind") == "voice_call_queued" for e in c["timeline"]):
                            call_id = db.queue_voice_call(c["id"], c["awb"], c["lang"])
                            if call_id:
                                voice_info = (call_id, c["id"], c["awb"], c["lang"])
                        db.save_conv(c)
                if voice_info is not None:
                    v_id, v_cid, v_awb, v_lang = voice_info
                    try:
                        await voice_provider.place_call(
                            call_id=v_id,
                            conv_id=v_cid,
                            awb=v_awb,
                            lang=v_lang,
                            script_key="ndr_no_reply",
                        )
                        bus.publish(
                            "voice_updated",
                            {"call_id": v_id, "conv_id": v_cid, "awb": v_awb, "status": "queued"},
                        )
                    except Exception as e:
                        log_event(
                            "voice_call_error",
                            call_id=v_id,
                            conv_id=v_cid,
                            awb=v_awb,
                            err=type(e).__name__,
                            detail=str(e),
                        )
                if mutated:
                    bus.publish(
                        "conv_updated",
                        {"conv_id": row["id"], "awb": row.get("awb", ""), "state": conv_state},
                    )
        except Exception as e:
            log_event("background_error", err=type(e).__name__, detail=str(e))
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_):
    if not db.ping():
        db.reset(db.path)
    t = asyncio.create_task(background())
    try:
        yield
    finally:
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        bus.clear()
        for c in list(clients.values()):
            await c.aclose()
        clients.clear()
        db.close()


app = FastAPI(lifespan=lifespan)


def hooks() -> None:
    if os.getenv("EVAL_HOOKS") != "1":
        raise HTTPException(404)


def ops(authorization: str = Header(""), x_ops_token: str = Header("")) -> None:
    expected = os.getenv("OPS_TOKEN", "")
    token = _extract_token(authorization, x_ops_token)
    if not _secret_eq(token, expected):
        raise HTTPException(401)


def metrics_auth(authorization: str = Header(""), x_ops_token: str = Header("")) -> None:
    if os.getenv("METRICS_PUBLIC") == "1":
        return
    expected = os.getenv("OPS_TOKEN", "")
    token = _extract_token(authorization, x_ops_token)
    if not _secret_eq(token, expected):
        raise HTTPException(401)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    db_ok = db.ping()
    brands_ok = bool(BRANDS)
    if db_ok and brands_ok:
        return {"status": "ready"}
    return JSONResponse(
        status_code=503,
        content={"status": "not_ready", "db": db_ok, "brands": brands_ok},
    )


@app.get("/metrics", dependencies=[Depends(metrics_auth)])
def prometheus_metrics():
    cs = db.all_convs()
    total = len(cs)
    active = sum(1 for c in cs if not c.get("opted_out") and c.get("state") not in ("done", "closed"))
    done = [c for c in cs if c.get("resolved_at")]
    rescued = sum(1 for c in done if "rto" not in (c.get("plan") or {}))
    rto_cnt = sum(1 for c in done if "rto" in (c.get("plan") or {}))
    opted_cnt = sum(1 for c in cs if c.get("opted_out"))
    handed_cnt = sum(1 for c in cs if c.get("state") == "human")
    dlq = db.dlq_counts()
    voice_counts = db.voice_call_counts()
    tms_stats = tms_mod.get_metrics()
    llm_cost = _llm_cost_inr()

    lines = [
        "# TYPE ndr_conversations_active gauge",
        f"ndr_conversations_active {active}",
        "# TYPE ndr_conversations_total gauge",
        f"ndr_conversations_total {total}",
        "# TYPE ndr_conversations_rescued gauge",
        f"ndr_conversations_rescued {rescued}",
        "# TYPE ndr_conversations_rto gauge",
        f"ndr_conversations_rto {rto_cnt}",
        "# TYPE ndr_conversations_opted_out gauge",
        f"ndr_conversations_opted_out {opted_cnt}",
        "# TYPE ndr_conversations_handed_to_ops gauge",
        f"ndr_conversations_handed_to_ops {handed_cnt}",
        "# TYPE ndr_dlq_writes gauge",
    ]
    for status in ("pending", "succeeded", "dead_letter"):
        lines.append(f'ndr_dlq_writes{{status="{status}"}} {dlq.get(status, 0)}')
    lines.extend(
        [
            "# TYPE ndr_tms_requests_total counter",
            f'ndr_tms_requests_total {tms_stats.get("requests", 0)}',
            "# TYPE ndr_tms_errors_total counter",
            f'ndr_tms_errors_total {tms_stats.get("errors", 0)}',
            "# TYPE ndr_tms_rate_limited_total counter",
            f'ndr_tms_rate_limited_total {tms_stats.get("rate_limited", 0)}',
            "# TYPE ndr_llm_calls_total counter",
            f"ndr_llm_calls_total {nlu.LLM_CALLS}",
            "# TYPE ndr_llm_errors_total counter",
            f"ndr_llm_errors_total {nlu.LLM_ERRORS}",
            "# TYPE ndr_llm_cost_inr_total counter",
            f"ndr_llm_cost_inr_total {llm_cost:.6f}",
            "# TYPE ndr_voice_calls_queued gauge",
            f'ndr_voice_calls_queued {voice_counts.get("queued", 0)}',
            "# TYPE ndr_voice_calls gauge",
        ]
    )
    for status in ("queued", "answered", "failed", "no_answer"):
        lines.append(f'ndr_voice_calls{{status="{status}"}} {voice_counts.get(status, 0)}')

    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.post("/api/eval/conversations", dependencies=[Depends(hooks)])
async def eval_start(b: EvalStartRequest):
    try:
        c = await create(b.awb, b.tms_api_key)
    except TMSError as e:
        raise HTTPException(502, nlu.scrub_for_log(str(e)) or "TMS unavailable")
    return {"conversation_id": c["id"], "messages": [{"text": m["text"]} for m in c["messages"]]}


@app.post("/api/eval/conversations/{cid}/messages", dependencies=[Depends(hooks)])
async def eval_msg(cid: str, b: MessageRequest):
    return {"messages": [{"text": t} for t in await reply(cid, b.text)]}


# Customer chat: the unguessable conversation id is the capability.
@app.get("/api/chat/{cid}")
def chat_get(cid: str):
    c = load(cid)
    return {
        "id": c["id"],
        "awb": c["awb"],
        "brand": c.get("brand", ""),
        "lang": c["lang"],
        "state": c["state"],
        "opted_out": c["opted_out"],
        "messages": c["messages"],
    }


@app.post("/api/chat/{cid}")
async def chat_post(cid: str, b: MessageRequest):
    load(cid)
    return {"replies": await reply(cid, b.text)}


async def _ingest_webhook(secret: str, b: dict) -> dict:
    key = os.getenv("TMS_API_KEY")
    expected = os.getenv("WEBHOOK_SECRET", "")
    if not key or not _secret_eq(secret, expected):
        raise HTTPException(404)
    if not isinstance(b, dict):
        raise HTTPException(400, "invalid payload")
    if "data" in b and b.get("data") is not None:
        n = b.get("data")
    elif "ndr" in b and b.get("ndr") is not None:
        n = b.get("ndr")
    else:
        n = b
    if not isinstance(n, dict):
        raise HTTPException(400, "invalid payload")
    awb = n.get("awb")
    if not awb:
        raise HTTPException(400, "missing awb")
    scope = str(n.get("ndr_id", ""))
    async with _ingest_lock:
        if not db.has_ndr(awb, scope):
            await create(awb, key, n)
    return {"ok": True}


@app.post("/api/webhooks/tms")
async def webhook_header(x_webhook_secret: str = Header(""), b: dict = Body(...)):
    return await _ingest_webhook(x_webhook_secret, b)


@app.post("/api/webhooks/tms/{secret}")
async def webhook_path(secret: str, b: dict = Body(...)):
    return await _ingest_webhook(secret, b)


@app.post("/api/webhooks/voice")
async def webhook_voice(
    b: VoiceWebhookRequest,
    x_webhook_secret: str = Header(""),
):
    expected = os.getenv("VOICE_WEBHOOK_SECRET") or os.getenv("WEBHOOK_SECRET") or ""
    if not _secret_eq(x_webhook_secret, expected):
        raise HTTPException(404)

    vc = db.get_voice_call(b.call_id)
    if not vc:
        raise HTTPException(404, "voice call not found")

    if vc["status"] == b.status:
        return {"ok": True, "changed": False, "voice_call": vc}

    allowed_next = ALLOWED_TRANSITIONS.get(vc["status"], frozenset())
    if b.status not in allowed_next:
        raise HTTPException(409, f"invalid status transition: {vc['status']} -> {b.status}")

    updated = db.update_voice_call_status(b.call_id, b.status)
    async with locks[vc["conv_id"]]:
        c = db.load_conv(vc["conv_id"])
        if c:
            agent.event(c, "voice_call_status", call_id=b.call_id, status=b.status)
            db.save_conv(c)

    bus.publish(
        "voice_updated",
        {
            "call_id": b.call_id,
            "conv_id": vc["conv_id"],
            "awb": vc["awb"],
            "status": b.status,
        },
    )
    bus.publish("conv_updated", {"conv_id": vc["conv_id"], "awb": vc["awb"]})
    return {"ok": True, "changed": True, "voice_call": updated}


@app.get("/api/ops", dependencies=[Depends(ops)])
def ops_list(state: str = "", reason: str = "", lang: str = "", brand: str = "", q: str = ""):
    cs = db.all_convs()
    contacted = [c for c in cs if not c["opted_out"] or c["messages"]]
    done = [c for c in cs if c["resolved_at"]]
    rescued = [c for c in done if "rto" not in c["plan"]]
    rto_cnt = sum(1 for c in done if "rto" in c["plan"])
    handed_cnt = sum(1 for c in cs if c["state"] == "human")
    opted_cnt = sum(1 for c in cs if c["opted_out"])
    voice_cnt = sum(
        1 for c in cs if any(e.get("kind") == "voice_call_queued" for e in c.get("timeline", []))
    )

    n = len(contacted) or 1
    rescue_denom = len(rescued) or 1
    llm_cost = _llm_cost_inr()
    llm_inr_per_rescue = round(llm_cost / rescue_denom, 3)
    wa_inr_per_rescue_est = round(
        len(contacted) * float(os.getenv("WA_COST_PER_CONV_INR", "0.0")) / rescue_denom,
        3,
    )
    total_inr_per_rescue_est = round(llm_inr_per_rescue + wa_inr_per_rescue_est, 3)

    durations_min = [(c["resolved_at"] - c["created_at"]) / 60 for c in done]
    avg_min = round(sum(durations_min) / (len(done) or 1), 1)
    median_min = round(statistics.median(durations_min), 1) if done else 0.0

    filtered = _filter_convs(cs, state=state, reason=reason, lang=lang, brand=brand, q=q)
    rows = [
        {k: c.get(k) for k in ("id", "awb", "brand", "reason", "lang", "state", "outcome")}
        for c in filtered
    ]

    return {
        "metrics": {
            "contacted": len(contacted),
            "resolved": len(done),
            "rescued": len(rescued),
            "rto": rto_cnt,
            "handed_to_ops": handed_cnt,
            "opted_out": opted_cnt,
            "voice_queued": voice_cnt,
            "rescued_pct": round(100 * len(rescued) / n, 1),
            "avg_minutes_to_resolve": avg_min,
            "median_minutes_to_resolve": median_min,
            "llm_calls": nlu.LLM_CALLS,
            "llm_errors": nlu.LLM_ERRORS,
            "llm_inr_per_rescue": llm_inr_per_rescue,
            "wa_inr_per_rescue_est": wa_inr_per_rescue_est,
            "total_inr_per_rescue_est": total_inr_per_rescue_est,
        },
        "rows": rows,
    }


@app.get("/api/ops/stream", dependencies=[Depends(ops)])
async def ops_stream(request: Request):
    q = bus.subscribe()

    async def gen():
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield (
                        f"event: {frame['event']}\n"
                        f"data: {json.dumps(frame['data'], ensure_ascii=False)}\n\n"
                    )
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/ops/dlq", dependencies=[Depends(ops)])
def ops_dlq(status: str = "", limit: int = 100):
    if status and status not in ("pending", "succeeded", "dead_letter"):
        raise HTTPException(422, "invalid status filter")
    clamped = max(1, min(500, int(limit)))
    items = [_public_dlq_row(r) for r in db.list_pending_writes(status=status, limit=clamped)]
    return {"items": items, "counts": db.dlq_counts()}


@app.post("/api/ops/dlq/{write_id}/retry", dependencies=[Depends(ops)])
async def ops_dlq_retry(write_id: str):
    item = db.get_pending_write(write_id)
    if not item:
        raise HTTPException(404, "pending write not found")
    key = keys.get(item["conv_id"]) or os.getenv("TMS_API_KEY")
    if not key:
        raise HTTPException(409, "no TMS key for this conversation")
    summary = await process_pending_writes(force_id=write_id)
    updated = db.get_pending_write(write_id)
    return {
        "ok": bool(updated and updated["status"] == "succeeded"),
        "item": _public_dlq_row(updated) if updated else None,
        "summary": summary,
    }


@app.get("/api/ops/brands", dependencies=[Depends(ops)])
def ops_brands():
    return {
        "brands": {k: BRANDS[k].model_dump() for k in sorted(BRANDS)},
        "default": BrandConfig().model_dump(),
    }


@app.get("/api/ops/export.csv", dependencies=[Depends(ops)])
def ops_export_csv(state: str = "", reason: str = "", lang: str = "", brand: str = "", q: str = ""):
    filtered = _filter_convs(
        db.all_convs(),
        state=state,
        reason=reason,
        lang=lang,
        brand=brand,
        q=q,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["id", "awb", "brand", "reason", "lang", "state", "opted_out", "outcome", "created_at", "resolved_at"]
    )
    for c in filtered:
        writer.writerow(
            [
                _csv_safe(c.get("id", "")),
                _csv_safe(c.get("awb", "")),
                _csv_safe(c.get("brand", "")),
                _csv_safe(c.get("reason", "")),
                _csv_safe(c.get("lang", "")),
                _csv_safe(c.get("state", "")),
                _csv_safe(c.get("opted_out", False)),
                _csv_safe(c.get("outcome", "")),
                _csv_safe(c.get("created_at", "")),
                _csv_safe(c.get("resolved_at", "")),
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="ndr_conversations.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/ops/voice-calls", dependencies=[Depends(ops)])
def ops_voice_calls():
    return {"voice_calls": db.list_voice_calls(), "counts": db.voice_call_counts()}


@app.get("/api/ops/{cid}", dependencies=[Depends(ops)])
def ops_one(cid: str):
    c = load(cid)
    c.pop("name", None)
    who = c.pop("who", "")
    c["who_ref"] = str(who)[:8]
    return c


@app.post("/api/ops/{cid}/takeover", dependencies=[Depends(ops)])
async def takeover(cid: str, body: TakeoverRequest = Body(default_factory=TakeoverRequest)):
    load(cid)
    clean_text = (body.text or "").strip()
    async with locks[cid]:
        c = load(cid)
        if c["opted_out"]:
            if c["state"] != "closed":
                c["state"] = "closed"
                db.save_conv(c)
                bus.publish("conv_updated", {"conv_id": c["id"], "awb": c["awb"], "state": c["state"]})
            return {"ok": True, "sent": False, "reason": "opted_out"}
        if c["state"] in ("done", "closed"):
            return {"ok": True, "sent": False, "reason": c["state"]}
        c["state"] = "human"
        agent.event(c, "takeover")
        sent = False
        if clean_text:
            c["messages"].append({"from": "ops", "text": clean_text, "at": time.time()})
            agent.event(c, "ops_message")
            sent = True
        db.save_conv(c)
    bus.publish("takeover", {"conv_id": c["id"], "awb": c["awb"], "state": c["state"], "sent": sent})
    bus.publish("conv_updated", {"conv_id": c["id"], "awb": c["awb"], "state": c["state"]})
    return {"ok": True, "sent": sent}


@app.get("/chat", response_class=HTMLResponse)
def chat_launcher():
    return HTMLResponse(
        content=_CHAT_PATH.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/chat/{cid}", response_class=HTMLResponse)
def chat_page(cid: str):
    return HTMLResponse(
        content=_CHAT_PATH.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/", response_class=HTMLResponse)
def page():
    return HTMLResponse(
        content=_UI_PATH.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )
