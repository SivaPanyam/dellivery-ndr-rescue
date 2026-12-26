"""SQLite persistence layer with WAL mode, RLock thread safety, HMAC PII hashing, DLQ, and voice queue."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid

from . import nlu

_PENDING_COLS = (
    "id",
    "idem_key",
    "conv_id",
    "awb",
    "scope",
    "action",
    "payload",
    "attempts",
    "max_attempts",
    "next_retry_at",
    "status",
    "last_error",
    "created_at",
    "updated_at",
)

_VOICE_COLS = (
    "id",
    "conv_id",
    "awb",
    "lang",
    "status",
    "script_key",
    "created_at",
    "updated_at",
)


class Database:
    def __init__(self, path: str | None = None):
        self._lock = threading.RLock()
        self.path = path or os.getenv("DB", "ndr.db")
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            if self.path != ":memory:" and not self.path.startswith("file::memory:"):
                self._conn.execute("PRAGMA journal_mode=WAL;")
            with self._conn:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS conv("
                    "id TEXT PRIMARY KEY, awb TEXT, scope TEXT, doc TEXT NOT NULL)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_conv_awb_scope ON conv(awb, scope)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS optout("
                    "h TEXT PRIMARY KEY, created_at REAL NOT NULL)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS tms_writes("
                    "idem_key TEXT PRIMARY KEY, conv_id TEXT NOT NULL, awb TEXT NOT NULL, "
                    "scope TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS pending_writes("
                    "id TEXT PRIMARY KEY, "
                    "idem_key TEXT UNIQUE NOT NULL, "
                    "conv_id TEXT NOT NULL, "
                    "awb TEXT NOT NULL, "
                    "scope TEXT NOT NULL, "
                    "action TEXT NOT NULL, "
                    "payload TEXT NOT NULL, "
                    "attempts INTEGER NOT NULL DEFAULT 0, "
                    "max_attempts INTEGER NOT NULL DEFAULT 8, "
                    "next_retry_at REAL NOT NULL, "
                    "status TEXT NOT NULL, "
                    "last_error TEXT NOT NULL DEFAULT '', "
                    "created_at REAL NOT NULL, "
                    "updated_at REAL NOT NULL)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pending_writes_status_next "
                    "ON pending_writes(status, next_retry_at)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS voice_calls("
                    "id TEXT PRIMARY KEY, conv_id TEXT UNIQUE NOT NULL, awb TEXT NOT NULL, "
                    "lang TEXT NOT NULL, status TEXT NOT NULL, script_key TEXT NOT NULL, "
                    "created_at REAL NOT NULL, updated_at REAL)"
                )
                cols = {
                    r[1]
                    for r in self._conn.execute("PRAGMA table_info(voice_calls)").fetchall()
                }
                if "updated_at" not in cols:
                    self._conn.execute("ALTER TABLE voice_calls ADD COLUMN updated_at REAL")
                    self._conn.execute(
                        "UPDATE voice_calls SET updated_at = created_at WHERE updated_at IS NULL"
                    )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL)"
                )

    def ping(self) -> bool:
        try:
            with self._lock:
                row = self._conn.execute("SELECT 1").fetchone()
                return bool(row)
        except sqlite3.Error:
            return False

    def _pii_secret(self) -> str:
        env_secret = os.getenv("PII_HASH_SECRET")
        if env_secret:
            return env_secret
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT v FROM meta WHERE k='pii_hash_secret'"
            ).fetchone()
            if row:
                return row[0]
            generated = secrets.token_hex(32)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(k, v) VALUES('pii_hash_secret', ?)",
                (generated,),
            )
            row = self._conn.execute(
                "SELECT v FROM meta WHERE k='pii_hash_secret'"
            ).fetchone()
            return row[0]

    def phone_hash(self, phone_or_awb: str | None, awb: str) -> str:
        digits = re.sub(r"\D", "", str(phone_or_awb or ""))
        ident = digits[-10:] if len(digits) >= 10 else f"awb:{awb}"
        secret = self._pii_secret()
        return hmac.new(secret.encode("utf-8"), ident.encode("utf-8"), hashlib.sha256).hexdigest()

    def save_conv(self, c: dict) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO conv(id, awb, scope, doc) VALUES (?, ?, ?, ?)",
                (c["id"], c.get("awb"), c.get("scope", ""), json.dumps(c)),
            )

    def load_conv(self, cid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT doc FROM conv WHERE id=?", (cid,)).fetchone()
            return json.loads(row[0]) if row else None

    def all_convs(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT doc FROM conv").fetchall()
            return [json.loads(r[0]) for r in rows]

    def has_ndr(self, awb: str, scope: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM conv WHERE awb=? AND scope=? LIMIT 1", (awb, scope)
            ).fetchone()
            return bool(row)

    def is_opted_out(self, h: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM optout WHERE h=? LIMIT 1", (h,)
            ).fetchone()
            return bool(row)

    def add_optout(self, h: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO optout(h, created_at) VALUES (?, ?)",
                (h, time.time()),
            )

    def record_write(
        self,
        idem_key: str,
        conv_id: str,
        awb: str,
        scope: str,
        action: str,
        status: str,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO tms_writes("
                "idem_key, conv_id, awb, scope, action, status, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (idem_key, conv_id, awb, scope, action, status, time.time()),
            )

    @staticmethod
    def _row_to_pending(row: tuple) -> dict:
        d = dict(zip(_PENDING_COLS, row))
        try:
            d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
        except (ValueError, TypeError):
            d["payload"] = {}
        return d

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
    ) -> bool:
        now = time.time()
        retry_at = now if next_retry_at is None else float(next_retry_at)
        scrubbed = nlu.scrub_for_log(last_error) if last_error else ""
        write_id = uuid.uuid4().hex
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO pending_writes("
                "id, idem_key, conv_id, awb, scope, action, payload, "
                "attempts, max_attempts, next_retry_at, status, last_error, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'pending', ?, ?, ?)",
                (
                    write_id,
                    idem_key,
                    conv_id,
                    awb,
                    scope,
                    action,
                    json.dumps(payload or {}),
                    int(max_attempts),
                    retry_at,
                    scrubbed,
                    now,
                    now,
                ),
            )
            return cur.rowcount == 1

    def due_pending_writes(
        self,
        now: float | None = None,
        limit: int = 50,
    ) -> list[dict]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, idem_key, conv_id, awb, scope, action, payload, "
                "attempts, max_attempts, next_retry_at, status, last_error, created_at, updated_at "
                "FROM pending_writes "
                "WHERE status='pending' AND next_retry_at <= ? "
                "ORDER BY next_retry_at ASC, created_at ASC LIMIT ?",
                (ts, int(limit)),
            ).fetchall()
            return [self._row_to_pending(r) for r in rows]

    def get_pending_write(self, write_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, idem_key, conv_id, awb, scope, action, payload, "
                "attempts, max_attempts, next_retry_at, status, last_error, created_at, updated_at "
                "FROM pending_writes WHERE id=?",
                (write_id,),
            ).fetchone()
            return self._row_to_pending(row) if row else None

    def list_pending_writes(
        self,
        status: str = "",
        limit: int = 100,
    ) -> list[dict]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT id, idem_key, conv_id, awb, scope, action, payload, "
                    "attempts, max_attempts, next_retry_at, status, last_error, created_at, updated_at "
                    "FROM pending_writes WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, idem_key, conv_id, awb, scope, action, payload, "
                    "attempts, max_attempts, next_retry_at, status, last_error, created_at, updated_at "
                    "FROM pending_writes ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [self._row_to_pending(r) for r in rows]

    def update_pending_write(
        self,
        write_id: str,
        *,
        status: str,
        attempts: int,
        next_retry_at: float,
        last_error: str = "",
    ) -> None:
        scrubbed = nlu.scrub_for_log(last_error) if last_error else ""
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE pending_writes "
                "SET status=?, attempts=?, next_retry_at=?, last_error=?, updated_at=? "
                "WHERE id=?",
                (status, int(attempts), float(next_retry_at), scrubbed, now, write_id),
            )

    def dlq_counts(self) -> dict[str, int]:
        counts = {"pending": 0, "succeeded": 0, "dead_letter": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) FROM pending_writes GROUP BY status"
            ).fetchall()
            for status, cnt in rows:
                counts[str(status)] = int(cnt)
        return counts

    def has_unfinished_writes(self, conv_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM pending_writes "
                "WHERE conv_id=? AND status IN ('pending', 'dead_letter') LIMIT 1",
                (conv_id,),
            ).fetchone()
            return bool(row)

    def queue_voice_call(
        self,
        conv_id: str,
        awb: str,
        lang: str,
        script_key: str = "ndr_no_reply",
    ) -> str | None:
        call_id = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO voice_calls("
                "id, conv_id, awb, lang, status, script_key, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
                (call_id, conv_id, awb, lang, script_key, now, now),
            )
            return call_id if cur.rowcount == 1 else None

    def get_voice_call(self, call_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, conv_id, awb, lang, status, script_key, created_at, "
                "COALESCE(updated_at, created_at) AS updated_at "
                "FROM voice_calls WHERE id=?",
                (call_id,),
            ).fetchone()
            return dict(zip(_VOICE_COLS, row)) if row else None

    def update_voice_call_status(self, call_id: str, status: str) -> dict | None:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE voice_calls SET status=?, updated_at=? WHERE id=?",
                (status, now, call_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_voice_call(call_id)

    def list_voice_calls(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, conv_id, awb, lang, status, script_key, created_at, "
                "COALESCE(updated_at, created_at) AS updated_at "
                "FROM voice_calls ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(zip(_VOICE_COLS, r)) for r in rows]

    def voice_call_counts(self) -> dict[str, int]:
        counts = {"queued": 0, "answered": 0, "failed": 0, "no_answer": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) FROM voice_calls GROUP BY status"
            ).fetchall()
            for status, cnt in rows:
                counts[str(status)] = int(cnt)
        return counts

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def reset(self, path: str | None = None) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self.path = path or os.getenv("DB", "ndr.db")
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._init_schema()


SQLiteRepository = Database
