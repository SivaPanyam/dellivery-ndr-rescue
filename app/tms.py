"""Async TMS HTTP client with bounded throttling, retry safety, pincode cache, and pagination."""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import email.utils
import hashlib
import json
import os
import random
import threading
import time
from collections import OrderedDict

import httpx

from . import nlu

DEFAULT_BASE = "https://d2fx6o52qv8n2b.cloudfront.net"
_SAFE_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
_windows: dict[tuple[str, str], collections.deque[float]] = collections.defaultdict(collections.deque)
_metrics_lock = threading.Lock()
_metrics: dict[str, int] = {"requests": 0, "errors": 0, "rate_limited": 0}


def get_metrics() -> dict[str, int]:
    with _metrics_lock:
        return dict(_metrics)


def reset_metrics() -> None:
    with _metrics_lock:
        _metrics["requests"] = 0
        _metrics["errors"] = 0
        _metrics["rate_limited"] = 0


def _inc_metric(key: str, amount: int = 1) -> None:
    with _metrics_lock:
        _metrics[key] = _metrics.get(key, 0) + amount


def reset_rate_limits() -> None:
    _windows.clear()


def _safe_int(val: object) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_retry_after(value: str | None, default: float = 5.0, cap: float = 65.0) -> float:
    if value is None or not str(value).strip():
        return default
    raw = str(value).strip()
    try:
        delay = float(raw)
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
            if parsed is None:
                return default
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            delay = (parsed - dt.datetime.now(dt.timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return default
    return max(0.5, min(cap, delay))


class TMSError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def is_retryable_error(err: TMSError) -> bool:
    return err.status_code is None or err.status_code == 429 or err.status_code >= 500


class TMS:
    def __init__(
        self,
        key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        rpm: int = 28,
        backoff: float = 0.5,
        base_url: str | None = None,
        pin_cache_ttl: float = 3600.0,
    ):
        self.base_url = (base_url or os.getenv("TMS_URL", DEFAULT_BASE)).rstrip("/")
        self.key = key
        self.rpm = rpm
        self.backoff = backoff
        self.pin_cache_ttl = pin_cache_ttl
        self._pin_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self.http = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=10,
            headers={"Authorization": f"Bearer {key}"},
        )

    async def _throttle(self, limit: int) -> None:
        key = (self.base_url, self.key)
        while True:
            now = time.monotonic()
            if len(_windows) > 32:
                stale = [
                    k for k, dq in list(_windows.items())
                    if k != key and (not dq or now - dq[-1] > 60)
                ]
                for k in stale:
                    _windows.pop(k, None)
            w = _windows[key]
            while w and now - w[0] > 60:
                w.popleft()
            if len(w) < limit:
                w.append(now)
                return
            await asyncio.sleep(max(0.05, 60 - (now - w[0]) + 0.05))

    @staticmethod
    def idempotency_key(awb: str, scope: str, action: str, body: dict) -> str:
        raw = json.dumps([awb, scope, action, body], sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _extract_error_detail(r: httpx.Response) -> str:
        if not r.content:
            return ""
        try:
            data = r.json()
        except (ValueError, json.JSONDecodeError):
            return ""
        if not isinstance(data, dict):
            return ""
        detail = data.get("detail") or data.get("error") or data.get("message") or data.get("code") or ""
        if isinstance(detail, dict):
            code = detail.get("code")
            msg = detail.get("message") or detail.get("detail") or detail.get("error")
            if code and msg:
                detail = f"{code}: {msg}"
            elif msg or code:
                detail = str(msg or code)
            else:
                detail = ""
        if not detail:
            return ""
        return nlu.mask(str(detail))[:120]

    async def request(
        self,
        method: str,
        path: str,
        limit: int | None = None,
        max_attempts: int | None = None,
        **kw,
    ) -> dict | list:
        headers = kw.get("headers") or {}
        retryable = method.upper() in _SAFE_METHODS or any(
            k.lower() == "idempotency-key" for k in headers
        )
        attempts = (
            max(1, int(max_attempts))
            if max_attempts is not None
            else (6 if retryable else 1)
        )
        err: object = None
        last_status: int | None = None
        for i in range(attempts):
            await self._throttle(limit or self.rpm)
            wait = min(20.0, self.backoff * (2 ** i) * (1 + random.random()))
            _inc_metric("requests")
            try:
                r = await self.http.request(method, path, **kw)
                last_status = r.status_code
                if r.status_code < 400:
                    if not r.content:
                        return {}
                    try:
                        return r.json()
                    except (ValueError, json.JSONDecodeError):
                        _inc_metric("errors")
                        err = "invalid_json"
                        if i + 1 >= attempts:
                            raise TMSError(
                                f"invalid JSON on {method} {path}",
                                status_code=r.status_code,
                            )
                elif r.status_code == 429:
                    _inc_metric("rate_limited")
                    _inc_metric("errors")
                    wait = _parse_retry_after(r.headers.get("Retry-After"))
                    err = 429
                elif r.status_code < 500:
                    _inc_metric("errors")
                    detail = self._extract_error_detail(r)
                    msg = f"{r.status_code} on {method}" + (f": {detail}" if detail else "")
                    raise TMSError(msg, status_code=r.status_code)
                else:
                    _inc_metric("errors")
                    err = r.status_code
            except httpx.TransportError as e:
                _inc_metric("errors")
                err = type(e).__name__
                last_status = None
            if i + 1 < attempts:
                await asyncio.sleep(wait)
        raise TMSError(f"gave up: {err}", status_code=last_status)

    async def write(
        self,
        awb: str,
        action: str,
        body: dict,
        scope: str,
        idem_key: str | None = None,
        max_attempts: int | None = None,
    ) -> dict | list:
        """Key is derived from intent, so every retry or replay sends the same one."""
        key = idem_key or self.idempotency_key(awb, scope, action, body)
        return await self.request(
            "POST",
            f"/v1/shipments/{awb}/{action}",
            max_attempts=max_attempts,
            json=body,
            headers={"Idempotency-Key": key},
        )

    def _put_pin_cache(self, pin: str, val: dict) -> None:
        if len(self._pin_cache) >= 2048 and pin not in self._pin_cache:
            self._pin_cache.popitem(last=False)
        self._pin_cache[pin] = (time.monotonic(), dict(val))
        self._pin_cache.move_to_end(pin)

    async def check_pincode(self, pin: str) -> dict:
        cached = self._pin_cache.get(pin)
        if cached is not None:
            ts, val = cached
            if time.monotonic() - ts < self.pin_cache_ttl:
                self._pin_cache.move_to_end(pin)
                return dict(val)
            del self._pin_cache[pin]
        try:
            raw = await self.request("GET", f"/v1/pincodes/{pin}")
        except TMSError as e:
            if e.status_code in (400, 404, 422):
                res = {"serviceable": False}
                self._put_pin_cache(pin, res)
                return dict(res)
            raise
        data = raw if isinstance(raw, dict) else {}
        if "serviceable" in data and data["serviceable"] is not None:
            ok = bool(data["serviceable"])
        elif "is_serviceable" in data and data["is_serviceable"] is not None:
            ok = bool(data["is_serviceable"])
        elif "deliverable" in data and data["deliverable"] is not None:
            ok = bool(data["deliverable"])
        elif str(data.get("status", "")).lower() in ("unserviceable", "blocked", "inactive"):
            ok = False
        else:
            ok = True
        res = {**data, "serviceable": ok}
        self._put_pin_cache(pin, res)
        return dict(res)

    async def ndrs(self, limit: int | None = None, max_pages: int = 200, **params):
        page: int | str = 1
        cursor: str | None = None
        seen_tokens: set[tuple[str, str]] = set()
        per_page = int(params.get("per_page", 50))
        for _ in range(max_pages):
            query = {**params, "per_page": per_page}
            if cursor is not None:
                query["cursor"] = cursor
            else:
                query["page"] = page
            d = await self.request("GET", "/v1/ndr", params=query, limit=limit)
            if isinstance(d, list):
                for x in d:
                    yield x
                return
            if not isinstance(d, dict):
                return
            items = next(
                (d[k] for k in ("data", "items", "events", "ndr", "results") if isinstance(d.get(k), list)),
                [d] if d.get("awb") else [],
            )
            for x in items:
                yield x
            next_cur = d.get("next_cursor") if d.get("next_cursor") is not None else d.get("cursor")
            next_page = d.get("next_page")
            has_more = d.get("has_more")
            total_pages_int = _safe_int(d.get("total_pages"))
            total_int = _safe_int(d.get("total"))
            if next_cur:
                token = ("cursor", str(next_cur))
                if token in seen_tokens:
                    return
                seen_tokens.add(token)
                cursor = str(next_cur)
            elif next_page:
                token = ("page", str(next_page))
                if token in seen_tokens or next_page == page:
                    return
                seen_tokens.add(token)
                page = next_page
                cursor = None
            elif has_more is True or (
                isinstance(page, int)
                and (
                    (total_pages_int is not None and page < total_pages_int)
                    or (total_int is not None and page * per_page < total_int and bool(items))
                )
            ):
                if not isinstance(page, int):
                    return
                nxt = page + 1
                token = ("page", str(nxt))
                if token in seen_tokens:
                    return
                seen_tokens.add(token)
                page = nxt
                cursor = None
            else:
                return

    async def aclose(self) -> None:
        await self.http.aclose()
