# eden-mcp sidecar

A separate process that serves **BusinessDigest v1** objects for
configured trial businesses, so Beth can watch and verify Eden
business simulator runs without opening their databases or shelling
out to the CLI. It is Phase 2 (E1: tools, E2: stream) of the Beth
streaming programme; the digest is the resync unit Beth's
BusinessStore (E3) will consume.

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

No systemd unit ships with E1/E2. When the trial is stood up as
a service (Eden integration scope, O1/B2), the sidecar becomes
one more user unit, `eden-mcp.service`, beside `eden@.service`.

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
- `stream` — optional object tuning the E2 stream (below):
  `tailIntervalSeconds` (0.25), `coalesceSeconds` (1.0),
  `maxStreams` (8), `lifetimeSeconds` (3600), `keepaliveSeconds`
  (15), `maxPending` (32), `maxBufferBytes` (65536),
  `drainSeconds` (10). Defaults in parentheses.

## Tools

POST JSON-RPC 2.0 to `/mcp` (`initialize`, `ping`, `tools/list`,
`tools/call`), the same shape as Aleph's MCP endpoint. The GET
stream (E2) lives on the same endpoint; a GET that does not ask
for `text/event-stream` answers 405.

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

## The stream (E2)

`GET /mcp` with `Accept: text/event-stream` and the same token
auth as the POST tools (401 without it, 404 for an unknown
`business_id`, 429 past `maxStreams`). Query filters:
`business_id` (repeatable, or comma-separated; absent = every
configured business), `since`, and the `Last-Event-ID` header,
which wins over `since` — the same filter shape as Aleph's.

Frames are SSE: an `id:` line carrying the business's stream
`seq`, and a `data:` line holding a JSON-RPC notification.

- **On open**, one snapshot frame per subscribed business:
  `notifications/eden/snapshot` with `{ businessId, digest }` —
  the full BusinessDigest. Registration happens before the
  snapshots are queued, so a change can never overtake them.
- **After that**, only invalidations:
  `notifications/eden/digest_changed` with `{ businessId, seq }`,
  plus a `reasons` list when the change is material (below).
  The events themselves are never streamed; the consumer pulls
  a fresh digest. The digest stays the unit of resync.

**Resume is snapshot resync.** A reconnecting client sends its
cursor (`Last-Event-ID` / `since`) and still gets a fresh
snapshot per business. The cursor is parsed and validated but
deliberately never replayed from: digests are snapshots, never
deltas, so resync correctness does not depend on replaying
missed notifications.

**How the sidecar knows.** One tail thread polls each business's
storage every `tailIntervalSeconds` (250 ms): `latest_sequence()`,
and on advance, the new records are classified —

- plain advance → coalesced: at most one `digest_changed` per
  business per `coalesceSeconds` (1 s)
- `period_summary` recorded, a command resolved (its
  `action_applied` / `action_rejected` audit event), a checkpoint
  written, or `daemonAlive` flipping → **material**: emitted
  immediately, with `reasons` naming which

A dead daemon advances nothing, so the `daemonAlive` flip is
what a watcher hears about a stop — inside one tail tick of the
freshness window passing — and the stream itself stays open
across daemon stops and restarts.

**Backpressure** mirrors Aleph's `mcp-stream.js`, same numbers:
frames out in 16 KB slices; one frame is always written whole;
a stream closes only for a reader falling behind — more than
`maxPending` (32) frames or `maxBufferBytes` (64 KB) waiting
behind the frame being written, or a write that does not drain
within `drainSeconds` (10 s). Keepalive comment every
`keepaliveSeconds` (15 s, only when idle), lifetime cap
`lifetimeSeconds` (1 h; expiry is routine). One thread per
stream is the only writer to its socket; the tail thread only
enqueues, so a stalled reader never blocks the tail or another
stream.

## Two daemon behaviours the E2 proof surfaced

Found live against the gym trial DB; both are the simulator's
own semantics, recorded here because stream consumers will meet
them:

- **Resume pacing.** `ContinuousRunner._pace` anchors expected
  wall time to the *original* run's clock `start_time`, so a
  resumed realtime daemon emits one iteration, then sleeps out
  the original elapsed sim time (for the gym trial DB, ~76 min)
  before running at speed. Commands drain at the top of an
  iteration, so a command submitted to a freshly resumed daemon
  waits out the stall; one submitted before startup, or to a
  daemon that has caught up, applies in about a second.
- **SIGTERM during the pace sleep.** The daemon's shutdown
  handler only sets an event, and Python retries the
  interrupted `time.sleep` (PEP 475), so a daemon deep in the
  pace sleep does not stop until the sleep ends. Its stored
  events are all persisted; a later resume continues from the
  last checkpoint with the storage adapter assigning sequences
  from the stored head, so the stream stays contiguous.

## What E3 adds

Beth's BusinessStore consumes this endpoint exactly as
PortfolioStore consumes Aleph (bootstrap + invalidation +
heartbeat + fallback, the original B1(i) hybrid as the
disconnected mode). Until then, the stream's consumers are
tests, proof harnesses and hand-rolled clients.
