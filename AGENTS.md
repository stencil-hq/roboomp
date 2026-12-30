# Repository Guidelines

## Project Overview

`robomp` is a standalone, self-hosted GitHub/Forgejo triage, fix, PR-review and release-sentinel bot (configured per repo via operator-owned `robomp.toml`) that drives [`omp --mode rpc`](https://github.com/can1357/oh-my-pi) as a subprocess. On every issue opened in an allowlisted repository it classifies the issue, applies labels, then branches into one of: reproduce → fix → PR (`bug` / `documentation`), single-comment answer (`question`), single thoughtful comment (`enhancement` / `proposal`, or implement → PR when listed in `[triage] auto_pr_types`), brief comment (`invalid`), or comment-and-close (`duplicate`). Follow-up comments and PR review comments resume the same omp session so the agent keeps its prior reasoning. If the orchestrator restarts mid-task, the dispatcher resumes the same session via `omp --continue` from the per-issue `session_dir`, so an interrupted task re-enters its prior reasoning instead of restarting from scratch. The orchestrator runs as a single FastAPI process inside Docker with SQLite-backed durable event state.

## Architecture & Data Flow

Webhook → durable queue → async dispatcher → per-issue git checkout → omp RPC subprocess + host tools.

1. `POST /webhook/github` — HMAC-SHA256 verified against `GITHUB_WEBHOOK_SECRET` (`server.py` + `github_events.verify_signature`). Bad signature returns `401`.
2. `github_events.route()` decides one of `triage_issue` / `handle_comment` / `handle_pr_conversation` / `handle_review` / `handle_release_ci` / `cleanup_workspace` / `skip`. Bot-authored issue/PR events (`*[bot]`, `user.type == "Bot"`, configured `bot_login`) are dropped; `workflow_run` release verdicts are routed before that guard because repair pushes use the bot account.
3. `db.record_event()` inserts the event with `INSERT OR IGNORE` on `X-GitHub-Delivery` (dedup). Endpoint returns `202`.
4. `queue.WorkerPool._dispatch_loop` atomically claims `state='queued'` rows under `BEGIN IMMEDIATE`, guarded by an in-process `_inflight` set keyed by `issue_key`. Issue work serializes per issue; release work serializes per repo under `<repo>#release`. Cap: `ROBOMP_MAX_CONCURRENCY` (default 8).
5. `sandbox.SandboxManager.ensure_workspace()` produces issue checkouts at `/data/workspaces/<owner>__<repo>__<n>/repo` on deterministic `farm/<8hex>/<slug>` branches. `ensure_release_workspace()` reuses `<owner>__<repo>__release/repo` on the default branch with a per-tag session.
6. `tasks.*` dispatchers build `TaskInputs` and call `worker.run_task()` which spawns `omp --mode rpc` with `cwd=worktree` (a contributor's PR head: from an empty root-owned directory with `--cwd=worktree --untrusted-project`, see `agent_launch.py`), persistent `session_dir`, and a randomly-picked task-appropriate model pool. Existing `<session_dir>/*.jsonl` resumes with `--continue`.
7. Inside the subprocess the agent uses **built-in omp tools** (read/edit/write/bash/lsp; on a contributor's PR head only `todo`, with `read_file`/`search_files`/`list_files`/`run_code` as host tools instead) and **host tools** from `host_tools.py` (the only surface allowed to mutate GitHub or write audit rows).
8. Success → event `state='done'`. Exception → `state='failed'` with a credential-redacted traceback in `events.last_error`. The `_inflight` slot is released either way.

## Caching

README.md, "Build system & caching", lists every cache and how to set up the compile cache. The rules code here must keep:

- What a contributor's pull request writes never reaches a cache another run reads. `sandbox._prepare_slot_runtime_env` gives such runs private directories, except shared ones whose `pr_check` passed (`host_tools._open_shared_caches`); those are readable through file modes, never writable.
- `follow.py` output is trusted by every run. It runs in its own container, as a user no slot has, without credentials, and reads nothing agents can write.
- Every cache has a limit. A new one needs one too: `max_gb`, `max_bytes`, or the tool's own.

## Key Directories

- `src/robomp/` — package (see "Important Files").
- `src/robomp/prompts/` — bundled Mustache-style templates plus `host_tools.toml` / `todo_phases.toml`, shipped as package data. Operators layer their own prompt dirs on top (see `persona.py`).
- `src/robomp/proxy/` — `gh-proxy` sidecar (`python -m robomp.proxy`), the only process holding the forge PAT.
- `src/robomp/static/` — built SolidJS dashboard bundle (output of `web/`).
- `web/` — Vite + SolidJS dashboard source.
- `examples/` — reference profiles: `python-uv/`, `rust-cargo/`, `oh-my-pi/` (with prompt fragments and derived `Dockerfile`).
- `tests/` — pytest suite. `test_worker_smoke.py` is gated on `ROBOMP_INTEGRATION=1`.
- `data/` — runtime state (sqlite + WAL, `workspaces/`, `logs/`). Never committed.

## Development Commands

Standalone repo; Python via `uv`, frontend via `bun`:

```
uv sync --extra dev
uv run pytest                                # unit suite
ROBOMP_INTEGRATION=1 uv run pytest tests/test_worker_smoke.py   # needs omp on PATH
uv run ruff check . && uv run ruff format .
uv run robomp config check                   # validate robomp.toml
uv run robomp provision                      # toolchains (mise), gateway models.yml, home files
uv run robomp doctor --online                # diagnostics incl. forge + gateway reachability
uv run robomp labels sync --dry-run          # preview taxonomy label changes
uv run robomp cache warm                     # build missing artifact caches
uv run robomp cache follow owner/repo --once # fill the compile cache from the default branch
uv run robomp serve
```

Frontend:

```
bun --cwd=web run dev:mock       # mock console API on :8080 (MOCK_PORT, MOCK_AUTOLOGIN=1 unlocked, MOCK_OPEN=1 no token; token mock-token)
bun --cwd=web run dev            # vite dev server, proxies /api to ROBOMP_DEV_API (default http://127.0.0.1:8080)
bun --cwd=web run build          # emits src/robomp/static/
bun --cwd=web run test
bun --cwd=web run check:types
```

Docker (two containers: `robomp` + `gh-proxy`):

```
docker compose up -d --build
docker compose logs -f robomp
docker compose exec robomp robomp triage owner/repo#N
docker compose exec robomp robomp replay <delivery_id>
docker compose exec robomp robomp status
docker compose exec robomp robomp cleanup owner/repo#N
```

HTTP inspection: `curl http://localhost:8080/{healthz,readyz,events,issues,releases}`.

## Code Conventions & Common Patterns

- **Python ≥3.11**, container is 3.12-slim. `from __future__ import annotations` is the norm; type hints are mandatory on public functions.
- **Records**: prefer `@dataclass(slots=True, frozen=True)` for immutable value types (see `github_client.IssueInfo`, `sandbox.Workspace`, `db.EventRow`).
- **Async style**: FastAPI handlers and `queue.WorkerPool` are async. `worker.run_task` is **synchronous** and runs in a worker thread because `omp-rpc` is blocking — keep it that way; don't try to async it. CLI commands wrap with `asyncio.run`.
- **Config**: `pydantic-settings` `Settings` in `config.py` with `ROBOMP_*` env prefix (e.g. `ROBOMP_MAX_CONCURRENCY`, `ROBOMP_REPO_ALLOWLIST`). Access only via `get_settings()` (`@cache` singleton). Tests must call `reset_settings_cache()` after mutating env.
- **Dependency injection**: pass `Settings`, `Database`, `GitHubClient`, `SandboxManager` explicitly into `create_app()`, `WorkerPool`, and `ToolBindings`. No module-level globals other than the singleton accessors (`get_settings`, `get_database`).
- **State**: SQLite (`db.Database`) is the source of truth for `events`, `issues`, `releases`, and `tool_calls`. Release rows transition through `awaiting_ci` / `fixing` / `green` / `failed` / `superseded`. Thread-safe via an internal `_lock`; `BEGIN IMMEDIATE` for claim contention. In-memory state is only the `_inflight` set in `WorkerPool`.
- **Error handling**: custom exception types (`GitHubError` with `retry_after`, `GitCommandError`, `InvalidIssueRef`, `RpcCommandError`). `sandbox.redact_credentials()` strips `user:pass@` from any URL before it lands in logs, audit rows, or exception messages. `redaction.Redactor` replaces the secrets robomp holds: `Database` applies it to `last_error` and `tool_calls` when storing them, the console to traces and logs when reading them. Redact before cutting text, never after. **Never** include credentialed URLs in error strings.
- **Logging**: structured JSON via `logging_config.JsonFormatter`. Use `logger.info("event", extra={...})`; do not collide with `_RESERVED` keys. Configure once via `configure_logging()`.
- **Host tools** (`host_tools.py`): every tool is built from a per-task `ToolBindings` closure and audits through `_audit()` into `tool_calls`. Audit only ever sees agent-supplied args, never internal credentials. New tools follow the same pattern: validate args → call `GitHubClient` / `SandboxManager` → return structured dict → audit.
- **Naming**: snake_case for everything Python; module names singular nouns; test files `test_<module>.py`; test functions `test_<action>_<condition>`.
- **Prompt slots**: standard fragments `philosophy` (injected into BOTH `system_append.md` and `system_append_pr_review.md`), `merit_gate`, `triage_rules`, `pr_review_rubric`, `release_notes`; exposed as `{{custom.<name>}}`. `persona.validate_prompts(profile)` checks them.
- **Prompts**: bundled templates in `src/robomp/prompts/`. `persona.py` resolves `<name>` from the first operator prompt dir (repo → profile → global) else the bundle, appends every `<stem>.append.md`, deep-merges `host_tools.toml`, replaces task kinds from `todo_phases.toml`, and exposes `fragments/<name>.md` as `{{custom.<name>}}`. Repo policy (`gates`, `triage`, `pr_review`, `pr_template`) is in scope for every template.
- **Repo policy**: never hardcode repo-specific commands, labels or toolchains; add a field to `repo_config.py` and read it from the resolved `RepoProfile`. Policy comes only from operator-owned `robomp.toml`, never from the target repo.

## Important Files

- `src/robomp/server.py` — FastAPI app, `/webhook/github`, `/healthz`, `/readyz`, `/events`, `/issues`, `/releases`, manual triage/replay endpoints, dashboard at `/`.
- `src/robomp/queue.py` — `WorkerPool` dispatcher and `_inflight` serialization.
- `src/robomp/tasks.py` — issue/PR handlers plus `handle_release_ci`.
- `src/robomp/worker.py` — synchronous omp RPC driver, prompt assembly via `persona`.
- `src/robomp/persona.py` — layered template loader/renderer (overrides, `.append.md`, TOML merges, fragments).
- `src/robomp/repo_config.py` — `robomp.toml` schema: global sections, `[profiles.*]`, `[repos.*]`, resolved `RepoProfile` (workspace, gates, artifact caches, triage, pr_review, pr_template, release, prompts).
- `src/robomp/repo_config.py` (cont.) — `ManifestSet` / `load_manifests()`: several manifests in one deployment, validated for conflicts; one `Lane` (capacity = manifest `[runtime].max_concurrency`) per manifest, enforced by `WorkerPool` via `Database.claim_next_event(exclude_repos=...)`.
- `src/robomp/artifact_cache.py` — content-keyed `[[artifact_caches]]` restore/store.
- `src/robomp/init_cmd.py` — `robomp init` scaffolder.
- `src/robomp/builtin_profiles.py` — `builtin:python-uv`, `builtin:rust-cargo`, `builtin:node-bun`, `builtin:go` presets usable via `profile` / `extends`.
- `src/robomp/provision.py` — `robomp provision`: `provision_all()` installs `[toolchains]` via mise into `/data/toolchains`, renders `[gateway]` into omp `models.yml`, stages `workspace.home_files`; `toolchain_path_entries()` builds PATH.
- `src/robomp/agent_network.py` — the private addresses the entrypoint's firewall lets agents reach: their model gateway. `Settings.console_open` opens the console without a token only behind that firewall.
- `src/robomp/gateway_relay.py` — loopback relay (`GatewayRelay`) to a `[gateway]` with a `token_env`: agents get a per-run token from `agent_access()`, never the gateway's. Whatever launches omp wraps it in `agent_access()`.
- `src/robomp/doctor.py` — `robomp doctor [--online]` diagnostics (config, toolchains, prompts, caches; forge + gateway when online).
- `src/robomp/labels_sync.py` — `robomp labels sync [--dry-run]`: ensures taxonomy labels via `GitHubBackend.ensure_repo_label`.
- `src/robomp/host_tools.py` — audited forge/git tools, gate execution (`skip_gates`), release tools.
- `src/robomp/sandbox.py` / `slot_pool.py` — worktree lifecycle, caches, bootstrap, UID slot isolation, credential redaction.
- `src/robomp/github_backend.py` / `github_client.py` / `proxy_client.py` / `proxy_hmac.py` — forge access (direct or via gh-proxy).
- Image publishing — `gh_open_pr` / `gh_post_comment` upload worktree images referenced in the body via `GitHubBackend.upload_image` (proxy `POST /gh/v1/upload_image`) as GitHub user attachments (`uploads.github.com/user-attachments/assets`) and rewrite the links.
- `src/robomp/github_events.py` — routing and HMAC verification.
- `src/robomp/routing.py` — `route_event()`, the one decision for webhooks and operator retries, and `retry_event()`. A handler whose feature has a per-repo switch checks it again, since the switch may change while an event waits.
- `src/robomp/db.py` — sqlite schema and DAOs.
- `src/robomp/config.py` — `Settings` model (`ROBOMP_*` env + `robomp.toml` global sections) and `get_settings()`.
- `src/robomp/cli.py` — Click CLI (`init`, `config check`, `provision`, `doctor`, `labels sync`, `cache warm`, `serve`, `triage`, `replay`, `status`, `cleanup`).
- `src/robomp/dashboard.py` — dashboard HTML shell + `__ROBOMP_CONFIG__` injection.
- `pyproject.toml` — packaging, ruff and pytest config.
- `Dockerfile` — multi-target: `base` (robomp + prebuilt `omp` + `mise`, published as `ghcr.io/stencil-hq/roboomp:latest`) and `dev` (+ C/native headers, `:dev`). Target toolchains come from `[toolchains]`, not derived images.
- `entrypoint.sh` — runs `robomp provision`, then the requested command.
- `docker-compose.yml` — local-build hardened `robomp` + `gh-proxy` deployment; `docker-compose.dist.yml` — same on the published GHCR image with the shared `./config:/config:ro` mount (`/config/robomp.toml` auto-discovered) and healthchecks.
- `.github/workflows/release.yml` — builds and pushes both image targets to GHCR.
- `examples/` — `python-uv`, `rust-cargo`, `oh-my-pi` (zero-Dockerfile `compose.yml`, philosophy fragment).
- `.env.example` — authoritative list of required runtime env vars.
- `README.md` — full architecture + operational reference. Authoritative for end-to-end flow, host-tool spec, security posture, and configuration reference.

## Runtime/Tooling Preferences

- **Python**: 3.11+ source target, 3.12 in container. Setuptools src layout (`pyproject.toml` `[tool.setuptools] package-dir = { "" = "src" }`).
- **Package manager**: `uv` (pip-installable too).
- **Task runner**: none; call `uv run …`, `bun --cwd=web run …`, `docker compose …` directly.
- **Container runtime**: Docker Compose v2. The base image ships `omp`; target-repo toolchains go in a derived `FROM robomp:latest` image, never in the base.
- **Required env** (set in `.env`, see `.env.example`): `GITHUB_WEBHOOK_SECRET`, `ROBOMP_BOT_LOGIN`, `ROBOMP_GIT_AUTHOR_NAME`, `ROBOMP_GIT_AUTHOR_EMAIL`, `ROBOMP_REPO_ALLOWLIST`, plus model knobs (`ROBOMP_MODEL`, `ROBOMP_THINKING`, optional `ROBOMP_PROVIDER`) and rate-limit / concurrency / timeout overrides. Set `ROBOMP_BOT_LOGIN` to the lowercase mention handle (`roboomp` in production, no leading `@` or `[bot]`; config normalizes common variants). `ROBOMP_MAINTAINER_LOGINS` is optional comma-separated bare logins (`@`/`[bot]` optional, case-insensitive) for non-owner implementation authorizers. **GitHub auth is mode-exclusive**: either set `ROBOMP_GH_PROXY_URL` + `ROBOMP_GH_PROXY_HMAC_KEY` (gh-proxy mode; PAT lives only in the sidecar container — the bundled compose default), or set `GITHUB_TOKEN` directly (single-process PAT mode). `Settings._validate_proxy_or_pat` rejects a `.env` that sets both.
- **Forbidden**: no docker-in-docker, no service containers beyond `robomp` + `gh-proxy`, no new background workers outside `WorkerPool`. The container itself is the isolation boundary; per-issue isolation is the git worktree.

## Testing & QA

- **Framework**: `pytest` with `asyncio_mode = "auto"` (`pyproject.toml`). HTTP mocking with `httpx.MockTransport`; `respx` is available but only `MockTransport` is used in-tree — match that style.
- **Fixtures** (`tests/conftest.py`):
  - `env` — `monkeypatch`-sets all required `ROBOMP_*` env vars and calls `reset_settings_cache()` before/after.
  - `settings` — invokes `ensure_paths()` for sqlite/workspace dirs.
  - `db` — isolated `tmp_path/test.sqlite` `Database`; tests must `database.close()` in teardown when bypassing this.
- **Isolation rules**: any test mutating env via `monkeypatch.setenv` MUST also call `reset_settings_cache()` to invalidate the `@cache`d `get_settings()`.
- **Async tests**: `test_github_client.py` and `test_host_tools.py` spin custom event loops in background threads to bridge sync-style tests with async client code. Prefer `pytest-asyncio` `auto` mode (`async def test_*`) for new tests; only fall back to the loop helpers if matching the surrounding file's style.
- **Mocking**: never patch internals; inject test doubles via `httpx.MockTransport` for HTTP and via the `db` / `tmp_path` fixtures for storage. Sandbox tests use a real local bare repo as the upstream.
- **Integration**: `tests/test_worker_smoke.py` is gated by `ROBOMP_INTEGRATION=1` (uses `pytestmark.skipif`) and needs `omp` on `PATH`. Don't enable it in the default `uv run pytest` run.
- **Coverage expectation**: ~80 unit tests currently. New code with a control-flow branch needs a test covering it; new host tools need at minimum a happy path + one validation-failure path mirroring `test_host_tools.py`. Test logical behavior (assertions on observable effects in DB / HTTP requests), not literal strings or default config values.
