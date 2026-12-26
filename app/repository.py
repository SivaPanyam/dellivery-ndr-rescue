"""Repository protocol decoupling business logic from SQLite persistence."""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Repository(Protocol):
    def ping(self) -> bool: ...

    def phone_hash(self, phone_or_awb: str | None, awb: str) -> str: ...

    def save_conv(self, c: dict) -> None: ...

    def load_conv(self, cid: str) -> dict | None: ...

    def all_convs(self) -> list[dict]: ...

    def has_ndr(self, awb: str, scope: str) -> bool: ...

    def is_opted_out(self, h: str) -> bool: ...

    def add_optout(self, h: str) -> None: ...

    def record_write(
        self,
        idem_key: str,
        conv_id: str,
        awb: str,
        scope: str,
        action: str,
        status: str,
    ) -> None: ...

    def enqueue_pending_write(
        self,
        idem_key: str,
        conv_id: str,
        awb: str,
        scope: str,
        action: str,
        payload: dict,
        last_error: str = "",
        max_attempts: int = 8,
        next_retry_at: float | None = None,
    ) -> bool: ...

    def due_pending_writes(
        self,
        now: float | None = None,
        limit: int = 50,
    ) -> list[dict]: ...

    def get_pending_write(self, write_id: str) -> dict | None: ...

    def list_pending_writes(
        self,
        status: str = "",
        limit: int = 100,
    ) -> list[dict]: ...

    def update_pending_write(
        self,
        write_id: str,
        *,
        status: str,
        attempts: int,
        next_retry_at: float,
        last_error: str = "",
    ) -> None: ...

    def dlq_counts(self) -> dict[str, int]: ...

    def has_unfinished_writes(self, conv_id: str) -> bool: ...

    def queue_voice_call(
        self,
        conv_id: str,
        awb: str,
        lang: str,
        script_key: str = "ndr_no_reply",
    ) -> str | None: ...

    def get_voice_call(self, call_id: str) -> dict | None: ...

    def update_voice_call_status(self, call_id: str, status: str) -> dict | None: ...

    def list_voice_calls(self, limit: int = 200) -> list[dict]: ...

    def voice_call_counts(self) -> dict[str, int]: ...

    def close(self) -> None: ...

    def reset(self, path: str | None = None) -> None: ...
