import logging
import os

import httpx
import pytest
from fastapi.testclient import TestClient

os.environ.update(
    DB=":memory:",
    EVAL_HOOKS="1",
    OPS_TOKEN="test-ops-token",
    WEBHOOK_SECRET="test-wh-secret",
    TMS_API_KEY="test-tms-key",
    VOICE_FALLBACK="1",
)

from app import main, nlu
from app.tms import TMS, reset_rate_limits


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setenv("DB", ":memory:")
    monkeypatch.setenv("EVAL_HOOKS", "1")
    monkeypatch.setenv("OPS_TOKEN", "test-ops-token")
    monkeypatch.setenv("WEBHOOK_SECRET", "test-wh-secret")
    monkeypatch.setenv("TMS_API_KEY", "test-tms-key")
    monkeypatch.setenv("VOICE_FALLBACK", "1")
    main.db.reset(":memory:")
    main.clients.clear()
    main.keys.clear()
    nlu.reset_metrics()
    reset_rate_limits()
    yield


def test_eval_hooks():
    writes = []

    def fake(req):
        if req.method == "POST":
            writes.append(req.url.path)
            return httpx.Response(200, json={})
        if req.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ndr_id": "N1",
                            "awb": "A1",
                            "reason_code": "COD_NOT_READY",
                            "customer": {"name": "Asha Rao", "phone": "9000000000", "preferred_language": None},
                            "address": {"city": "Pune"},
                        }
                    ],
                    "next_page": None,
                },
            )
        return httpx.Response(200, json={"awb": "A1"})

    main.clients["k"] = TMS("k", transport=httpx.MockTransport(fake), backoff=0)
    with TestClient(main.app) as web:
        r = web.post("/api/eval/conversations", json={"awb": "A1", "tms_api_key": "k"}).json()
        url = f"/api/eval/conversations/{r['conversation_id']}/messages"
        assert web.post(url, json={"text": "Send me a UPI link"}).json()["messages"] and not writes
        web.post(url, json={"text": "yes"})
        assert writes == ["/v1/shipments/A1/payment-mode"]
        web.post(url, json={"text": "STOP"})
        assert web.post(url, json={"text": "hello"}).json() == {"messages": []}


def test_eval_hooks_disabled_validation_and_missing_ndr(monkeypatch):
    def fake(req):
        if req.url.path == "/v1/ndr":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404, json={})

    main.clients["k"] = TMS("k", transport=httpx.MockTransport(fake), backoff=0)
    with TestClient(main.app) as web:
        assert web.post("/api/eval/conversations", json={"awb": "", "tms_api_key": "k"}).status_code == 422
        assert web.post("/api/eval/conversations", json={"awb": "MISSING", "tms_api_key": "k"}).status_code == 404
        monkeypatch.setenv("EVAL_HOOKS", "0")
        assert web.post("/api/eval/conversations", json={"awb": "A1", "tms_api_key": "k"}).status_code == 404


def test_webhook_header_dedupe_and_log_redaction():
    def fake(req):
        return httpx.Response(200, json={"awb": "W1"})

    main.clients["test-tms-key"] = TMS("test-tms-key", transport=httpx.MockTransport(fake), backoff=0)
    payload = {
        "ndr_id": "N-WH-1",
        "awb": "W1",
        "brand": "boAt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Meera", "phone": "9988776655", "preferred_language": "en"},
        "address": {"city": "Mumbai"},
    }
    with TestClient(main.app) as web:
        assert web.post("/api/webhooks/tms", json=payload, headers={"X-Webhook-Secret": "wrong"}).status_code == 404
        r1 = web.post("/api/webhooks/tms", json=payload, headers={"X-Webhook-Secret": "test-wh-secret"})
        r2 = web.post("/api/webhooks/tms", json=payload, headers={"X-Webhook-Secret": "test-wh-secret"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert len(main.db.all_convs()) == 1

        # Legacy path webhook still works
        payload2 = {**payload, "ndr_id": "N-WH-2", "awb": "W2"}
        r3 = web.post("/api/webhooks/tms/test-wh-secret", json=payload2)
        assert r3.status_code == 200 and len(main.db.all_convs()) == 2

    filt = main._WebhookRedactFilter()
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "POST", "/api/webhooks/tms/test-wh-secret", "1.1", 200),
        None,
    )
    filt.filter(rec)
    assert "test-wh-secret" not in rec.getMessage() and "[REDACTED]" in rec.getMessage()


