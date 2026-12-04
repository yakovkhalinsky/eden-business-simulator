"""Sidecar configuration: the business registry and credentials.

Config is one JSON file::

    {
      "host": "127.0.0.1",
      "port": 8430,
      "tokenFile": "token",
      "stateFile": "state.json",
      "businesses": {
        "gym_trial": {
          "dbPath": "../.data/trials/gym_42.db",
          "streamId": "gym_trial",
          "businessType": "gym",
          "aliveWindowSeconds": 15
        }
      }
    }

Relative paths resolve against the config file's directory. The
token file holds one line: the shared secret callers present in the
``x-eden-token`` header (or as an ``Authorization: Bearer`` value).
The token is a credential: it is read once at startup and never
logged or echoed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class BusinessEntry:
    """One configured trial business (Eden scope section 4 shape)."""

    business_id: str
    db_path: str
    stream_id: str
    business_type: str
    alive_window_seconds: float = 15.0


@dataclass
class SidecarConfig:
    businesses: dict[str, BusinessEntry]
    token: str
    state_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8430
    config_dir: Path = field(default_factory=Path.cwd)


def _resolve(base: Path, raw: str) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (base / path)


def load_config(config_path: str | Path) -> SidecarConfig:
    """Load and validate a sidecar config file."""
    path = Path(config_path).expanduser()
    base = path.parent
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))

    token_raw = raw.get("tokenFile")
    if not token_raw:
        raise ValueError("sidecar config requires tokenFile")
    token_path = _resolve(base, str(token_raw))
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"token file {token_path} is empty")

    businesses: dict[str, BusinessEntry] = {}
    for business_id, entry in (raw.get("businesses") or {}).items():
        businesses[business_id] = BusinessEntry(
            business_id=business_id,
            db_path=str(_resolve(base, str(entry["dbPath"]))),
            stream_id=str(entry["streamId"]),
            business_type=str(entry["businessType"]),
            alive_window_seconds=float(entry.get("aliveWindowSeconds", 15.0)),
        )
    if not businesses:
        raise ValueError("sidecar config configures no businesses")

    state_path = None
    if raw.get("stateFile"):
        state_path = _resolve(base, str(raw["stateFile"]))

    return SidecarConfig(
        businesses=businesses,
        token=token,
        state_path=state_path,
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 8430)),
        config_dir=base,
    )
