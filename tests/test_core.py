import asyncio
import datetime as dt
import email.utils
import time

import httpx
import pytest
from pydantic import ValidationError

from app import agent, main, nlu
from app.config import ALL_ACTIONS, ALL_LANGUAGES, BrandConfig, get_brand_config, load_brands
from app.db import Database
from app.tms import TMS, TMSError, _parse_retry_after, reset_rate_limits


def test_lost_response_and_full_flow():
    applied, lost = {}, []

    def fake(req):
        if req.method == "POST":
            applied.setdefault(req.headers["Idempotency-Key"], req.url.path)
            if not lost:
                lost.append(1)
                raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json={})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0)
        c = dict(
            awb="A1",
            scope="n1",
            reason="CUSTOMER_NOT_REACHABLE",
            lang="en",
            opted_out=False,
            state="new",
            plan={},
            messages=[],
            timeline=[],
        )
        agent.start(c)
        day = "today" if nlu.valid_dates()[0] == dt.datetime.now(nlu.IST).date() else "monday"
        await agent.handle(c, f"deliver {day} evening", tms)
        assert c["state"] == "confirm" and not applied
        await agent.handle(c, "yes", tms)
        await agent.handle(c, "yes", tms)
        assert c["state"] == "done" and len(applied) == 1
        await tms.aclose()

    asyncio.run(run())


def test_safety_and_masking():
    masked = nlu.mask(
        "Ravi Sharma 98765 43210 https://evil.test/x ravi@upi DLVSAMPLE100000",
        ("Ravi Sharma",),
    )
    assert "98765" not in masked
    assert "Ravi" not in masked and "Sharma" not in masked
    assert "evil.test" not in masked
    assert "ravi@upi" not in masked
    assert "DLVSAMPLE100000" not in masked
    assert "[URL]" in masked and "[EMAIL]" in masked and "[AWB]" in masked and "[NUMBER]" in masked

    scrubbed = nlu.scrub_for_log("line1\n\x00" + ("a" * 250))
    assert "\n" not in scrubbed and "\x00" not in scrubbed and len(scrubbed) == 200

    assert asyncio.run(nlu.parse("STOP", "en"))["intent"] == "stop"
    assert asyncio.run(nlu.parse("STOP sending messages", "en"))["intent"] == "stop"
    assert asyncio.run(nlu.parse("You idiots, stop wasting my time", "en"))["intent"] == "abuse"
    assert all(d.weekday() != 6 for d in nlu.valid_dates())

    line, mark, pin = nlu.address("Flat 12, Tower 2, 2026-12-28, Rs 399, near SBI, pin 560038")
    assert pin == "560038" and mark == "SBI" and "Flat 12" in line


def test_tms_retries_http_date_nonjson_and_unkeyed_post():
    reset_rate_limits()
    assert 0.5 <= _parse_retry_after(email.utils.formatdate(time.time() + 1, usegmt=True)) <= 5.0

    # 429 + invalid JSON on GET retries and succeeds
    calls = {"get": 0, "post_unkeyed": 0, "post_keyed": 0}

    def fake(req):
        if req.url.path == "/v1/flaky":
            calls["get"] += 1
            if calls["get"] == 1:
                return httpx.Response(429, headers={"Retry-After": email.utils.formatdate(time.time() + 0.6, usegmt=True)})
            if calls["get"] == 2:
                return httpx.Response(200, content=b"not-json")
            return httpx.Response(200, json={"ok": True})
        if req.url.path == "/v1/unkeyed":
            calls["post_unkeyed"] += 1
            return httpx.Response(500, json={})
        if req.url.path == "/v1/shipments/A1/reattempt":
            calls["post_keyed"] += 1
            if calls["post_keyed"] == 1:
                return httpx.Response(500, json={})
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"detail": "Ravi 9876543210 missing"})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0.0)
        res = await tms.request("GET", "/v1/flaky")
        assert res == {"ok": True} and calls["get"] == 3

        with pytest.raises(TMSError) as exc_unkeyed:
            await tms.request("POST", "/v1/unkeyed", json={})
        assert exc_unkeyed.value.status_code == 500
        assert calls["post_unkeyed"] == 1  # never retried without Idempotency-Key

        res2 = await tms.write("A1", "reattempt", {"date": "2026-12-28"}, "n1")
        assert res2 == {} and calls["post_keyed"] == 2

        with pytest.raises(TMSError) as exc_404:
            await tms.request("GET", "/v1/unknown")
        assert exc_404.value.status_code == 404
        assert "9876543210" not in str(exc_404.value)
        await tms.aclose()

    asyncio.run(run())


