"""E1: the eden-mcp sidecar HTTP/JSON-RPC surface and verify tool.

Runs the real threading server on an ephemeral port against the
same gym fixture as the digest tests, plus a tampered copy of the
fixture DB (the corruption pattern from tests/test_trial_e2e.py:
edit a stored envelope in place) to prove verify_business can
return FAIL, not just PASS.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from eden_business_simulator.sidecar.registry import load_config
from eden_business_simulator.sidecar.server import Sidecar, make_handler
from tests.test_mcp_sidecar_digest import _gym_run

TOKEN = "test-token-not-a-real-secret"


@pytest.fixture()
def sidecar_url(tmp_path):
    db_path = _gym_run(tmp_path)
    config_dir = tmp_path / "eden-mcp"
    config_dir.mkdir()
    (config_dir / "token").write_text(TOKEN + "\n", encoding="utf-8")
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "tokenFile": "token",
                "stateFile": "state.json",
                "businesses": {
                    "gym_trial": {
                        "dbPath": db_path,
                        "streamId": "gym_trial",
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
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Sidecar(config)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/mcp", tmp_path, config_dir
    server.shutdown()
    server.server_close()


def _post(url, payload, token=TOKEN):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["x-eden-token"] = token
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _call(url, name, arguments=None):
    status, body = _post(
        url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
    )
    assert status == 200, body
    return body["result"]


def _payload(result):
    assert not result.get("isError"), result
    return result["structuredContent"]


def test_auth_is_required(sidecar_url):
    url, _, _ = sidecar_url
    status, _ = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
    assert status == 401
    status, _ = _post(
        url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="wrong"
    )
    assert status == 401
    status, body = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert status == 200 and body["result"] == {}


def test_tools_list_and_initialize(sidecar_url):
    url, _, _ = sidecar_url
    status, body = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert status == 200
    names = [tool["name"] for tool in body["result"]["tools"]]
    assert names == ["list_businesses", "get_business_digest", "verify_business"]
    status, body = _post(
        url, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}}
    )
    assert body["result"]["serverInfo"]["name"] == "eden-mcp"


def test_list_and_get_digest(sidecar_url):
    url, _, _ = sidecar_url
    listed = _payload(_call(url, "list_businesses"))
    by_id = {d["businessId"]: d for d in listed["businesses"]}
    assert set(by_id) == {"gym_trial", "ghost"}
    assert by_id["gym_trial"]["seq"] > 0
    assert by_id["ghost"]["seq"] == -1  # configured, DB not created yet

    single = _payload(_call(url, "get_business_digest", {"businessId": "gym_trial"}))
    # Two reads of the same state differ only in the read timestamp.
    assert {k: v for k, v in single.items() if k != "updatedAt"} == {
        k: v for k, v in by_id["gym_trial"].items() if k != "updatedAt"
    }

    unknown = _call(url, "get_business_digest", {"businessId": "nope"})
    assert unknown["isError"] is True
    assert "unknown business" in unknown["content"][0]["text"]


def test_verify_business_records_last_verify(sidecar_url):
    url, _, config_dir = sidecar_url
    result = _payload(_call(url, "verify_business", {"businessId": "gym_trial"}))
    assert result["verdict"] == "PASS"
    assert result["lines"][-1] == "VERDICT: PASS"
    assert all(c["status"] in ("PASS", "SKIP") for c in result["checks"])

    digest = _payload(_call(url, "get_business_digest", {"businessId": "gym_trial"}))
    assert digest["lastVerify"]["verdict"] == "PASS"
    assert digest["lastVerify"]["checks"] == result["checks"]
    # Recorded in the sidecar's own state file, not the trial DB.
    state = json.loads((config_dir / "state.json").read_text(encoding="utf-8"))
    assert state["gym_trial"]["verdict"] == "PASS"


def test_verify_business_fails_on_tampered_copy(tmp_path):
    db_path = _gym_run(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    corrupt_path = str(tmp_path / "gym_corrupt.db")
    shutil.copy(db_path, corrupt_path)

    # Tamper: inflate a KPI inside a stored period_summary envelope;
    # the verifier recomputes summaries from raw events and must
    # catch the drift (mirrors test_trial_e2e.py's corruption).
    conn = sqlite3.connect(corrupt_path)
    try:
        rows = conn.execute(
            "SELECT offset, envelope_json FROM event_log "
            "WHERE stream_id = ? ORDER BY sequence",
            ("gym_trial",),
        ).fetchall()
        target = None
        for offset, envelope_json in rows:
            envelope = json.loads(envelope_json)
            if envelope["event_type"] != "period_summary":
                continue
            payload = envelope["payload"]
            kpis = payload.get("kpis", payload)
            for key, value in kpis.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    kpis[key] = value + 100
                    target = (offset, json.dumps(envelope))
                    break
            if target:
                break
        assert target is not None, "fixture should carry a numeric period KPI"
        conn.execute(
            "UPDATE event_log SET envelope_json = ? WHERE offset = ?",
            (target[1], target[0]),
        )
        conn.commit()
    finally:
        conn.close()

    config_dir = tmp_path / "eden-mcp"
    config_dir.mkdir()
    (config_dir / "token").write_text(TOKEN + "\n", encoding="utf-8")
    config_path = config_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "tokenFile": "token",
                "businesses": {
                    "gym_corrupt": {
                        "dbPath": corrupt_path,
                        "streamId": "gym_trial",
                        "businessType": "gym",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    sidecar = Sidecar(load_config(config_path))
    result = sidecar.verify_business("gym_corrupt")
    assert result["verdict"] == "FAIL"
    period = next(c for c in result["checks"] if c["name"] == "period_summaries")
    assert period["status"] == "FAIL"
    assert result["lines"][-1] == "VERDICT: FAIL"
