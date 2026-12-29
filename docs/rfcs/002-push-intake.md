# RFC 002: Push Intake for Profile Digests

An application that profiles itself in the background sends `robomp` a digest of where its time went, a couple of times a day. `robomp` turns a digest into one agent run that looks for something worth optimizing.

[RFC 001](001-intake-protocol.md) is for a backend that collects items from many machines, which `robomp` pulls and acknowledges. This one is for a developer's own machines: there is no backend, the application talks to `robomp` directly, and nothing is acknowledged beyond the HTTP response.

## 1. Request

`POST {endpoint}`, where the operator configures `endpoint` in the application as a complete URL. For `robomp` it is `http(s)://<host>/intake/<owner>/<repo>`; senders MUST treat it as opaque.

Headers: `Authorization: Bearer <token>` and `Content-Type: application/json`.

```json
{
  "v": 1,
  "id": "9f86d081884c7d659a2feaa0c55ad015",
  "app": "my-app",
  "build": "1.4.2 (3f2a91c)",
  "target": "macos-arm64",
  "since": 1767000000,
  "until": 1767043200,
  "report": "# Where the time went\n\n| Function | Self | ..."
}
```

| Field | Meaning |
| --- | --- |
| `v` | `1` |
| `id` | 32 lowercase hex characters, random per digest and the same for every retry of it |
| `app` | The application, at most 64 characters |
| `build` | The running build, at most 128 characters; the report names others it covers |
| `target` | `<os>-<arch>`, at most 64 characters |
| `since`, `until` | Unix seconds of the oldest and newest sample the report covers |
| `report` | Markdown, at most 128 KiB |

The report contains aggregates only: functions, source locations within the application, thread names, times and counts. It MUST NOT contain what the user was working on: document or command text, project paths, environment variables, or log lines.

## 2. Response

| Status | Meaning | Sender |
| --- | --- | --- |
| `202` | `{"status": "queued"}`, `{"status": "replaced"}` (took the place of a digest no run had started on) or `{"status": "duplicate"}` (this `id` was accepted before) | Done |
| `401` | Wrong or missing token | Give up on this digest, log it |
| `404` | Unknown repository, or it accepts no digests | Give up on this digest, log it |
| `413`, `422` | Too large, or malformed | Give up on this digest, log it |
| `429`, `5xx`, no response | Try later | Retry |

## 3. Sender Requirements

- Off unless both an endpoint and a token are configured, and only while background profiling is on.
- One digest every 12 hours per machine and profile store, however many processes or windows of the application run. The time of the last digest is kept with the profile store, so restarts do not reset it, and the claim to send is taken atomically.
- Nothing is sent when no sample was recorded since the last digest.
- A retry happens no sooner than 15 minutes later and sends the same `id`.
- Redirects are not followed: they would carry the token to another host.
- Sending happens in the background with a timeout. It never delays the application's start, work or exit, and a failure is a log line, not a message to the user.
- The token is never logged and never shown after it was entered.

## 4. Receiver

- `robomp` accepts digests for a repository whose `push_token_env` names a set environment variable, and compares the token in constant time before it reads anything else about the request.
- A digest is untrusted input to the agent, like an issue: it is size-limited, scrubbed, and presented as data.
- At most one digest waits per repository. A newer one replaces it: both describe the same recent days, and the newer one describes them better.
- A run sees what earlier digests of the repository led to, so that a hotspot that was fixed, has an open pull request, or was judged not worth changing is not picked up again.
- Pull requests that come out of a digest follow the same rules on public text as RFC 001 runs.

```toml
[repos."owner/repo".intake]
push_token_env = "ROBOMP_INTAKE_PUSH_TOKEN"
```