def test_ops_filters_takeover_voice_calls_and_no_name_crash():
    def fake(req):
        if req.method == "POST":
            return httpx.Response(200, json={})
        if req.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ndr_id": "N1",
                            "awb": "AWB-BOAT-1",
                            "brand": "boAt",
                            "reason_code": "COD_NOT_READY",
                            "customer": {"phone": "9111122222", "preferred_language": "en"},
                            "address": {"city": "Delhi"},
                        },
                        {
                            "ndr_id": "N2",
                            "awb": "AWB-OPT-2",
                            "brand": "Mamaearth",
                            "reason_code": "CUSTOMER_NOT_REACHABLE",
                            "customer": {"name": "Hidden Name", "phone": "9333344444", "preferred_language": "hi"},
                            "address": {"city": "Jaipur"},
                        },
                    ]
                },
            )
        return httpx.Response(200, json={})

    main.clients["k"] = TMS("k", transport=httpx.MockTransport(fake), backoff=0)
    hdrs = {"x-ops-token": "test-ops-token"}

    with TestClient(main.app) as web:
        assert web.get("/api/ops").status_code == 401
        c1 = web.post("/api/eval/conversations", json={"awb": "AWB-BOAT-1", "tms_api_key": "k"}).json()["conversation_id"]
        c2 = web.post("/api/eval/conversations", json={"awb": "AWB-OPT-2", "tms_api_key": "k"}).json()["conversation_id"]
        main.db.queue_voice_call(c1, "AWB-BOAT-1", "en")

        # Opt out c2 via STOP
        web.post(f"/api/eval/conversations/{c2}/messages", json={"text": "STOP"})

        # Ops list + filters
        d = web.get("/api/ops?brand=boAt&q=BOAT-1", headers=hdrs).json()
        assert len(d["rows"]) == 1 and d["rows"][0]["id"] == c1
        assert "total_inr_per_rescue_est" in d["metrics"]
        assert "median_minutes_to_resolve" in d["metrics"]

        # Detail omits name (even when missing) and replaces who with who_ref
        detail1 = web.get(f"/api/ops/{c1}", headers=hdrs).json()
        assert "name" not in detail1 and "who" not in detail1 and len(detail1["who_ref"]) == 8

        detail2 = web.get(f"/api/ops/{c2}", headers=hdrs).json()
        assert "name" not in detail2 and "who" not in detail2 and "Hidden Name" not in str(detail2)

        # Standalone takeover and message takeover
        t1 = web.post(f"/api/ops/{c1}/takeover", json={}, headers=hdrs).json()
        assert t1 == {"ok": True, "sent": False}
        t2 = web.post(f"/api/ops/{c1}/takeover", json={"text": "Ops here"}, headers=hdrs).json()
        assert t2 == {"ok": True, "sent": True}

        # Opted-out takeover blocks outbound message and keeps closed
        t3 = web.post(f"/api/ops/{c2}/takeover", json={"text": "Please reply"}, headers=hdrs).json()
        assert t3 == {"ok": True, "sent": False, "reason": "opted_out"}
        assert web.get(f"/api/ops/{c2}", headers=hdrs).json()["state"] == "closed"

        # Voice calls route is not shadowed by /api/ops/{cid}
        vc = web.get("/api/ops/voice-calls", headers=hdrs)
        assert vc.status_code == 200 and len(vc.json()["voice_calls"]) == 1
