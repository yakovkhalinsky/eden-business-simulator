"""The eden-mcp sidecar HTTP surface.

Hand-rolled on the Python stdlib (``http.server`` threading
server), in the project's grain: Aleph and Beth both hand-rolled
their MCP surfaces, and a Python MCP SDK would be Eden's first
framework dependency, bought for three tools. The wire shape
mirrors Aleph's MCP POST endpoint: JSON-RPC 2.0 bodies with
``initialize`` / ``ping`` / ``tools/list`` / ``tools/call``.

E1 served the POST tools; E2 adds the GET stream on the same
endpoint (see ``sidecar/stream.py``): a held-open SSE response,
snapshot frame per subscribed business, then coalesced
``notifications/eden/digest_changed`` invalidations from the
storage tail. A GET that does not ask for ``text/event-stream``
still answers 405.
"""

from __future__ import annotations

import hmac
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from eden_business_simulator.framework.verify import verify_run
from eden_business_simulator.sidecar.digest import build_business_digest
from eden_business_simulator.sidecar.registry import SidecarConfig
from eden_business_simulator.sidecar.state import LastVerifyStore
from eden_business_simulator.sidecar.stream import CHUNK_BYTES, StreamHub

PROTOCOL_VERSION = "2025-03-26"
MAX_BODY = 1 << 20  # 1 MiB, mirroring Aleph's MCP body cap spirit

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_businesses",
        "description": "One BusinessDigest v1 per configured business.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_business_digest",
        "description": "The BusinessDigest v1 for one business, by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"businessId": {"type": "string"}},
            "required": ["businessId"],
        },
    },
    {
        "name": "verify_business",
        "description": (
            "Run Eden's verifier over one business's stored run, "
            "return the verdict lines, and record the outcome as "
            "the digest's lastVerify."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"businessId": {"type": "string"}},
            "required": ["businessId"],
        },
    },
]


class ToolError(Exception):
    """A clean, caller-facing tool failure (unknown business etc.)."""


class Sidecar:
    """Tool implementations over a loaded SidecarConfig."""

    def __init__(self, config: SidecarConfig) -> None:
        self.config = config
        self.verify_store = LastVerifyStore(config.state_path)
        self._hub: StreamHub | None = None
        self._hub_lock = threading.Lock()

    def get_hub(self) -> StreamHub:
        """The stream hub, started lazily on first stream use."""
        with self._hub_lock:
            if self._hub is None:
                self._hub = StreamHub(self)
            hub = self._hub
        hub.start()
        return hub

    def close(self) -> None:
        with self._hub_lock:
            hub, self._hub = self._hub, None
        if hub is not None:
            hub.stop()

    def _entry(self, business_id: Any):
        entry = self.config.businesses.get(str(business_id))
        if entry is None:
            raise ToolError(f"unknown business: {business_id}")
        return entry

    def _digest(self, entry) -> dict[str, Any]:
        return build_business_digest(
            entry, last_verify=self.verify_store.get(entry.business_id)
        )

    def list_businesses(self) -> dict[str, Any]:
        businesses = [
            self._digest(entry) for entry in self.config.businesses.values()
        ]
        return {"businesses": businesses}

    def get_business_digest(self, business_id: Any) -> dict[str, Any]:
        return self._digest(self._entry(business_id))

    def verify_business(self, business_id: Any) -> dict[str, Any]:
        entry = self._entry(business_id)
        report = verify_run("sqlite", entry.db_path, entry.stream_id)
        checks = [
            {"name": c.name, "status": c.status, "detail": c.detail}
            for c in report.checks
        ]
        verdict = "PASS" if report.ok else "FAIL"
        lines = [f"{c['status']} {c['name']} — {c['detail']}" for c in checks]
        lines.append(f"VERDICT: {verdict}")
        last_verify = {
            "at": datetime.now(timezone.utc).isoformat(),
            "verdict": verdict,
            "checks": checks,
        }
        self.verify_store.record(entry.business_id, last_verify)
        return {
            "businessId": entry.business_id,
            "verdict": verdict,
            "checks": checks,
            "lines": lines,
            "lastVerify": last_verify,
        }

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_businesses":
            return self.list_businesses()
        if name == "get_business_digest":
            return self.get_business_digest(args.get("businessId"))
        if name == "verify_business":
            return self.verify_business(args.get("businessId"))
        raise ToolError(f"unknown tool: {name}")


def _tool_result(payload: dict[str, Any], *, is_error: bool = False):
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, default=str)}],
        "structuredContent": payload,
    }
    if is_error:
        result["isError"] = True
    return result


