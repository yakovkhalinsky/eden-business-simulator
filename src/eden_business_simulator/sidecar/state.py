"""The sidecar's own small state: the last verify per business.

``verify_business`` records its verdict here so later digests can
carry ``lastVerify`` without re-running the verifier on every read.
State lives in the sidecar's own JSON file — never in Eden's trial
databases, which the sidecar treats as read-only. Writes are
atomic (tmp file + rename) and a missing/corrupt file simply
means "no verify recorded yet".
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class LastVerifyStore:
    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._data: dict[str, Any] = {}
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
            except (OSError, json.JSONDecodeError):
                self._data = {}

    def get(self, business_id: str) -> dict[str, Any] | None:
        value = self._data.get(business_id)
        return value if isinstance(value, dict) else None

    def record(self, business_id: str, last_verify: dict[str, Any]) -> None:
        self._data[business_id] = last_verify
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)
