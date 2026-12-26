"""Voice fallback provider abstraction and state machine constants."""
from __future__ import annotations

import json
import logging
from collections import OrderedDict
from typing import Protocol, runtime_checkable

logger = logging.getLogger("ndr.voice")

VOICE_STATUSES = frozenset({"queued", "answered", "failed", "no_answer"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"answered", "failed", "no_answer"}),
    "answered": frozenset(),
    "failed": frozenset(),
    "no_answer": frozenset(),
}


@runtime_checkable
class VoiceProvider(Protocol):
    async def place_call(
        self,
        *,
        call_id: str,
        conv_id: str,
        awb: str,
        lang: str,
        script_key: str,
    ) -> dict: ...


class SimulatedVoiceProvider:
    """Idempotent simulated voice carrier that never accepts or logs PII."""

    def __init__(self, max_cache: int = 1024) -> None:
        self.max_cache = max(1, int(max_cache))
        self._seen: OrderedDict[str, dict] = OrderedDict()

    async def place_call(
        self,
        *,
        call_id: str,
        conv_id: str,
        awb: str,
        lang: str,
        script_key: str,
    ) -> dict:
        if call_id in self._seen:
            self._seen.move_to_end(call_id)
            return dict(self._seen[call_id])

        result = {
            "provider": "simulated",
            "call_id": call_id,
            "conv_id": conv_id,
            "awb": awb,
            "lang": lang,
            "script_key": script_key,
            "status": "queued",
        }
        logger.info(
            json.dumps(
                {
                    "event": "voice_call_placed",
                    "provider": "simulated",
                    "call_id": call_id,
                    "conv_id": conv_id,
                    "awb": awb,
                    "lang": lang,
                    "script_key": script_key,
                },
                ensure_ascii=False,
            )
        )
        if len(self._seen) >= self.max_cache:
            self._seen.popitem(last=False)
        self._seen[call_id] = dict(result)
        return dict(result)