def make_handler(sidecar: Sidecar):
    token = sidecar.config.token

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # never log headers/credentials
            pass

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self) -> bool:
            presented = self.headers.get("x-eden-token")
            if presented is None:
                auth = self.headers.get("Authorization") or ""
                if auth.startswith("Bearer "):
                    presented = auth[len("Bearer "):]
            return presented is not None and hmac.compare_digest(presented, token)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path not in ("/mcp", "/"):
                self._send_json(404, {"error": "not found"})
                return
            if not self._authorised():
                self._send_json(401, {"error": "unauthorised"})
                return
            accept = self.headers.get("Accept") or ""
            if "text/event-stream" not in accept:
                self._send_json(
                    405,
                    {
                        "error": "eden-mcp GET is the stream; open it "
                        "with Accept: text/event-stream"
                    },
                )
                return
            query = parse_qs(parsed.query)
            requested: list[str] = []
            for raw in query.get("business_id", []):
                requested.extend(
                    part for part in raw.split(",") if part
                )
            known = sidecar.config.businesses
            for business_id in requested:
                if business_id not in known:
                    self._send_json(
                        404, {"error": f"unknown business: {business_id}"}
                    )
                    return
            business_ids = list(dict.fromkeys(requested)) or list(known)
            # Resume cursor: Last-Event-ID wins over `since`, as in
            # Aleph. It is parsed (a non-integer is a client bug worth
            # saying so about) but deliberately not replayed from:
            # the snapshot queued by open_stream IS the resync.
            cursor = self.headers.get("Last-Event-ID")
            if cursor is None:
                since = query.get("since", [None])[0]
                cursor = since
            if cursor is not None:
                try:
                    int(cursor)
                except (TypeError, ValueError):
                    self._send_json(
                        400, {"error": f"invalid stream cursor: {cursor}"}
                    )
                    return
            hub = sidecar.get_hub()
            session = hub.open_stream(business_ids)
            if session is None:
                self._send_json(429, {"error": "too many open streams"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self._pump_stream(session)
            finally:
                hub.registry.deregister(session)
                session.close("handler_done")

        def _pump_stream(self, session) -> None:
            """Write the session's frames until it closes/expires.

            The only writer to this socket. Frames go out in
            CHUNK_BYTES slices; the socket timeout is the drain
            guard — a write that cannot complete within
            drain_seconds marks the reader fallen behind and the
            session closes (stream.py's backpressure rules).
            """
            config = sidecar.config
            self.connection.settimeout(config.stream_drain_seconds)
            try:
                while not session.closed:
                    if session.expired(config.stream_lifetime_seconds):
                        session.close("lifetime_expired")
                        break
                    frame = session.head_frame()
                    if frame is None:
                        if not session.wait_for_frame(
                            config.stream_keepalive_seconds
                        ):
                            # Idle for a whole keepalive window and
                            # still nothing queued: a comment frame,
                            # written directly (never queued).
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        continue
                    while frame.offset < len(frame.text):
                        chunk = frame.text[
                            frame.offset : frame.offset + CHUNK_BYTES
                        ]
                        self.wfile.write(chunk.encode("utf-8"))
                        frame.offset += len(chunk)
                    self.wfile.flush()
                    session.finish_frame(frame)
            except OSError:
                # Drain timeout, broken pipe, reset by peer: the
                # reader is gone or falling behind. Not an error.
                session.close("write_failed")
            finally:
                try:
                    self.connection.shutdown(1)
                except OSError:
                    pass

        def do_POST(self) -> None:
            if self.path.split("?")[0] not in ("/mcp", "/"):
                self._send_json(404, {"error": "not found"})
                return
            if not self._authorised():
                self._send_json(401, {"error": "unauthorised"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    self._send_json(413, {"error": "body too large"})
                    return
                request = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid JSON body"})
                return
            self._send_json(200, self._dispatch(request))

        def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
            method = request.get("method")
            request_id = request.get("id")

            def reply(result):
                return {"jsonrpc": "2.0", "id": request_id, "result": result}

            def fail(message: str, code: int = -32602):
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": code, "message": message},
                }

            if method == "initialize":
                return reply(
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "eden-mcp", "version": "0.1.0"},
                    }
                )
            if method in ("notifications/initialized", "initialized"):
                return reply(None)
            if method == "ping":
                return reply({})
            if method == "tools/list":
                return reply({"tools": TOOLS})
            if method == "tools/call":
                params = request.get("params") or {}
                try:
                    payload = sidecar.call_tool(
                        str(params.get("name")), params.get("arguments") or {}
                    )
                except ToolError as exc:
                    return reply(_tool_result({"error": str(exc)}, is_error=True))
                return reply(_tool_result(payload))
            return fail(f"unknown method: {method}", -32601)

    return Handler


def serve(config: SidecarConfig) -> None:
    sidecar = Sidecar(config)
    server = ThreadingHTTPServer((config.host, config.port), make_handler(sidecar))
    sidecar.get_hub()  # start the tail eagerly, not on first stream
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sidecar.close()
        server.server_close()
