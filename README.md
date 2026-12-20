# roboomp

Self-hosted GitHub / Forgejo bot that triages issues, fixes bugs, reviews pull requests and babysits releases by driving [`omp --mode rpc`](https://github.com/can1357/oh-my-pi) as a subprocess.

- **Issues** — classify, label, then: reproduce → fix → PR (`bug` / `documentation`), answer (`question`), comment (`enhancement` / `proposal` / `invalid`), or comment-and-close (`duplicate`).
- **Follow-ups** — comments and PR review comments resume the same omp session, so the agent keeps its prior reasoning; a restart resumes via `omp --continue`.
- **PR review** — ranks and labels incoming PRs (`[pr_review]`).
- **Release sentinel** (opt-in, `[release] enabled = true`) — watches CI for release commits/tags, repairs failures and retags.

Flow: webhook (HMAC-verified) → durable SQLite queue → async dispatcher → per-issue git worktree → `omp` RPC subprocess + audited host tools (the only surface allowed to mutate the forge).

## Quickstart (local, direct mode)

```sh
# the release wheel bundles the web console; omp-rpc is not on PyPI
uv tool install https://github.com/stencil-hq/roboomp/releases/download/v0.1.0/roboomp-0.1.0-py3-none-any.whl \
  --with "omp-rpc @ git+https://github.com/can1357/oh-my-pi@main#subdirectory=sdk/python/omp-rpc"
robomp init --repo owner/repo --stack python-uv
cp .env.example .env              # fill in secrets
robomp config check               # validate robomp.toml + toolchain executables
robomp serve                      # listens on :8080, webhook at /webhook/github
```

`robomp init` writes `robomp.toml`, `.env.example`, and optionally `prompts/fragments/*.md`, a `Dockerfile` and `docker-compose.yml`. Requires `omp` on `PATH`.

Point a repository webhook at `https://<host>/webhook/github` (content type JSON, secret = `GITHUB_WEBHOOK_SECRET`) with issues, issue comments, pull requests, pull request reviews/comments and (for the release sentinel) workflow runs.

## Production deployment

The shipped `docker-compose.yml` runs two hardened containers:

- **`robomp`** — orchestrator + agents. Holds no forge token: every API call and git push goes through the proxy, signed with `ROBOMP_GH_PROXY_HMAC_KEY`.
- **`gh-proxy`** — the only container with the PAT (`python -m robomp.proxy`); exposed only on the internal network.

Each concurrent task runs under its own Linux UID slot (`[sandbox] group`, `uid_base`, `isolation`), so agents cannot read each other's workspaces or the orchestrator's state. State lives in the `robomp_data` volume (`/data`).

Target-repo toolchains belong in a derived image:

```dockerfile
FROM robomp:latest
RUN apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*
# + uv / rustup / node / … as your gates and bootstrap steps require
```

```sh
docker compose up -d --build
docker compose exec robomp robomp status
```

## Configuration

Resolution of the config file: `--config`, then `ROBOMP_CONFIG`, then `./robomp.toml`.

Per-repo policy layers, later wins: global top-level tables → `[profiles.<name>]` → `[repos."owner/repo"]` (select a profile with `profile = "<name>"`). Secrets stay in `.env` (see `.env.example`); `ROBOMP_*` env vars override file values.

Global sections (not overridable per repo):

| Section | Keys |
|---|---|
| `[bot]` | `login`, `git_author_name`, `git_author_email`, `maintainers`, `reviewer_bots`, `brand_name` |
| `[github]` | `mode`, `platform`, `api_url`, `web_url`, `repo_allowlist`, `proxy_url`, `proxy_bind_host`, `proxy_bind_port`, `proxy_max_body_bytes`, `proxy_git_timeout_seconds` |
| `[agent]` | `model`, `provider`, `thinking`, `omp_command`, `max_event_history`, `task_completion_max_reminders` |
| `[runtime]` | `max_concurrency`, `task_timeout_seconds`, `task_timeout_hard_grace_seconds`, `request_timeout_seconds`, `event_max_retries`, `event_retry_delays`, `shutdown_drain_timeout_seconds`, `shutdown_kill_timeout_seconds`, `reclaim_workspace_caches` |
| `[paths]` | `workspace_root`, `sqlite_path`, `log_dir`, `agent_home_dir` |
| `[server]` | `bind_host`, `bind_port` |
| `[rate_limit]` | `window_seconds`, `default`, `contributor`, `unlimited` |
| `[question_autoclose]` | `enabled`, `hours`, `scan_seconds` |
| `[issue_index]` | `sync_seconds` |
| `[sandbox]` | `group`, `uid_base`, `isolation` |

Per-repo policy (global, profile or repo level): `workspace`, `gates`, `artifact_caches`, `triage`, `pr_review`, `pr_template`, `release`, `prompts`, `prompts_dir`.

**Security invariant:** `robomp.toml` and the prompt directories are operator-owned. roboomp never reads policy, gates or prompts from the target repository, so a PR cannot change what commands run or what the agent is told.

## Build system & caching

```toml
[[profiles.py.workspace.bootstrap]]      # runs before the agent starts
name = "uv-sync"
command = ["uv", "sync", "--frozen"]
when_files = ["uv.lock"]                 # only if these exist
timeout = 600
best_effort = true                       # failure does not abort the task

[[profiles.py.gates]]                    # pre-publish checks
name = "format"
command = ["uv", "run", "ruff", "format", "."]
on = ["push", "open_pr", "retag"]        # stages
mutates = true                           # output is amended into HEAD
when_files = ["pyproject.toml"]          # also: when_package_json_script
timeout = 600
```

Read-only gates (`mutates = false`) block publishing on failure. The agent may pass `skip_checks` to a publishing host tool for breakage it did not cause; that is recorded in the audit log.

`[workspace]` also takes:

- `shared_caches = [{ name, path, env }]` — host directory shared across workspaces, exported via `env`.
- `private_caches = [{ name, relpath, env }]` — per-workspace directory (safe across UID slots).
- `reclaim_dirs` / `reclaim_max_depth` — directories deleted when a workspace is released.
- `env` — extra environment for bootstrap, gates and the agent.

`[[artifact_caches]]` restore expensive build outputs keyed by file content:

```toml
[[profiles.rs.artifact_caches]]
name = "natives"
key_paths = ["crates/", "Cargo.lock"]
output_dir = "target/release"
required_globs = ["*.node"]              # also: required_files
include_target_triple = true
max_entries_per_repo = 8
max_bytes = 4294967296
```

## Prompt & taxonomy customization

**Tier 1 — additive.** `prompts/fragments/<name>.md` is exposed to every template as `{{custom.<name>}}` (inline overrides: `[prompts] fragments = { name = "…" }`). `<dir>/<template>.append.md` appends to a bundled template.

**Tier 2 — overrides.** `<dir>/<template>.md` replaces the bundled template (first match across repo → profile → global prompt dirs). `host_tools.toml` deep-merges tables; `todo_phases.toml` replaces whole task kinds.

Templates use `{{dotted.path}}` and `{{#if …}}…{{else}}…{{/if}}` and see `default_branch`, `gates`, `triage`, `pr_review`, `pr_template`.

Taxonomy:

- `[triage]` — `primary_types`, `auto_pr_types`, `priority_required_types`, `priority_labels`, `area_labels`, `platform_labels`, `custom_dimensions.<name> = { prefix, parent_label, description }`, `triaged_label`, `needs_info_label`, `duplicate_label` (`""` disables a label).
- `[pr_review]` — `enabled`, `skip_bots`, `rank_labels`, `type_labels`, `area_labels`, `triaged_label`, `custom_dimensions`.
- `[pr_template]` — `required_sections`, `require_closing_keyword`, `branch_prefix`.
- `[release]` — `enabled`, `commit_prefix`, `tag_prefix`, `max_rounds`, `task_timeout_seconds`, `models`.

## Reference profiles

- `examples/python-uv/` — uv + ruff + pytest.
- `examples/rust-cargo/` — cargo fmt / clippy / test.
- `examples/oh-my-pi/` — full monorepo setup: Bun + Rust natives, artifact caches, prompt fragments and a derived `Dockerfile`.

Copy the `[profiles.*]` block into your `robomp.toml` and point `[repos."owner/repo"]` at it.

## CLI

| Command | Purpose |
|---|---|
| `robomp init` | Scaffold config, `.env.example`, fragments, Docker files |
| `robomp config check [--json]` | Validate config and resolved per-repo profiles |
| `robomp serve` | Run the webhook server and worker pool |
| `robomp triage owner/repo#N` | Enqueue a manual triage |
| `robomp replay <delivery_id>` | Re-run a recorded webhook delivery |
| `robomp status` | Queue / issue summary |
| `robomp cleanup owner/repo#N` | Drop a workspace |

Global option: `--config PATH`.

## HTTP endpoints

`POST /webhook/github` (HMAC-SHA256; bad signature → `401`, accepted → `202`, deduplicated on delivery ID), `GET /healthz`, `/readyz`, `/events`, `/issues`, `/releases`, and the dashboard at `/`.

## Security posture

- Webhooks are HMAC-verified; bot-authored events are ignored.
- In proxy mode the PAT never enters the agent container.
- Agents run in per-task UID slots and per-issue worktrees; only audited host tools touch the forge.
- Credentials are redacted from logs, audit rows and errors.
- Per-author rate limits (`[rate_limit]`); maintainers (`[bot] maintainers`) may authorize implementations.

## Development

```sh
uv sync --extra dev
uv run pytest
uv run ruff check . && uv run ruff format .
bun --cwd=web install
bun --cwd=web run build        # emits src/robomp/static/
bun --cwd=web run test
bun --cwd=web run check:types
```

Integration smoke test: `ROBOMP_INTEGRATION=1 uv run pytest tests/test_worker_smoke.py` (needs `omp` on `PATH`).
