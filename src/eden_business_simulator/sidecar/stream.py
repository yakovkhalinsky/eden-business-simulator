"""The eden-mcp sidecar's GET stream (streaming scope 4.3).

Same shape as Aleph's watch stream, deliberately: a held-open
``GET /mcp`` with ``Accept: text/event-stream``. On open, one
snapshot frame per subscribed business (the full BusinessDigest —
the sidecar *can* snapshot cheaply, closing the bootstrap
asymmetry Aleph's all-runs stream has). After that, only
invalidations: ``notifications/eden/digest_changed`` frames from
the storage tail, coalesced there, never the events themselves.

Resume semantics are snapshot semantics: a reconnecting client
sends ``Last-Event-ID`` (or ``since``) and still gets a fresh
snapshot per business. Digests are snapshots, never deltas, so
resync correctness never depends on replaying missed
notifications; the cursor is carried for observability and for
the SSE ``id:`` contract, not for replay.

Backpressure, ported from Aleph's ``mcp-stream.js`` with the
same numbers, because Eden's frames are smaller than Aleph's
(a digest_changed frame is ~150 bytes; a snapshot digest a few
KB), so Aleph's caps are strictly more permissive than Eden
needs and the tested semantics carry over unchanged:

- one notification is always written whole, however large;
  frames go out in 16 KB slices (Python strings slice on code
  points, so a slice boundary can never split a character —
  the surrogate-pair care in the JS writer is not needed here)
- a stream closes only for a reader falling behind: more than
  ``MAX_PENDING`` (32) frames waiting behind the one being
  written, more than ``MAX_BUFFER`` (64 KB) unwritten behind
  it, or a socket write that does not drain within
  ``DRAIN_SECONDS`` (10 s)
- keepalive comment every 15 s (never queued behind frames;
  it is written only when the queue is empty)
- stream lifetime cap 1 h; expiry is routine, not an error

Concurrency: one thread per stream (the HTTP handler) is the
only writer to its socket; the tail thread and POST handlers
only enqueue. All queue state sits behind the session's
condition lock, so a slow or dead client can never block the
tail loop or another stream.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable

from eden_business_simulator.sidecar.tail import TailWatcher

SNAPSHOT_METHOD = "notifications/eden/snapshot"
CHANGED_METHOD = "notifications/eden/digest_changed"

# Mirrors of Aleph's mcp-stream.js constants (see module docstring).
MAX_PENDING = 32
MAX_BUFFER_BYTES = 64 * 1024
CHUNK_BYTES = 16 * 1024
DRAIN_SECONDS = 10.0
KEEPALIVE_SECONDS = 15.0
LIFETIME_SECONDS = 3600.0
MAX_STREAMS = 8


def format_frame(seq: int | None, method: str, params: dict[str, Any]) -> str:
    """One SSE frame: optional ``id:`` (the business's seq) + data."""
    payload = {"jsonrpc": "2.0", "method": method, "params": params}
    id_line = f"id: {seq}\n" if seq is not None and seq >= 0 else ""
    return f"{id_line}data: {json.dumps(payload, default=str)}\n\n"


@dataclass
class _Frame:
    text: str
    offset: int = 0


class StreamSession:
    """One client's stream: a FIFO of frames plus its close state.

    The handler thread owns writing; everyone else enqueues.
    ``enqueue`` returns False once the session is closed.
    """

    def __init__(
        self,
        business_ids: Iterable[str],
        *,
        max_pending: int = MAX_PENDING,
        max_buffer_bytes: int = MAX_BUFFER_BYTES,
    ) -> None:
        self.business_ids = tuple(business_ids)
        self.max_pending = max_pending
        self.max_buffer_bytes = max_buffer_bytes
        self.created = time.monotonic()
        self._queue: deque[_Frame] = deque()
        self._queued_bytes = 0
        self._cond = threading.Condition()
        self.closed = False
        self.close_reason: str | None = None

    # -- producer side -------------------------------------------------

    def enqueue(self, text: str) -> bool:
        with self._cond:
            if self.closed:
                return False
            if self._queue:
                head = self._queue[0]
                behind = self._queued_bytes - (len(head.text) - head.offset)
                if (
                    len(self._queue) - 1 >= self.max_pending
                    or behind > self.max_buffer_bytes
                ):
                    self._close_locked("falling_behind")
                    return False
            self._queue.append(_Frame(text))
            self._queued_bytes += len(text)
            self._cond.notify()
            return True

    def close(self, reason: str) -> None:
        with self._cond:
            self._close_locked(reason)

    def _close_locked(self, reason: str) -> None:
        if not self.closed:
            self.closed = True
            self.close_reason = reason
            self._cond.notify_all()

    # -- consumer (handler thread) side --------------------------------

    def wait_for_frame(self, timeout: float) -> bool:
        """True if a frame is waiting (or the session closed)."""
        with self._cond:
            if not self._queue and not self.closed:
                self._cond.wait(timeout)
            return bool(self._queue) or self.closed

    def head_frame(self) -> _Frame | None:
        with self._cond:
            return self._queue[0] if self._queue else None

    def finish_frame(self, frame: _Frame) -> None:
        with self._cond:
            if self._queue and self._queue[0] is frame:
                self._queue.popleft()
                self._queued_bytes -= len(frame.text)

    def has_pending(self) -> bool:
        with self._cond:
            return bool(self._queue)

    def expired(self, lifetime_seconds: float) -> bool:
        return time.monotonic() - self.created > lifetime_seconds


class StreamRegistry:
    """The open sessions, capped. Broadcasts fan out from here."""

    def __init__(self, max_streams: int = MAX_STREAMS) -> None:
        self.max_streams = max_streams
        self._sessions: set[StreamSession] = set()
        self._lock = threading.Lock()

    def register(self, session: StreamSession) -> bool:
        with self._lock:
            if len(self._sessions) >= self.max_streams:
                return False
            self._sessions.add(session)
            return True

    def deregister(self, session: StreamSession) -> None:
        with self._lock:
            self._sessions.discard(session)

    def broadcast(self, business_id: str, frame_text: str) -> None:
        with self._lock:
            targets = [
                s for s in self._sessions if business_id in s.business_ids
            ]
        for session in targets:
            session.enqueue(frame_text)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._sessions)


