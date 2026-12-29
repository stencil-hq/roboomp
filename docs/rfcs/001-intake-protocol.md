# RFC 001: Pull-Based Intake Protocol

- **Status**: Implemented
- **Scope**: Contract between an operator's intake backend and `robomp` for pulling crash diagnostics and performance profiles to produce automated fix/optimization pull requests.

## 1. Motivation

Applications collect crash backtraces and performance profiles in a central backend store. Operators want `robomp` to turn actionable crashes and performance bottlenecks into pull requests automatically without:

1. Exposing `robomp`'s host to inbound connections from the backend (many `robomp` runners sit behind private networks or NAT).
2. Transmitting an ever-growing "dismiss list" of previously handled IDs on every poll.
3. Coupling `robomp` to any vendor-specific backend URL structure or routing scheme.

## 2. Architecture Overview

`robomp` connects **outbound only** to an operator-configured opaque base URL supplied via environment variable (default `ROBOMP_INTAKE_URL`) using a scoped bearer token (default `ROBOMP_INTAKE_TOKEN`).

- **Base URL opacity**: `robomp` never constructs vendor-specific route prefixes or product slugs. The configured base URL already identifies one target intake scope (for example `https://intake.example.com/v1/my-app`), and every protocol endpoint is a fixed suffix relative to `{base_url}`.
- **Per-scope isolation**: Operators issue one distinct bearer token per intake scope / repository so a runner serving repo A cannot read, lease, or acknowledge items belonging to repo B.
- **Server-owned state (no dismiss list)**: The backend owns item lifecycle state (`pending`, `claimed`, `done`, `dismissed`), leases, retry backoff, and attempt counters in a transactional store (e.g. PostgreSQL). `robomp` only asks for up to `limit` ready items and acknowledges outcomes as work completes.

```mermaid
stateDiagram-v2
    [*] --> pending: ingested / watermark discovered
    pending --> claimed: POST {base_url}/claim
    claimed --> claimed: POST .../heartbeat (extend lease)
    claimed --> done: POST .../complete (status=done)
    claimed --> dismissed: POST .../complete (status=dismissed)
    claimed --> pending: POST .../release (run_after backoff)
    claimed --> pending: lease expired (attempts < max)
    claimed --> dismissed: lease expired or released (attempts >= max)
    done --> [*]
    dismissed --> [*]
```

## 3. Authentication & Security Requirements

1. **Transport**: Production deployments MUST use HTTPS.
2. **Bearer auth**: Every request carries `Authorization: Bearer <token>`. Backends MUST compare tokens in constant time, bind each token to exactly one intake scope, and reject missing/invalid tokens with `401` (with brute-force rate limiting). Unconfigured scopes SHOULD return `404`.
3. **Secret isolation in the worker**: `robomp` stores the base URL and bearer token only in the orchestrator process (and in its `0600` SQLite database when configured via the Setup console), removes intake env vars from `os.environ` at startup, and masks them in every child subprocess (`omp`, `git`, build tools, code-execution slots). Agents and repository code never observe the intake URL or token.
4. **Workspace isolation**: Trace files and log tails are staged outside the git worktree (in `workspace.context_dir`) so they cannot be staged or committed.

## 4. HTTP Wire Protocol

All paths are relative to `{base_url}` (trailing `/` stripped). JSON requests and responses use `Content-Type: application/json`. Responses SHOULD set `Cache-Control: no-store`.

Error responses use `{"error": "<code>"}` (or `{"error": "<code>", "message": "…"}`). Standard status codes:

| Status | Meaning |
|---|---|
| `200` | Success |
| `400` | Invalid request body, parameter, kind, key, or claim ID |
| `401` | Missing or invalid bearer token |
| `404` | Unknown scope or item |
| `409` | `claim_lost` — lease expired and another worker holds the item, or wrong `claim_id` |
| `422` | `invalid_trace` — trace attachment failed format validation/sanitization |
| `429` | Rate limited |
| `503` | Backend store temporarily unavailable (worker retries on next poll) |

### 4.1 Claim Ready Items

`POST {base_url}/claim`

Request body:

```json
{
  "kinds": ["crash", "performance"],
  "limit": 1,
  "lease_seconds": 3600
}
```

- `kinds`: Optional subset of `["crash", "performance"]`; omitted or empty means both.
- `limit`: Optional maximum items to lease (clamped server-side, e.g. `1..10`, default `1`). Workers SHOULD pass `max(0, max_inflight - active_count)` and skip calling when `0`.
- `lease_seconds`: Optional requested lease TTL in seconds (clamped server-side, e.g. `60..7200`, default `3600`).

Server semantics:
- Atomically select up to `limit` items whose state is `pending` (with `run_after <= now`) or `claimed` with `lease_until <= now`, using `FOR UPDATE SKIP LOCKED` (or equivalent) so concurrent pollers never double-claim.
- For `crash` items with asynchronous symbolication, servers SHOULD withhold items while symbolication is still `waiting`, offering them once symbolication is `done` or `failed` (or absent when no frames lie in the executable).
- Servers MUST retire poison-pill items whose leases have expired/released at least `max_attempts` (recommended: `3`) times to `dismissed` (`resolution = "failed"`).
- Each claimed item receives a fresh opaque `claim_id` (32 lowercase hex digits) and increments `attempts`.
- Subsequent occurrences of a crash signature whose row is already `done` or `dismissed` MUST NOT reset its state back to `pending`.

Response body (`200`):

