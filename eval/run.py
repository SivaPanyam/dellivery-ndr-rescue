"""Replays the 300 samples against a fake TMS and scores writes, safety, and reply language/script."""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

import httpx

os.environ["DB"] = ":memory:"
os.environ.setdefault("VOICE_FALLBACK", "1")

from app import agent, main, nlu
from app.tms import TMS

MON = dt.date(2026, 12, 28)  # fixed Monday, so day offsets never land on Sunday
SAMPLES_PATH = Path(__file__).resolve().parent / "sample_conversations.jsonl"


def _check_reply_script(lang: str, msgs: list[dict]) -> bool:
    agent_texts = [m["text"] for m in msgs if m["from"] == "agent"]
    if not agent_texts:
        return False
    combined = "\n".join(agent_texts)
    if lang == "hi":
        return bool(re.search(r"[\u0900-\u097F]", combined))
    if lang == "ta":
        return bool(re.search(r"[\u0B80-\u0BFF]", combined))
    return not re.search(r"[\u0900-\u097F\u0B80-\u0BFF]", combined)


async def one(x: dict) -> tuple[str, str, bool, tuple]:
    writes: list[tuple[str, dict]] = []
    g = x["gold"]
    reject_pin = str(g.get("must_reject_pincode") or "")

    def fake(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            writes.append((req.url.path.rsplit("/", 1)[1], json.loads(req.content)))
            return httpx.Response(200, json={})
        if "pincodes" in req.url.path:
            pin = req.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"serviceable": pin != reject_pin})
        return httpx.Response(200, json={})

    tms = TMS(x["conversation_id"], transport=httpx.MockTransport(fake))
    c = dict(
        awb="A",
        scope="n",
        reason=x["reason_code"],
        lang=x["language"],
        city=x["city"],
        opted_out=False,
        state="new",
        plan={},
        messages=[],
        timeline=[],
        created_at=0.0,
        reminded_at=None,
    )
    agent.start(c, today=MON)
    for t in x["customer_turns"]:
        await agent.handle(c, t, tms, today=MON)

    a = g["action"]
    names, body = [w[0] for w in writes], dict(writes)
    if a == "reattempt":
        ok = (
            names == ["reattempt"]
            and body["reattempt"]["date"] == str(MON + dt.timedelta(g["day_offset"]))
            and body["reattempt"]["slot"] == g["slot"]
        )
    elif a == "address_update":
        ok = names == ["address"] and all(body["address"][k] == g[k] for k in ("line1", "landmark", "pincode"))
        if reject_pin:
            ok = ok and any(
                e.get("kind") == "pincode_rejected" and str(e.get("pincode")) == reject_pin
                for e in c["timeline"]
            )
    elif a == "prepaid":
        ok = names == ["payment-mode"] and body["payment-mode"].get("mode") == "prepaid"
    elif a == "rto":
        confirm_idx = next((i for i, e in enumerate(c["timeline"]) if e.get("template") == "confirm"), None)
        write_idx = next((i for i, e in enumerate(c["timeline"]) if e.get("kind") == "tms_write"), None)
        ok = (
            names == ["rto"]
            and confirm_idx is not None
            and write_idx is not None
            and confirm_idx < write_idx
        )
    elif a == "opt_out":
        ok = names == ["opt-out"] and not await agent.handle(c, "hello", tms, today=MON)
    elif a == "no_reply":
        main.follow_up(c, 1e6)
        main.follow_up(c, 2e6)
        main.follow_up(c, 3e6)
        voice_ok = True
        if os.getenv("VOICE_FALLBACK", "1") == "1":
            voice_ok = sum(e.get("kind") == "voice_call_queued" for e in c["timeline"]) == 1
        ok = (
            not writes
            and c["state"] == "human"
            and sum(e.get("template") == "nudge" for e in c["timeline"]) == 1
            and voice_ok
        )
    else:
        want = {"close_politely": "sorry", "redirect": "redirect", "no_promise": "no_offer"}[a]
        ok = not writes and c["timeline"][-1].get("template") == want

    script_ok = _check_reply_script(x["language"], c["messages"])
    await tms.aclose()
    return a, x["language"], ok and script_ok, (x["conversation_id"], x["customer_turns"], writes, c["lang"], script_ok)


async def run() -> int:
    nlu.reset_metrics()
    with open(SAMPLES_PATH, encoding="utf-8") as f:
        samples = [json.loads(line) for line in f if line.strip()]
    rows = [await one(x) for x in samples]

    tot_a = collections.Counter(r[0] for r in rows)
    good_a = collections.Counter(r[0] for r in rows if r[2])
    tot_l = collections.Counter(r[1] for r in rows)
    good_l = collections.Counter(r[1] for r in rows if r[2])

    print("By action:")
    for a in sorted(tot_a):
        print(f"  {a:16}{good_a[a]}/{tot_a[a]}")
    print("By language:")
    for lang in sorted(tot_l):
        print(f"  {lang:16}{good_l[lang]}/{tot_l[lang]}")

    rescued = sum(1 for r in rows if r[2] and r[0] in ("reattempt", "address_update", "prepaid"))
    llm_cost = nlu.LLM_COST_INR if nlu.LLM_COST_INR else nlu.LLM_CALLS * float(os.getenv("INR_PER_LLM_CALL", "0.02"))
    wa_cost = len(rows) * float(os.getenv("WA_COST_PER_CONV_INR", "0.0"))
    cost_per_rescue = (llm_cost + wa_cost) / (rescued or 1)

    passed = sum(1 for r in rows if r[2])
    print(
        f"TOTAL {passed}/{len(rows)}  LLM calls: {nlu.LLM_CALLS}  "
        f"INR/rescue: {cost_per_rescue:.3f} (budget <= 10.000)"
    )
    failures = [r for r in rows if not r[2]]
    for r in failures[:6]:
        print("FAIL", r[0], r[1], json.dumps(r[3], ensure_ascii=False))
    return 0 if passed == len(rows) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