def test_tms_pagination_cycles_and_pincode_cache():
    reset_rate_limits()
    seen_reqs = []

    def fake(req):
        seen_reqs.append(str(req.url))
        if req.url.path == "/v1/ndr":
            cur = req.url.params.get("cursor")
            if not cur:
                return httpx.Response(200, json={"data": [{"awb": "A1"}], "next_cursor": "c1"})
            return httpx.Response(200, json={"data": [{"awb": "A2"}], "next_cursor": "c1"})  # cycle!
        if req.url.path == "/v1/pincodes/999999":
            return httpx.Response(404, json={"detail": "not found"})
        if req.url.path == "/v1/pincodes/500000":
            return httpx.Response(500, json={})
        if req.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json={"status": "active", "city": "Bengaluru"})
        return httpx.Response(200, json={})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0.0)
        items = [x async for x in tms.ndrs()]
        assert [x["awb"] for x in items] == ["A1", "A2"]

        p1 = await tms.check_pincode("999999")
        p2 = await tms.check_pincode("999999")
        assert p1 == {"serviceable": False} and p2 == {"serviceable": False}
        assert sum("999999" in u for u in seen_reqs) == 1  # cached 404

        p3 = await tms.check_pincode("560038")
        assert p3["serviceable"] is True

        with pytest.raises(TMSError):
            await tms.check_pincode("500000")
        assert "500000" not in tms._pin_cache  # never cache 5xx
        await tms.aclose()

    asyncio.run(run())


def test_brand_config_and_policy_blocks():
    brands = load_brands()
    assert "Sugar Cosmetics" in brands
    assert brands["Sugar Cosmetics"].tone == "warm"
    assert "prepaid" not in brands["Sugar Cosmetics"].actions
    assert brands["boAt"].tone == "concise"
    assert brands["Mamaearth"].tone == "formal"
    assert get_brand_config(brands, "Unknown").actions == list(ALL_ACTIONS)

    with pytest.raises(ValidationError):
        BrandConfig(actions=["invalid_action"])
    with pytest.raises(ValidationError):
        BrandConfig(languages=["fr"])

    def fake(req):
        return httpx.Response(200, json={})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0.0)
        c = dict(
            awb="A1",
            scope="n1",
            reason="COD_NOT_READY",
            lang="en",
            brand_config=brands["Sugar Cosmetics"].model_dump(),
            opted_out=False,
            state="new",
            plan={},
            messages=[],
            timeline=[],
        )
        out = agent.start(c)
        assert out.startswith("Hi,")
        replies = await agent.handle(c, "Pay via UPI", tms)
        assert c["state"] == "human"
        assert replies == [agent.T["en"]["human"]]
        assert any(e.get("kind") == "brand_policy_blocked" and e.get("action") == "prepaid" for e in c["timeline"])
        await tms.aclose()

    asyncio.run(run())


def test_tanglish_and_localized_summary():
    assert set(agent.T["tanglish"]) == set(agent.T["en"])
    assert all("tanglish" in v for v in agent.WHY.values())

    for lang in ALL_LANGUAGES:
        c = dict(
            lang=lang,
            plan={
                "address": {"line1": "Flat 302", "landmark": "SBI ATM", "pincode": "560038"},
                "date": "2026-12-28",
                "slot": "evening",
            },
        )
        s = agent.summary(c)
        assert "SBI ATM" in s and "560038" in s

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), backoff=0.0)
        c = dict(
            awb="A2",
            scope="n2",
            reason="CUSTOMER_NOT_REACHABLE",
            lang="tanglish",
            opted_out=False,
            state="new",
            plan={},
            messages=[],
            timeline=[],
        )
        out = agent.start(c)
        assert "Vanakkam" in out
        r1 = await agent.handle(c, "naalai maalai anuppunga", tms, today=dt.date(2026, 12, 28))
        assert c["state"] == "confirm" and "maalai" in r1[0]
        await tms.aclose()

    asyncio.run(run())


