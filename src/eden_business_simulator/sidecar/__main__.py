"""Run the eden-mcp sidecar: ``python -m eden_business_simulator.sidecar``.

    uv run python -m eden_business_simulator.sidecar \
        --config .data/eden-mcp/config.json

Host/port default to the config file's values and can be
overridden here. No systemd unit ships with E1 (that is the
Eden scope's O1/B2 step); run it as a plain process for now.
"""

from __future__ import annotations

import argparse

from eden_business_simulator.sidecar.registry import load_config
from eden_business_simulator.sidecar.server import serve


def main() -> None:
    parser = argparse.ArgumentParser(prog="eden-mcp")
    parser.add_argument("--config", required=True, help="Sidecar config JSON.")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    config = load_config(args.config)
    if args.host is not None:
        config.host = args.host
    if args.port is not None:
        config.port = args.port
    print(
        f"eden-mcp serving {len(config.businesses)} business(es) "
        f"on http://{config.host}:{config.port}/mcp",
        flush=True,
    )
    serve(config)


if __name__ == "__main__":
    main()
