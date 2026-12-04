# eden-mcp sidecar

A separate process that serves **BusinessDigest v1** objects for
configured trial businesses, so Beth can watch and verify Eden
business simulator runs without opening their databases or shelling
out to the CLI. It is Phase 2 (E1) of the Beth streaming programme;
the digest is the resync unit Beth's future BusinessStore consumes.

The sidecar is **not** part of the daemon and never modifies the
simulator. It imports Eden's library code in-process — the storage
adapter, `verify_run`, and the stored position snapshot (the same
document `eden position` prints) — and treats trial databases as
read-only. Its only writes are its own state file.

## Run it

```sh
uv run python -m eden_business_simulator.sidecar \
    --config .data/eden-mcp/config.json
```

No systemd unit ships with E1. When the trial is stood up as a
service (Eden integration scope, O1/B2), the sidecar becomes one
more user unit, `eden-mcp.service`, beside `eden@.service`.

## Config

One JSON file; relative paths resolve against its directory:

```json
{
  "host": "127.0.0.1",
  "port": 8430,
  "tokenFile": "token",
  "stateFile": "state.json",
  "businesses": {
    "gym_trial": {
      "dbPath": "../trials/gym_42.db",
      "streamId": "gym_trial",
      "businessType": "gym",
      "aliveWindowSeconds": 15
    }
  }
}
```

- `tokenFile` — one line: the shared secret callers present in the
  `x-eden-token` header (or `Authorization: Bearer`). Read once at
  startup, compared in constant time, never logged. Keep the file
  `0600`.
- `stateFile` — where `verify_business` records each business's
  `lastVerify`, so digests carry it without re-verifying on every
  read. Optional; without it, verdicts are kept in memory only.
- One registry entry per trial business (id → DB path, stream id,
  type), mirroring the trial storage layout: one SQLite DB per
  business under `.data/trials/`.

## Tools

POST JSON-RPC 2.0 to `/mcp` (`initialize`, `ping`, `tools/list`,
`tools/call`), the same shape as Aleph's MCP endpoint. E1 serves
POST only; the GET stream is E2 and a GET here answers 405.

| Tool | Returns |
|---|---|
| `list_businesses` | `{ businesses: [BusinessDigest, …] }` — one per configured business |
| `get_business_digest` | one BusinessDigest by `businessId` (unknown id is a clean tool error) |
| `verify_business` | runs `verify_run` in-process, returns `{ verdict, checks, lines }` in the CLI's line format, and records the outcome as the digest's `lastVerify` |

A configured business whose DB does not exist yet digests as an
empty stream (`seq: -1`, `position: null`) — the sidecar does not
create the file by opening it.

## BusinessDigest v1

```
{ digestVersion, businessId, businessType, streamId,
  seq,                // live stream head (latest_sequence)
  simTime,            // newest event's simulated timestamp
  daemonAlive,        // see below
  position,           // stored position snapshot, or null
  positionSeq,        // seq the position is current as of
  latestPeriodSummary, // newest period_summary payload, or null
  lastVerify,         // { at, verdict, checks[] } or null
  recentCommands,     // last 10: { id, type, status, requestedBy, approvedBy }
  updatedAt }
```

`seq` runs ahead of `positionSeq` between checkpoints (every 100
events / 30 s by default): the lag is a carried field, not smoothed
over. A stopped daemon's final checkpoint brings them back in step.
The canonical schema + validator live in the Aleph/Beth monorepo as
`@aleph/business-digest`; the field set here and there must move
together.

## daemonAlive — the honest definition

Eden storage holds no heartbeat, lock or PID to probe. The daemon
writes an event every tick (2/s by default) and storage stamps each
record with its wall-clock `stored_at`, so: **a business is alive
iff its newest stored record is younger than its
`aliveWindowSeconds`** (default 15). Limits, stated plainly: a
daemon configured slower than the window, or paused, reads as not
alive; a daemon that died a second ago reads as alive until the
window passes. It is a freshness inference, not a liveness probe.

## What E2 adds

A GET stream on this endpoint, same shape as Aleph's: a snapshot
BusinessDigest per business on subscribe, then coalesced
`notifications/eden/digest_changed` invalidations as the sidecar
tails each DB's sequence head. Beth's BusinessStore (E3) then
consumes Eden exactly as PortfolioStore consumes Aleph.