def test_address_edge_cases_done_closed_and_stop_failure():
    def fake(req):
        if req.method == "POST" and "opt-out" in req.url.path:
            return httpx.Response(500, json={})
        if "pincodes/411021" in req.url.path:
            return httpx.Response(200, json={"serviceable": True, "city": "Pune"})
        return httpx.Response(200, json={})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0.0)
        # Pending address preservation + confirm+bad-pin guard + reject address -> ask_addr
        c = dict(
            awb="A3",
            scope="n3",
            reason="ADDRESS_ISSUE",
            lang="en",
            opted_out=False,
            state="new",
            plan={},
            messages=[],
            timeline=[],
        )
        agent.start(c)
        r1 = await agent.handle(c, "Flat 302, Shanti Apartments, near SBI ATM, pin 41102", tms)
        assert r1 == [agent.T["en"]["bad_pin"]] and c["pending"] == ["Flat 302, Shanti Apartments", "SBI ATM"]
        r2 = await agent.handle(c, "Sorry, 411021 hai", tms)
        assert c["state"] == "confirm" and "Flat 302" in r2[0] and "SBI ATM" in r2[0]
        # While in confirm, sending "yes, change address to ... 41102" must reject bad pin, not commit
        r3 = await agent.handle(c, "yes, change address to Flat 9, New Road, pin 41102", tms)
        assert r3 == [agent.T[c["lang"]]["bad_pin"]] and c["state"] == "ask_addr"
        # Re-valid address then reject in confirm -> returns to ask_addr
        await agent.handle(c, "Flat 9, New Road, near Temple, pin 411021", tms)
        assert c["state"] == "confirm"
        r4 = await agent.handle(c, "no", tms)
        assert c["state"] == "ask_addr" and r4 == [agent.T[c["lang"]]["ask_addr"]]

        # Done guard: chatter doesn't mutate, new action hands to human
        c_done = dict(
            awb="A4",
            scope="n4",
            reason="COD_NOT_READY",
            lang="en",
            opted_out=False,
            state="done",
            plan={"payment-mode": {"mode": "prepaid"}},
            messages=[],
            timeline=[],
        )
        assert await agent.handle(c_done, "thank you", tms) == []
        assert c_done["state"] == "done"
        r_new = await agent.handle(c_done, "deliver tomorrow morning", tms)
        assert c_done["state"] == "human" and r_new == [agent.T["en"]["human"]]

        # Closed guard: abuse closes, never reopens
        c_abuse = dict(
            awb="A5",
            scope="n5",
            reason="CUSTOMER_NOT_REACHABLE",
            lang="en",
            opted_out=False,
            state="open",
            plan={},
            messages=[],
            timeline=[],
        )
        r_ab = await agent.handle(c_abuse, "you are useless", tms)
        assert c_abuse["state"] == "closed" and r_ab == [agent.T["en"]["sorry"]]
        assert await agent.handle(c_abuse, "deliver tomorrow morning", tms) == []
        assert c_abuse["state"] == "closed"

        # STOP on TMS failure still opts out and confirms stopped
        c_stop = dict(
            awb="A6",
            scope="n6",
            reason="CUSTOMER_NOT_REACHABLE",
            lang="en",
            opted_out=False,
            state="open",
            plan={},
            messages=[],
            timeline=[],
        )
        r_st = await agent.handle(c_stop, "STOP", tms)
        assert c_stop["opted_out"] is True and c_stop["state"] == "closed"
        assert c_stop.get("opt_out_sync_pending") is True
        assert r_st == [agent.T["en"]["stopped"]]
        await tms.aclose()

    asyncio.run(run())


def test_db_hmac_optout_and_voice_idempotency():
    database = Database(":memory:")
    h1 = database.phone_hash("+91 98765-43210", "A1")
    h2 = database.phone_hash("9876543210", "A2")
    assert h1 == h2 and len(h1) == 64
    h3 = database.phone_hash("123", "A3")
    assert h3 != h1

    cid1 = database.queue_voice_call("conv1", "A1", "hi")
    cid2 = database.queue_voice_call("conv1", "A1", "hi")
    assert cid1 is not None and cid2 is None
    assert len(database.list_voice_calls()) == 1

    c = dict(
        id="c1",
        awb="A1",
        lang="en",
        opted_out=False,
        state="open",
        messages=[],
        timeline=[],
        created_at=0.0,
        reminded_at=None,
    )
    assert main.follow_up(c, 1e6) is True
    assert main.follow_up(c, 1e6 + 10) is False
    assert main.follow_up(c, 2e6) is True
    assert main.follow_up(c, 3e6) is False
    assert sum(e.get("kind") == "voice_call_queued" for e in c["timeline"]) == 1
    database.close()


def test_tms_nested_error_detail_formatting_and_pii_masking():
    reset_rate_limits()

    def fake(req):
        if req.url.path == "/v1/bad-json":
            return httpx.Response(
                400,
                json={"error": {"code": "BAD_JSON", "message": "Body is not JSON for 9876543210"}},
            )
        if req.url.path == "/v1/only-detail":
            return httpx.Response(
                422,
                json={"error": {"detail": "Invalid email ravi@example.com"}},
            )
        if req.url.path == "/v1/long":
            return httpx.Response(
                400,
                json={"error": {"code": "BAD_JSON", "message": "x" * 200}},
            )
        return httpx.Response(400, json={"error": {"unknown": "ignored"}})

    async def run():
        tms = TMS("k", transport=httpx.MockTransport(fake), backoff=0.0)
        with pytest.raises(TMSError) as exc_bad:
            await tms.request("POST", "/v1/bad-json")
        msg = str(exc_bad.value)
        assert msg == "400 on POST: BAD_JSON: Body is not JSON for [NUMBER]"
        assert "9876543210" not in msg
        assert "{" not in msg and "}" not in msg

        with pytest.raises(TMSError) as exc_detail:
            await tms.request("POST", "/v1/only-detail")
        assert str(exc_detail.value) == "422 on POST: Invalid email [EMAIL]"
        assert "ravi@example.com" not in str(exc_detail.value)

        with pytest.raises(TMSError) as exc_long:
            await tms.request("POST", "/v1/long")
        assert len(str(exc_long.value).split("400 on POST: ", 1)[1]) == 120

        with pytest.raises(TMSError) as exc_unknown:
            await tms.request("POST", "/v1/other")
        assert str(exc_unknown.value) == "400 on POST"
        await tms.aclose()

    asyncio.run(run())
