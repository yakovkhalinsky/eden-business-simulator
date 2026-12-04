"""The eden-mcp sidecar's storage tail (streaming scope 4.2(a)).

One watcher thread per sidecar polls each configured business's
storage: ``latest_sequence()``; if the head advanced,
``read_from(from_sequence=last+1)`` and the new records are
classified. It *is* polling — inside one process, on one box, at
250 ms, over an indexed integer compare — and that is the point:
it replaces N consumers x network polls with one local check, and
it works for any already-running daemon with zero reconfiguration.

Classification, from the tailed records themselves:

- ``period_summary`` event recorded  -> material
- ``action_applied`` / ``action_rejected`` audit event -> material
  (a stored command resolving lands in the stream as exactly one
  of these, via the daemon's normal action pipeline)
- checkpoint sequence advanced (read alongside the tail from the
  storage checkpoint record — checkpoints are not events) ->
  material
- ``daemonAlive`` flipped (the digest's freshness inference,
  tracked here so a daemon stopping is itself an invalidation —
  the head does not advance when a daemon dies) -> material
- anything else (a plain head advance) -> coalesced: at most one
  notification per business per coalesce window

Material changes are emitted immediately, never coalesced away:
they are the boundaries a watcher actually waits on. The watcher
never builds digests and never writes storage; it emits
``(business_id, seq, reasons)`` to its callback, and the stream
hub turns that into ``notifications/eden/digest_changed`` frames.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from eden_business_simulator.sidecar.registry import BusinessEntry, SidecarConfig
from eden_business_simulator.storage import load_storage_adapter

REASON_PERIOD_SUMMARY = "period_summary"
REASON_COMMAND_RESOLVED = "command_resolved"
REASON_CHECKPOINT = "checkpoint"
REASON_DAEMON_ALIVE = "daemon_alive"

_COMMAND_EVENT_TYPES = ("action_applied", "action_rejected")

OnChange = Callable[[str, int, tuple[str, ...]], None]


def classify_event_types(event_types: Any) -> set[str]:
    """Material reasons carried by a batch of new event types."""
    reasons: set[str] = set()
    for event_type in event_types:
        if event_type == "period_summary":
            reasons.add(REASON_PERIOD_SUMMARY)
        elif event_type in _COMMAND_EVENT_TYPES:
            reasons.add(REASON_COMMAND_RESOLVED)
    return reasons


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


@dataclass
class _Tail:
    entry: BusinessEntry
    adapter: Any = None
    last_seq: int | None = None
    last_checkpoint_seq: int | None = None
    last_stored_at: datetime | None = None
    alive: bool | None = None
    pending_seq: int | None = None
    last_plain_emit: float = 0.0
    error: str | None = None


@dataclass
class TailWatcher:
    """Polls every configured business; calls on_change per notice.

    ``poll_all`` is the unit of work (one tick); ``run`` is the
    thread loop around it. Tests drive ``poll_all`` directly with
    injected clocks.
    """

    config: SidecarConfig
    on_change: OnChange
    _tails: dict[str, _Tail] = field(default_factory=dict, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._tails = {
            business_id: _Tail(entry)
            for business_id, entry in self.config.businesses.items()
        }

    # -- lifecycle ---------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="eden-mcp-tail", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        for tail in self._tails.values():
            if tail.adapter is not None:
                try:
                    tail.adapter.close()
                except Exception:
                    pass
                tail.adapter = None

    def _run(self) -> None:
        while not self._stop.wait(self.config.tail_interval_seconds):
            self.poll_all()

    # -- the tick ----------------------------------------------------

    def poll_all(
        self, *, mono: float | None = None, now: datetime | None = None
    ) -> None:
        mono = time.monotonic() if mono is None else mono
        now = datetime.now(timezone.utc) if now is None else now
        for tail in self._tails.values():
            try:
                self._poll_one(tail, mono=mono, now=now)
            except Exception as exc:  # one business must not kill the tail
                tail.error = f"{type(exc).__name__}: {exc}"

    def _adapter(self, tail: _Tail):
        if tail.adapter is None:
            tail.adapter = load_storage_adapter(
                "sqlite", tail.entry.db_path, tail.entry.stream_id
            )
        return tail.adapter

    def _poll_one(self, tail: _Tail, *, mono: float, now: datetime) -> None:
        entry = tail.entry
        if not os.path.exists(entry.db_path):
            return  # not created yet; an empty digest, not an error
        adapter = self._adapter(tail)
        head = adapter.latest_sequence()

        if tail.last_seq is None:
            # First sight: baseline only. The snapshot a subscriber
            # gets on open already carries this state; emitting here
            # would double-report it to existing streams on a
            # sidecar restart.
            tail.last_seq = head
            tail.last_checkpoint_seq = self._checkpoint_seq(adapter)
            record = self._newest_record(adapter, head)
            tail.last_stored_at = (
                _as_utc(record.stored_at) if record is not None else None
            )
            tail.alive = self._alive(tail, now)
            return

        reasons: set[str] = set()
        advanced = head > tail.last_seq
        if advanced:
            records = list(adapter.read_from(from_sequence=tail.last_seq + 1))
            if records:
                reasons |= classify_event_types(
                    record.envelope.event_type for record in records
                )
                tail.last_stored_at = _as_utc(records[-1].stored_at)
                seen = records[-1].envelope.sequence
                tail.last_seq = seen if isinstance(seen, int) else head
            else:
                tail.last_seq = head

        checkpoint_seq = self._checkpoint_seq(adapter)
        if checkpoint_seq is not None:
            if (
                tail.last_checkpoint_seq is not None
                and checkpoint_seq > tail.last_checkpoint_seq
            ):
                reasons.add(REASON_CHECKPOINT)
            tail.last_checkpoint_seq = checkpoint_seq

        alive = self._alive(tail, now)
        if tail.alive is not None and alive != tail.alive:
            reasons.add(REASON_DAEMON_ALIVE)
        tail.alive = alive

        if reasons:
            # Material: emit now, at the newest seq, and drop any
            # coalesced plain notice — this frame already carries
            # a seq at or past it.
            tail.pending_seq = None
            tail.last_plain_emit = mono
            self.on_change(entry.business_id, tail.last_seq, tuple(sorted(reasons)))
        elif advanced:
            if mono - tail.last_plain_emit >= self.config.coalesce_seconds:
                tail.last_plain_emit = mono
                tail.pending_seq = None
                self.on_change(entry.business_id, tail.last_seq, ())
            else:
                tail.pending_seq = tail.last_seq
        elif tail.pending_seq is not None and (
            mono - tail.last_plain_emit >= self.config.coalesce_seconds
        ):
            pending = tail.pending_seq
            tail.pending_seq = None
            tail.last_plain_emit = mono
            self.on_change(entry.business_id, pending, ())

    # -- helpers -----------------------------------------------------

    @staticmethod
    def _checkpoint_seq(adapter) -> int | None:
        read_checkpoint = getattr(adapter, "read_checkpoint", None)
        if read_checkpoint is None:
            return None
        try:
            checkpoint = read_checkpoint()
        except NotImplementedError:
            return None
        if not checkpoint:
            return None
        value = checkpoint.get("last_sequence")
        return int(value) if isinstance(value, (int, float)) else None

    @staticmethod
    def _newest_record(adapter, head: int):
        if head < 0:
            return None
        records = list(adapter.read_from(from_sequence=head))
        return records[-1] if records else None

    @staticmethod
    def _alive(tail: _Tail, now: datetime) -> bool:
        if tail.last_stored_at is None:
            return False
        age = (now - tail.last_stored_at).total_seconds()
        return age <= tail.entry.alive_window_seconds