class StreamHub:
    """Wires the tail to the registry; owns the watcher thread."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar
        config = sidecar.config
        self.registry = StreamRegistry(config.stream_max_streams)
        self.watcher = TailWatcher(config, self._on_change)
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        self.watcher.start()

    def stop(self) -> None:
        with self._lock:
            self._started = False
        self.watcher.stop()
        # Wake every pump so handlers exit and deregister.
        with self.registry._lock:
            sessions = list(self.registry._sessions)
        for session in sessions:
            session.close("hub_stopped")

    def _on_change(
        self, business_id: str, seq: int, reasons: tuple[str, ...]
    ) -> None:
        params: dict[str, Any] = {"businessId": business_id, "seq": seq}
        if reasons:
            params["reasons"] = list(reasons)
        self.registry.broadcast(
            business_id, format_frame(seq, CHANGED_METHOD, params)
        )

    def open_stream(self, business_ids: list[str]) -> StreamSession | None:
        """Register a session and queue its snapshot frames.

        Registration happens *before* the snapshots are built, and
        the snapshots are queued first, so a change broadcast in
        between lands behind them in the FIFO — a subscriber can
        never see digest_changed for a state older than its
        snapshot without the snapshot arriving first.
        """
        self.start()
        # Catch the tail up synchronously before snapshotting:
        # baselines are set (or pending changes broadcast to the
        # streams that already exist) here, so anything that lands
        # after this session's snapshot is seen by the tail as an
        # advance from the baselined head — never absorbed into a
        # baseline set after the fact.
        self.watcher.poll_all()
        config = self.sidecar.config
        session = StreamSession(
            business_ids,
            max_pending=config.stream_max_pending,
            max_buffer_bytes=config.stream_max_buffer_bytes,
        )
        if not self.registry.register(session):
            return None
        try:
            for business_id in business_ids:
                digest = self.sidecar.get_business_digest(business_id)
                session.enqueue(
                    format_frame(
                        digest["seq"],
                        SNAPSHOT_METHOD,
                        {"businessId": business_id, "digest": digest},
                    )
                )
        except Exception:
            self.registry.deregister(session)
            session.close("snapshot_failed")
            raise
        return session
