"""E1: BusinessDigest v1 construction in the eden-mcp sidecar.

The fixture is a real gym run over SQLite storage, built the way
tests/test_trial_e2e.py builds its trial runs (hourly ticks over
several simulated days, small checkpoint interval so the stored
position demonstrably lags the stream head).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from eden_business_simulator.businesses import load_simulator
from eden_business_simulator.config import SimulatorConfig
from eden_business_simulator.continuous_runner import ContinuousRunner
from eden_business_simulator.models import Clock, EventEnvelope
from eden_business_simulator.sidecar.digest import build_business_digest
from eden_business_simulator.sidecar.registry import BusinessEntry
from eden_business_simulator.storage import load_storage_adapter

UTC = timezone.utc
STREAM_ID = "gym_trial"


def _gym_run(tmp_path, max_events=72):
    db_path = str(tmp_path / "gym_42.db")
    storage = load_storage_adapter("sqlite", db_path, STREAM_ID)
    config = SimulatorConfig(
        business_type="gym",
        duration_seconds=1e12,
        events_per_second=1.0,
        seed=42,
        max_events=max_events,
        stream_id=STREAM_ID,
        storage_backend="sqlite",
        storage_uri=db_path,
        checkpoint_interval_events=10,
        checkpoint_interval_seconds=3600.0,
    )
    sim = load_simulator("gym")
    sim.configure(config)
    sim.initialize(42)
    runner = ContinuousRunner(config, sim, storage, realtime=False)
    runner.clock = Clock(
        start_time=datetime(2026, 1, 1, 6, 0, tzinfo=UTC),
        tick_seconds=3600.0,
    )
    assert runner.run() == max_events
    # runner.run() closes the storage adapter itself.
    return db_path


def _entry(db_path, window=15.0):
    return BusinessEntry(
        business_id="gym_trial",
        db_path=db_path,
        stream_id=STREAM_ID,
        business_type="gym",
        alive_window_seconds=window,
    )


def test_digest_shape_and_figures(tmp_path):
    db_path = _gym_run(tmp_path)
    # The runner checkpoints at shutdown, so a stopped run's stored
    # position is current. Simulate a live daemon advancing past its
    # last checkpoint: append events with no checkpoint, exactly
    # what storage looks like between checkpoints.
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        head = adapter.latest_sequence()
        for index in range(3):
            adapter.append(
                EventEnvelope.from_event(
                    business_type="gym",
                    event_type="member_checked_in",
                    payload={"member_id": f"post_checkpoint_{index}"},
                    timestamp=datetime(2026, 1, 4, 12, 0, tzinfo=UTC),
                    stream_id=STREAM_ID,
                    sequence=head + 1 + index,
                )
            )
    finally:
        adapter.close()
    digest = build_business_digest(_entry(db_path))

    assert digest["digestVersion"] == "1"
    assert digest["businessId"] == "gym_trial"
    assert digest["businessType"] == "gym"
    assert digest["streamId"] == STREAM_ID
    assert digest["lastVerify"] is None
    assert digest["recentCommands"] == []

    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        head = adapter.latest_sequence()
        records = list(adapter.read_from())
        stored_position = adapter.read_snapshot("position")
    finally:
        adapter.close()

    assert digest["seq"] == head
    # Position is exactly the stored snapshot `eden position` prints.
    assert digest["position"] == stored_position
    assert digest["positionSeq"] == stored_position["sequence"]
    # The checkpoint cadence leaves the position behind the head:
    # the lag is carried in the open, not smoothed over.
    assert digest["positionSeq"] < digest["seq"]
    # Sim time is the newest event's simulated timestamp.
    assert digest["simTime"] == records[-1].envelope.timestamp.isoformat()
    # The newest period summary payload rides along verbatim.
    summaries = [
        r.envelope.payload
        for r in records
        if r.envelope.event_type == "period_summary"
    ]
    assert summaries, "hourly gym run over 3 sim days closes periods"
    assert digest["latestPeriodSummary"] == summaries[-1]


def test_digest_recent_commands_mapping_and_limit(tmp_path):
    db_path = _gym_run(tmp_path, max_events=30)
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        first = adapter.submit_command(
            STREAM_ID, "send_retention_offer", {"segment": "at_risk"},
            requested_by="run_proof", submitted_at="2026-01-04T00:00:00+00:00",
        )
        adapter.record_command_result(
            first, "applied", {"ok": True}, "2026-01-04T00:01:00+00:00",
            run_id=STREAM_ID,
        )
        for index in range(12):
            adapter.submit_command(
                STREAM_ID, "send_retention_offer", {"n": index},
                requested_by="run_proof",
                submitted_at="2026-01-04T00:02:00+00:00",
            )
    finally:
        adapter.close()

    digest = build_business_digest(_entry(db_path))
    commands = digest["recentCommands"]
    assert len(commands) == 10  # last N only
    assert commands[0]["id"] != first  # the oldest fell off the window
    newest = commands[-1]
    assert newest["type"] == "send_retention_offer"
    assert newest["status"] == "pending"
    assert newest["requestedBy"] == "run_proof"
    assert newest["approvedBy"] is None


def test_digest_daemon_alive_is_a_freshness_window(tmp_path):
    db_path = _gym_run(tmp_path, max_events=30)
    # Just written: inside a generous window the daemon reads alive.
    assert build_business_digest(_entry(db_path, window=3600.0))["daemonAlive"]
    # A zero window, or a clock a day past the last write, reads dead.
    assert not build_business_digest(_entry(db_path, window=0.0))["daemonAlive"]
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    stale = build_business_digest(_entry(db_path, window=3600.0), now=tomorrow)
    assert not stale["daemonAlive"]


def test_digest_missing_db_is_empty_and_creates_nothing(tmp_path):
    missing = tmp_path / "not_created.db"
    digest = build_business_digest(_entry(str(missing)))
    assert digest["seq"] == -1
    assert digest["position"] is None
    assert digest["positionSeq"] is None
    assert digest["latestPeriodSummary"] is None
    assert digest["daemonAlive"] is False
    assert not missing.exists()


def test_digest_empty_db(tmp_path):
    db_path = str(tmp_path / "empty.db")
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    adapter.close()
    digest = build_business_digest(_entry(db_path))
    assert digest["seq"] == -1
    assert digest["simTime"] is None
    assert digest["position"] is None
