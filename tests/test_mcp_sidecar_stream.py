"""E2: the eden-mcp sidecar's GET stream (streaming scope 4.3).

Session backpressure is unit-tested directly; the HTTP behaviour
(snapshot on subscribe, digest_changed, resume, keepalive,
lifetime, registry cap, auth) runs against the real threading
server over the same gym fixture as the other sidecar tests.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import pytest

from eden_business_simulator.models import EventEnvelope
from eden_business_simulator.sidecar.registry import load_config
from eden_business_simulator.sidecar.server import Sidecar, make_handler
from eden_business_simulator.sidecar.stream import (
    StreamSession,
    format_frame,
)
from eden_business_simulator.storage import load_storage_adapter
from tests.test_mcp_sidecar_digest import STREAM_ID, _gym_run

TOKEN = "-".join(["test", "token"])
UTC = timezone.utc


# ------------------------------------------------------------------
# Session backpressure (the ported mcp-stream.js rules)
# ------------------------------------------------------------------


def test_format_frame_id_line():
    frame = format_frame(7, "notifications/eden/digest_changed", {"seq": 7})
    assert frame.startswith("id: 7\ndata: ")
    assert frame.endswith("\n\n")
    # An empty stream (seq -1) carries no id.
    frame = format_frame(-1, "notifications/eden/snapshot", {})
    assert frame.startswith("data: ")


def test_session_closes_after_max_pending_behind_head():
    session = StreamSession(["gym_trial"], max_pending=2)
    assert session.enqueue("a")
    assert session.enqueue("b")
    assert session.enqueue("c")
    # Three waiting behind the head is more than max_pending=2.
    assert not session.enqueue("d")
    assert session.closed and session.close_reason == "falling_behind"


def test_session_closes_after_max_buffer_behind_head():
    session = StreamSession(["gym_trial"], max_buffer_bytes=10)
    assert session.enqueue("x" * 20)  # the head is always written whole
    assert session.enqueue("y" * 15)  # nothing behind the head yet
    # Now 15 bytes sit behind the head: over the 10-byte cap.
    assert not session.enqueue("z")
    assert session.closed and session.close_reason == "falling_behind"


def test_session_single_large_frame_is_never_a_close_reason():
    session = StreamSession(["gym_trial"], max_buffer_bytes=8)
    assert session.enqueue("x" * 5000)
    assert not session.closed


# ------------------------------------------------------------------
# HTTP stream behaviour
# ------------------------------------------------------------------


def _start_server(tmp_path, stream_overrides=None, db_path=None):
    db_path = db_path or _gym_run(tmp_path)
    config_dir = tmp_path / "eden-mcp"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "token").write_text(TOKEN + "\n", encoding="utf-8")
    stream = {
        "tailIntervalSeconds": 0.05,
        "coalesceSeconds": 0.2,
        "keepaliveSeconds": 0.3,
        "lifetimeSeconds": 3600,
    }
    stream.update(stream_overrides or {})
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "tokenFile": "token",
                "stateFile": "state.json",
                "stream": stream,
                "businesses": {
                    "gym_trial": {
                        "dbPath": db_path,
                        "streamId": STREAM_ID,
                        "businessType": "gym",
                        "aliveWindowSeconds": 3600,
                    },
                    "ghost": {
                        "dbPath": str(tmp_path / "ghost.db"),
                        "streamId": "ghost",
                        "businessType": "cafe",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    sidecar = Sidecar(config)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sidecar))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, sidecar, server.server_address[1], db_path


@pytest.fixture()
def stream_server(tmp_path):
    server, sidecar, port, db_path = _start_server(tmp_path)
    yield port, db_path
    sidecar.close()
    server.shutdown()
    server.server_close()


class _Reader:
    """Reads an SSE response line by line on a thread."""

    def __init__(self, port, path, headers):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.conn.request("GET", path, headers=headers)
        self.response = self.conn.getresponse()
        self.lines: list[str] = []
        self.eof = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self):
        try:
            while True:
                line = self.response.readline()
                if not line:
                    break
                with self._lock:
                    self.lines.append(line.decode("utf-8", "replace"))
        except (OSError, http.client.HTTPException):
            pass
        self.eof = True

    def frames(self):
        with self._lock:
            lines = list(self.lines)
        frames, current = [], []
        for line in lines:
            if line.strip() == "":
                if current:
                    frames.append(current)
                    current = []
            else:
                current.append(line.rstrip("\n"))
        return [self._parse(frame) for frame in frames]

    @staticmethod
    def _parse(lines):
        frame = {"raw": lines}
        for line in lines:
            if line.startswith("id: "):
                frame["id"] = int(line[4:])
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
            elif line.startswith(":"):
                frame["comment"] = line[1:].strip()
        return frame

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for frame in self.frames():
                if predicate(frame):
                    return frame
            if self.eof:
                return None
            time.sleep(0.02)
        return None

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def _get(port, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response.status, body


def _append(db_path, event_type, payload=None):
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        head = adapter.latest_sequence()
        adapter.append(
            EventEnvelope.from_event(
                business_type="gym",
                event_type=event_type,
                payload=payload or {},
                timestamp=datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
                stream_id=STREAM_ID,
                sequence=head + 1,
            )
        )
        return head + 1
    finally:
        adapter.close()


AUTH = {"x-eden-token": TOKEN, "Accept": "text/event-stream"}


def test_stream_requires_auth(stream_server):
    port, _ = stream_server
    status, _ = _get(port, "/mcp", {"Accept": "text/event-stream"})
    assert status == 401
    status, _ = _get(
        port, "/mcp", {"Accept": "text/event-stream", "x-eden-token": "nope"}
    )
    assert status == 401


def test_stream_requires_event_stream_accept(stream_server):
    port, _ = stream_server
    status, body = _get(
        port, "/mcp", {"x-eden-token": TOKEN, "Accept": "application/json"}
    )
    assert status == 405
    assert b"event-stream" in body


def test_stream_unknown_business_is_404(stream_server):
    port, _ = stream_server
    status, body = _get(port, "/mcp?business_id=nope", AUTH)
    assert status == 404
    assert b"unknown business" in body


def test_stream_snapshot_named(stream_server):
    port, db_path = stream_server
    reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
    try:
        assert reader.response.status == 200
        frame = reader.wait_for(
            lambda f: f.get("data", {}).get("method")
            == "notifications/eden/snapshot"
        )
        assert frame is not None
        params = frame["data"]["params"]
        assert params["businessId"] == "gym_trial"
        adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
        try:
            head = adapter.latest_sequence()
        finally:
            adapter.close()
        assert params["digest"]["seq"] == head
        assert frame["id"] == head
    finally:
        reader.close()


def test_stream_snapshot_all_businesses(stream_server):
    port, _ = stream_server
    reader = _Reader(port, "/mcp", AUTH)
    try:
        seen = {}
        deadline = time.monotonic() + 5
        while len(seen) < 2 and time.monotonic() < deadline:
            for frame in reader.frames():
                data = frame.get("data") or {}
                if data.get("method") == "notifications/eden/snapshot":
                    seen[data["params"]["businessId"]] = data["params"]["digest"]
            time.sleep(0.02)
        assert set(seen) == {"gym_trial", "ghost"}
        assert seen["ghost"]["seq"] == -1  # configured, DB not created
    finally:
        reader.close()


def test_stream_digest_changed_after_append(stream_server):
    port, db_path = stream_server
    reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
    try:
        snapshot = reader.wait_for(
            lambda f: f.get("data", {}).get("method")
            == "notifications/eden/snapshot"
        )
        assert snapshot is not None
        time.sleep(0.3)  # let the tail baseline settle (it also polls on open)
        head = _append(db_path, "member_checked_in")
        frame = reader.wait_for(
            lambda f: f.get("data", {}).get("method")
            == "notifications/eden/digest_changed"
            and f["data"]["params"]["seq"] == head
        )
        assert frame is not None
        assert frame["id"] == head
    finally:
        reader.close()


def test_stream_resume_gets_fresh_snapshot(stream_server):
    port, db_path = stream_server
    adapter = load_storage_adapter("sqlite", db_path, STREAM_ID)
    try:
        head = adapter.latest_sequence()
    finally:
        adapter.close()
    headers = dict(AUTH)
    headers["Last-Event-ID"] = "3"  # stale cursor: snapshot is the resync
    reader = _Reader(port, "/mcp?business_id=gym_trial", headers)
    try:
        frame = reader.wait_for(
            lambda f: f.get("data", {}).get("method")
            == "notifications/eden/snapshot"
        )
        assert frame is not None
        assert frame["data"]["params"]["digest"]["seq"] == head
    finally:
        reader.close()


def test_stream_resync_snapshot_carries_new_period_summary(stream_server):
    """Gate 3's fixture leg: a period_summary that lands while a
    reader is away is not missed — the resync snapshot carries it."""
    port, db_path = stream_server
    reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
    snapshot = reader.wait_for(
        lambda f: f.get("data", {}).get("method") == "notifications/eden/snapshot"
    )
    assert snapshot is not None
    last_seq = snapshot["data"]["params"]["digest"]["seq"]
    reader.close()
    time.sleep(0.2)

    _append(
        db_path,
        "period_summary",
        {"period_start": "2099-01-01", "period_end": "2099-01-02", "kpis": {}},
    )
    headers = dict(AUTH)
    headers["Last-Event-ID"] = str(last_seq)
    reader = _Reader(port, "/mcp?business_id=gym_trial", headers)
    try:
        frame = reader.wait_for(
            lambda f: f.get("data", {}).get("method")
            == "notifications/eden/snapshot"
        )
        assert frame is not None
        digest = frame["data"]["params"]["digest"]
        assert digest["latestPeriodSummary"]["period_start"] == "2099-01-01"
        assert digest["seq"] == last_seq + 1
    finally:
        reader.close()


def test_stream_keepalive_comments_when_idle(stream_server):
    port, _ = stream_server
    reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
    try:
        frame = reader.wait_for(lambda f: f.get("comment") == "keepalive")
        assert frame is not None
    finally:
        reader.close()


def test_stream_lifetime_expiry_closes(tmp_path):
    server, sidecar, port, _ = _start_server(
        tmp_path, stream_overrides={"lifetimeSeconds": 1.0}
    )
    try:
        reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
        deadline = time.monotonic() + 6
        while not reader.eof and time.monotonic() < deadline:
            time.sleep(0.05)
        assert reader.eof  # routine expiry, not an error
        reader.close()
    finally:
        sidecar.close()
        server.shutdown()
        server.server_close()


def test_stream_registry_cap_is_429(tmp_path):
    server, sidecar, port, _ = _start_server(
        tmp_path, stream_overrides={"maxStreams": 1}
    )
    try:
        reader = _Reader(port, "/mcp?business_id=gym_trial", AUTH)
        assert reader.response.status == 200
        deadline = time.monotonic() + 5
        while sidecar.get_hub().registry.count < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        status, body = _get(port, "/mcp?business_id=gym_trial", AUTH)
        assert status == 429
        reader.close()
    finally:
        sidecar.close()
        server.shutdown()
        server.server_close()
