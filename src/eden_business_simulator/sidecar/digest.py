"""BusinessDigest v1 construction.

A BusinessDigest is the resync unit Beth's BusinessStore will
consume (streaming scope section 4.1): one small, validated object
per business, built entirely from Eden's own library code — the
storage adapter for the stream head, the stored position snapshot
(the same document ``eden position`` prints) and the verifier's
``stored_position_for`` fallback. No CLI subprocesses, no
duplicated read logic.

``daemonAlive`` is a freshness inference, defined honestly: the
daemon writes an event every tick (2/s by default) and Eden
storage stamps each record with its wall-clock ``stored_at``. A
business is "alive" iff its newest stored record is younger than
the entry's ``aliveWindowSeconds`` (default 15). There is no
heartbeat, lock or PID in Eden storage to probe instead. Limits:
a daemon configured slower than the window, or one paused under
a debugger, reads as not alive; a daemon that died one second
ago reads as alive until the window passes.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from eden_business_simulator.framework.verify import (
    event_dicts,
    stored_position_for,
)
from eden_business_simulator.sidecar.registry import BusinessEntry
from eden_business_simulator.storage import load_storage_adapter

DIGEST_VERSION = "1"
RECENT_COMMANDS_LIMIT = 10


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _iso(value: Any) -> str | None:
    parsed = _as_datetime(value)
    return parsed.isoformat() if parsed is not None else None


def build_business_digest(
    entry: BusinessEntry,
    *,
    last_verify: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the BusinessDigest for one configured business."""
    now = now or datetime.now(timezone.utc)
    digest: dict[str, Any] = {
        "digestVersion": DIGEST_VERSION,
        "businessId": entry.business_id,
        "businessType": entry.business_type,
        "streamId": entry.stream_id,
        "seq": -1,
        "simTime": None,
        "daemonAlive": False,
        "position": None,
        "positionSeq": None,
        "latestPeriodSummary": None,
        "lastVerify": last_verify,
        "recentCommands": [],
        "updatedAt": now.isoformat(),
    }
    if not os.path.exists(entry.db_path):
        # A configured business whose trial DB has not been created
        # yet is an empty digest, not an error — and the sidecar
        # must not create the file by opening it.
        return digest

    adapter = load_storage_adapter("sqlite", entry.db_path, entry.stream_id)
    try:
        seq = adapter.latest_sequence()
        digest["seq"] = seq
        if seq < 0:
            return digest
        records = list(adapter.read_from())
        if not records:
            return digest
        events = event_dicts(records)

        first_type = events[0].get("business_type")
        if first_type:
            digest["businessType"] = str(first_type)
        last = records[-1]
        digest["simTime"] = _iso(last.envelope.timestamp)
        stored_at = _as_datetime(last.stored_at)
        if stored_at is not None:
            age = (now - stored_at).total_seconds()
            digest["daemonAlive"] = age <= entry.alive_window_seconds

        for event in reversed(events):
            if event.get("event_type") == "period_summary":
                digest["latestPeriodSummary"] = event.get("payload")
                break

        position = stored_position_for(adapter, events)
        if position is not None:
            digest["position"] = position
            seq_value = position.get("sequence")
            digest["positionSeq"] = (
                int(seq_value) if isinstance(seq_value, (int, float)) else None
            )

        commands = adapter.list_commands(entry.stream_id)
        digest["recentCommands"] = [
            {
                "id": record.get("command_id"),
                "type": record.get("action_type"),
                "status": record.get("status"),
                "requestedBy": record.get("requested_by"),
                "approvedBy": record.get("approved_by"),
            }
            for record in commands[-RECENT_COMMANDS_LIMIT:]
        ]
        return digest
    finally:
        adapter.close()
