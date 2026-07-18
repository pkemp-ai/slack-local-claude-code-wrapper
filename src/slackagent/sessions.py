"""
Conversation registry: Slack thread → engine session id, persisted as JSON.

Every Slack conversation (a DM, or a thread in a channel) maps to one entry.
An entry means "this conversation is mine" (the bot answers plain replies in
that thread); its session_id — possibly None right after `!new` or before the
first turn finishes — is the opaque id the engine resumes from (the Claude
SDK's session id, or the native engine's transcript id). Persisting the
mapping means a bot restart keeps every conversation's memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path

log = logging.getLogger("slackagent")

# Conversations idle longer than this are dropped at startup so the registry
# doesn't grow forever (the SDK session is long gone by then anyway).
MAX_IDLE_SECONDS = 60 * 86_400  # 60 days


def session_key(channel: str, thread_ts: str | None) -> str:
    """One session per DM channel; one per thread everywhere else."""
    return f"{channel}:{thread_ts}" if thread_ts else channel


class SessionStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._data: dict[str, dict] = {}
        self._write_lock = asyncio.Lock()

    def load(self) -> None:
        """Read the file once at startup, dropping malformed and long-idle
        entries. Corrupt/missing file ⇒ start empty."""
        cutoff = time.time() - MAX_IDLE_SECONDS
        try:
            raw = json.loads(self._path.read_text())
            if isinstance(raw, dict):
                self._data = {
                    k: v for k, v in raw.items()
                    if isinstance(v, dict)
                    and isinstance(v.get("session_id"), (str, type(None)))
                    and isinstance(v.get("updated"), (int, float))
                    and v["updated"] >= cutoff
                }
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            self._data = {}

    def get(self, key: str) -> str | None:
        """The engine session id to resume, if any."""
        entry = self._data.get(key)
        return entry.get("session_id") if entry else None

    def owns(self, key: str) -> bool:
        """Whether this conversation belongs to the bot (it answers plain
        thread replies there, even before/without a stored session id)."""
        return key in self._data

    async def touch(self, key: str) -> None:
        """Claim a conversation (no-op if already known)."""
        if key not in self._data:
            self._data[key] = {"session_id": None, "updated": int(time.time())}
            await self._flush()

    async def set(self, key: str, session_id: str) -> None:
        self._data[key] = {"session_id": session_id, "updated": int(time.time())}
        await self._flush()

    async def clear(self, key: str) -> bool:
        """Forget a conversation's memory but KEEP ownership, so the bot still
        answers in the thread. Returns whether there was a session to forget."""
        entry = self._data.get(key)
        existed = bool(entry and entry.get("session_id"))
        if entry:
            entry["session_id"] = None
            entry["updated"] = int(time.time())
            await self._flush()
        return existed

    async def remove(self, key: str) -> bool:
        """Drop a conversation entirely (memory AND ownership) — the bot stops
        answering plain replies in that thread. Returns whether it existed."""
        existed = self._data.pop(key, None) is not None
        if existed:
            await self._flush()
        return existed

    def __len__(self) -> int:
        return len(self._data)

    async def _flush(self) -> None:
        """Persist to disk. Never raises: the in-memory store is authoritative
        for this process — a full disk must not eat an already-paid-for turn."""
        async with self._write_lock:
            try:
                data = json.dumps(self._data, indent=1)
                # Atomic replace so a crash mid-write can't corrupt the store.
                self._path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w") as fh:
                        fh.write(data)
                    os.replace(tmp, self._path)
                except OSError:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError:
                log.warning(
                    "could not persist sessions to %s — continuing from memory "
                    "(mappings will be lost on restart)", self._path, exc_info=True,
                )
