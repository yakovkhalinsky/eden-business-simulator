"""E2: the eden-mcp sidecar's storage tail — classification and
coalescing (streaming scope 4.2(a)/4.3, SD7/SD8).

The watcher is driven tick by tick with injected clocks over the
same stopped gym fixture as the digest tests; new records are
appended through the storage adapter, exactly what storage looks
like when a live daemon advances past its last checkpoint.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from eden_business_simulator.models import EventEnvelope
from eden_business_simulator.sidecar.registry import SidecarConfig
from eden_business_simulator.sidecar.tail import TailWatcher, classify_event_types
from eden_business_simulator.storage import load_storage_adapter
from tests.test_mcp_sidecar_digest import STREAM_ID, _entry, _gym_run

UTC = timezone.utc


def _config(tmp_path, db_path, *, coalesce=1.0, window=15.0):
    entry = _entry(db_path, window=window)
    return SidecarConfig(
        businesses={entry.business_id: entry},
        token="test-token",
        tail_interval_seconds=0.05,
        coalesce_seconds=coalesce,
    )


def _watcher(config):
    seen: list[tuple[str, int, tuple[str, ...]]] = []
    watcher = TailWatcher(config, lambda bid, seq, reasons: seen.append((bid, seq, reasons)))
    return watcher, seen


def _append(db_path, event_type, payload=None, when=None):
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        head = adapter.latest_sequence()
        adapter.append(
            EventEnvelope.from_event(
                business_type="gym",
                event_type=event_type,
                payload=payload or {},
                timestamp=when or datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
                stream_id=STREAM_ID,
                sequence=head + 1,
            )
        )
        return head + 1
    finally:
        adapter.close()


def test_classify_event_types():
    assert classify_event_types(["member_checked_in", "payment_succeeded"]) == set()
    assert classify_event_types(["period_summary"]) == {"period_summary"}
    assert classify_event_types(["action_applied"]) == {"command_resolved"}
    assert classify_event_types(["action_rejected"]) == {"command_resolved"}
    assert classify_event_types(["period_summary", "action_applied"]) == {
        "period_summary",
        "command_resolved",
    }


def test_first_sight_is_baseline_only(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    watcher.poll_all(mono=10.0)
    assert seen == []  # the subscriber snapshot carries this state


def test_plain_advance_coalesced_to_one_per_window(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    watcher.poll_all(mono=100.0)  # baseline

    head = _append(db_path, "member_checked_in")
    watcher.poll_all(mono=100.1)
    assert seen == [("gym_trial", head, ())]  # first notice is immediate

    _append(db_path, "member_checked_in")
    head = _append(db_path, "payment_succeeded")
    watcher.poll_all(mono=100.4)  # inside the 1 s window: held
    assert len(seen) == 1
    watcher.poll_all(mono=100.8)  # still inside: held
    assert len(seen) == 1
    watcher.poll_all(mono=101.2)  # window elapsed: one notice, newest seq
    assert seen[-1] == ("gym_trial", head, ())
    assert len(seen) == 2


def test_period_summary_is_immediate_inside_window(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    watcher.poll_all(mono=100.0)
    _append(db_path, "member_checked_in")
    watcher.poll_all(mono=100.1)
    assert len(seen) == 1

    head = _append(db_path, "period_summary", {"period_start": "2026-01-05"})
    watcher.poll_all(mono=100.3)  # well inside the coalesce window
    assert seen[-1] == ("gym_trial", head, ("period_summary",))


def test_command_resolved_is_immediate(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    watcher.poll_all(mono=100.0)
    _append(db_path, "member_checked_in")
    watcher.poll_all(mono=100.1)
    head = _append(db_path, "action_applied", {"action_id": "a1"})
    watcher.poll_all(mono=100.2)
    assert seen[-1] == ("gym_trial", head, ("command_resolved",))


def test_checkpoint_advance_is_immediate(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    watcher.poll_all(mono=100.0)
    head = _append(db_path, "member_checked_in")
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        adapter.write_checkpoint(head)
    finally:
        adapter.close()
    watcher.poll_all(mono=100.1)
    assert seen[-1] == ("gym_trial", head, ("checkpoint",))


def test_daemon_alive_flip_is_immediate(tmp_path):
    db_path = _gym_run(tmp_path)
    watcher, seen = _watcher(_config(tmp_path, db_path))
    now = datetime.now(UTC)
    watcher.poll_all(mono=100.0, now=now)  # fixture just written: alive
    assert seen == []
    # An hour passes with no new records: the daemon reads as dead,
    # and that flip is itself an invalidation at the unchanged seq.
    watcher.poll_all(mono=100.1, now=now + timedelta(hours=1))
    assert len(seen) == 1
    business_id, seq, reasons = seen[0]
    assert business_id == "gym_trial"
    assert reasons == ("daemon_alive",)
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        assert seq == adapter.latest_sequence()
    finally:
        adapter.close()
