"""eden-mcp sidecar: a separate MCP-shaped read/verify surface over
stored Eden business simulator runs.

The sidecar is NOT part of the daemon. It opens trial databases
read-only in practice (its only writes are its own state file),
imports Eden's library code in-process (storage adapter,
``verify_run``, stored position) and serves BusinessDigest v1
objects to Beth. See docs/eden-mcp.md.
"""

from __future__ import annotations

from eden_business_simulator.sidecar.digest import (
    DIGEST_VERSION,
    build_business_digest,
)
from eden_business_simulator.sidecar.registry import (
    BusinessEntry,
    SidecarConfig,
    load_config,
)

__all__ = [
    "DIGEST_VERSION",
    "BusinessEntry",
    "SidecarConfig",
    "build_business_digest",
    "load_config",
]
