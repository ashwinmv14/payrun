"""A small versioned key-value store: the platform's agent-state KV, or memory when there is none.

The platform store (`/api/agent-state/kv`, reached with NASIKO_AGENT_TOKEN) lives outside this pod
and outside Catalyst, so what is written there survives the pod being killed and is never rolled
back by a workflow replay. That is why the credit ledger and the per-conversation job record live
here. Every write can carry the version it read (If-Match); a missing key is version 0, so
`put(key, value, if_match=0)` creates a key only if nobody else has.

Without NASIKO_STATE_URL (local runs, tests) a process-wide in-memory store stands in, shared by
every thread so a durable node running in a worker thread sees the same data. For local crash tests
(the process is killed and restarted) set LOCAL_KV_PATH to a SQLite file: it stands in for the
platform store and outlives the process. It is never used on Nasiko.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from collections.abc import Callable
from typing import Any, Protocol

from nasiko_state import NasikoStateClient, NasikoStateConflict


class KvConflict(Exception):
    """The key changed since it was read (If-Match failed)."""


class Kv(Protocol):
    async def get(self, key: str) -> tuple[Any, int] | None:
        """(value, version), or None when the key does not exist."""
        ...

    async def put(self, key: str, value: Any, if_match: int | None = None) -> int:
        """Write and return the new version; KvConflict when `if_match` is stale."""
        ...

    async def aclose(self) -> None: ...


class MemoryKv:
    def __init__(self) -> None:
        self._rows: dict[str, tuple[Any, int]] = {}
        self._lock = threading.Lock()

    async def get(self, key: str) -> tuple[Any, int] | None:
        with self._lock:
            return self._rows.get(key)

    async def put(self, key: str, value: Any, if_match: int | None = None) -> int:
        with self._lock:
            current = self._rows.get(key, (None, 0))[1]
            if if_match is not None and if_match != current:
                raise KvConflict(f"{key}: expected version {if_match}, found {current}")
            self._rows[key] = (value, current + 1)
            return current + 1

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()

    async def aclose(self) -> None:
        pass


class NasikoKv:
    def __init__(self, client: NasikoStateClient) -> None:
        self._client = client

    async def get(self, key: str) -> tuple[Any, int] | None:
        record = await self._client.aget_kv(key)
        return None if record is None else (record.value, record.version)

    async def put(self, key: str, value: Any, if_match: int | None = None) -> int:
        try:
            return (await self._client.aput_kv(key, value, if_match=if_match)).version
        except NasikoStateConflict as e:
            raise KvConflict(str(e)) from e

    async def aclose(self) -> None:
        await self._client.aclose()


class SqliteKv:
    """Local stand-in for the platform store that survives a killed process (LOCAL_KV_PATH)."""

    def __init__(self, path: str) -> None:
        self._path = path
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, ver INTEGER NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=30, isolation_level=None)

    def _get(self, key: str) -> tuple[Any, int] | None:
        with self._connect() as db:
            row = db.execute("SELECT v, ver FROM kv WHERE k = ?", (key,)).fetchone()
        return None if row is None else (json.loads(row[0]), row[1])

    def _put(self, key: str, value: Any, if_match: int | None) -> int:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT ver FROM kv WHERE k = ?", (key,)).fetchone()
            current = row[0] if row else 0
            if if_match is not None and if_match != current:
                db.execute("ROLLBACK")
                raise KvConflict(f"{key}: expected version {if_match}, found {current}")
            db.execute("INSERT OR REPLACE INTO kv (k, v, ver) VALUES (?, ?, ?)",
                       (key, json.dumps(value), current + 1))
            db.execute("COMMIT")
            return current + 1
        finally:
            db.close()

    async def get(self, key: str) -> tuple[Any, int] | None:
        return await asyncio.to_thread(self._get, key)

    async def put(self, key: str, value: Any, if_match: int | None = None) -> int:
        return await asyncio.to_thread(self._put, key, value, if_match)

    async def aclose(self) -> None:
        pass


MAX_UPDATE_ATTEMPTS = 20


async def update(kv: Kv, key: str, change: Callable[[Any], Any], default: Any = None) -> Any:
    """Read-modify-write one key with If-Match, retrying when another writer got there first.
    Returns the value written."""
    for _ in range(MAX_UPDATE_ATTEMPTS):
        row = await kv.get(key)
        value, version = (row[0], row[1]) if row else (default, 0)
        new = change(value)
        try:
            await kv.put(key, new, if_match=version)
            return new
        except KvConflict:
            continue
    raise RuntimeError(f"could not update {key!r} after {MAX_UPDATE_ATTEMPTS} attempts")


async def incr(kv: Kv, key: str) -> int:
    """Add one to a counter (missing = 0) and return the new count."""
    return await update(kv, key, lambda n: (n or 0) + 1, 0)


MEMORY = MemoryKv()


def kv_from_env() -> Kv:
    """A fresh platform-store client (one per event loop); else the local SQLite file named by
    LOCAL_KV_PATH; else the shared memory store."""
    client = NasikoStateClient.from_env()
    if client is not None:
        return NasikoKv(client)
    path = os.environ.get("LOCAL_KV_PATH", "").strip()
    return SqliteKv(path) if path else MEMORY