```json
{
  "items": [
    {
      "kind": "crash",
      "key": "<opaque-key>",
      "claim_id": "<32-hex>",
      "lease_until": 1735500000,
      "version": "1.2.3",
      "target": "macos-arm64",
      "commit": "0123456789abcdef...",
      "channel": "stable",
      "process": "app",
      "system": {
        "os": "macos",
        "arch": "arm64",
        "gpu": "Apple M3"
      },
      "log": "<bounded log tail>",
      "crash": {
        "thread": "main",
        "message": "index out of bounds: the len is 12 but the index is 15",
        "location": "src/grid.rs:88:5",
        "image_base": "0x100000000",
        "frames": ["0x100001234"],
        "symbolication": {
          "state": "done",
          "debug_file": "app",
          "frames": [
            [
              {
                "function": "app::grid::Grid::resize",
                "file": "src/grid.rs",
                "line": 88,
                "column": 5,
                "kind": "app",
                "crate": "app"
              }
            ]
          ],
          "analysis": {
            "summary": "app::grid::Grid::resize (src/grid.rs:88:5); 12 of 12 frames resolved",
            "culprit": {
              "function": "app::grid::Grid::resize",
              "file": "src/grid.rs",
              "line": 88,
              "column": 5,
              "kind": "app",
              "crate": "app"
            },
            "culprit_frame": 0,
            "in_image": 12,
            "resolved": 12,
            "crates": ["app"]
          }
        }
      }
    },
    {
      "kind": "performance",
      "key": "<opaque-key>",
      "claim_id": "<32-hex>",
      "lease_until": 1735500000,
      "version": "1.2.3",
      "target": "macos-arm64",
      "commit": "0123456789abcdef...",
      "channel": "stable",
      "process": "app",
      "system": {
        "os": "macos",
        "arch": "arm64",
        "gpu": "Apple M3"
      },
      "log": "<bounded log tail>",
      "performance": {
        "trace_ms": 20000,
        "trace_bytes": 148200
      }
    }
  ]
}
```

### 4.2 Download Performance Trace

`GET {base_url}/items/performance/{key}/trace.json.gz`

- Returns `200` with `Content-Type: application/gzip` containing a Chrome Trace Event Format JSON document (`[{event}, ...]` or `{"traceEvents": [...]}`).
- Returns `404` if the item or trace does not exist, or `422` if the trace fails format validation.

### 4.3 Renew Lease (Heartbeat)

`POST {base_url}/items/{kind}/{key}/heartbeat`

Request body:

```json
{
  "claim_id": "<32-hex>",
  "lease_seconds": 3600
}
```

Response (`200`): `{"lease_until": 1735503600}`
Response (`409`): `{"error": "claim_lost"}` if the item is no longer claimed by `claim_id`.

Workers MAY test endpoint reachability and bearer authentication without claiming work by sending a heartbeat for the reserved probe key (`POST {base_url}/items/crash/{key}/heartbeat` with a `key` of 64 zeroes and a `claim_id` of 32 zeroes): `409` confirms valid routing and authentication, while `401` indicates an invalid token and `404` indicates an unknown or disabled endpoint.

### 4.4 Mark Complete or Dismissed

`POST {base_url}/items/{kind}/{key}/complete`

Request body:

```json
{
  "claim_id": "<32-hex>",
  "status": "done",
  "resolution": "pr_opened",
  "pr_url": "https://github.com/org/repo/pull/123",
  "note": ""
}
```

- `status`: `"done"` or `"dismissed"`.
- `resolution`: One of `"pr_opened"`, `"already_fixed"`, `"duplicate"`, `"unreproducible"`, `"not_actionable"`, `"failed"`.
- `pr_url`: Optional `http(s)://` PR URL (≤512 bytes); empty when no PR was opened.
- `note`: Optional short technical note (≤512 bytes).

Idempotency:
- If the item is already `done` or `dismissed`, the server MUST return `200 {"ok": true}`.
- If `claim_id` matches, OR the item's lease has already expired without another worker claiming it, the server transitions it to `status` and returns `200 {"ok": true}`.
- If a different active `claim_id` holds an unexpired lease, the server returns `409 {"error": "claim_lost"}`.

Workers MUST persist pending acknowledgements locally (e.g. in SQLite `pending_ack` state) and retry until the backend returns `200` (or `404`/`409`).

### 4.5 Release Claim for Retry

`POST {base_url}/items/{kind}/{key}/release`

Request body:

```json
{
  "claim_id": "<32-hex>",
  "retry_after_seconds": 300,
  "note": "transient runner error"
}
```

Returns the item to `pending` with `run_after = now + retry_after_seconds` (or marks it `dismissed` with `resolution = "failed"` if `attempts >= max_attempts`).

## 5. `robomp` Configuration

Configure live per repository in the console under **Setup → Intake** (`/setup#intake`), or declaratively in `robomp.toml`:

```toml
[repos."org/app".intake]
enabled = true
url_env = "ROBOMP_INTAKE_URL"          # env var holding opaque {base_url}
token_env = "ROBOMP_INTAKE_TOKEN"      # env var holding scoped bearer token
kinds = ["crash", "performance"]
poll_interval_seconds = 300
heartbeat_interval_seconds = 300
lease_seconds = 3600
max_inflight = 1
draft_pr = false
```

For multi-repo deployments serving multiple intake scopes from one process, point each repo at distinct `url_env` / `token_env` names (e.g. `ROBOMP_INTAKE_URL_APP_A` / `ROBOMP_INTAKE_TOKEN_APP_A`).
