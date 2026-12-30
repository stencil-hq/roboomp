<p align="center">
  <img src="assets/roboomp.svg" width="120" alt="roboomp logo: a robot head with omp's π for a mouth">
</p>

<h1 align="center">roboomp</h1>

Self-hosted GitHub / Forgejo bot that triages issues, fixes bugs, reviews pull requests and tracks release CI by driving [`omp --mode rpc`](https://github.com/can1357/oh-my-pi) as a subprocess.

- **Issues** — classify, label, then: reproduce → fix → PR (`bug` / `documentation`), answer (`question`), comment (`enhancement` / `proposal` / `invalid`), or comment-and-close (`duplicate`). Opt-in per repo: listing `enhancement` / `proposal` in `[repos."owner/repo".triage] auto_pr_types` makes them implement → PR instead.
- **Follow-ups** — comments and PR review comments resume the same omp session, so the agent keeps its prior reasoning; a restart resumes via `omp --continue`.
- **PR review** — ranks and labels incoming PRs (`[pr_review]`).
- **Release sentinel** (opt-in, `[release] enabled = true`) — follows CI on the commits your release tags point to and lists each release as waiting, green or failed, with the failing runs. It only watches: it starts no agent and pushes nothing.
- **Intake** (opt-in, `[intake] enabled = true`) — pulls crash backtraces and Chrome performance profiles from an operator-configured intake base URL (`ROBOMP_INTAKE_URL` + `ROBOMP_INTAKE_TOKEN`) and opens fix/optimization PRs (see [`docs/rfcs/001-intake-protocol.md`](docs/rfcs/001-intake-protocol.md)). Applications that profile themselves can also push a digest to `POST /intake/<owner>/<repo>` once `ROBOMP_INTAKE_PUSH_TOKEN` is set (see [`docs/rfcs/002-push-intake.md`](docs/rfcs/002-push-intake.md)).

Flow: webhook (HMAC-verified) → durable SQLite queue → async dispatcher → per-issue git checkout → `omp` RPC subprocess + audited host tools (the only surface allowed to mutate the forge).
## Guided install (no manifest yet)

```sh
robomp setup
# or, without installing anything but Docker:
docker run --rm -it -v "$PWD:/work" -w /work --user "$(id -u):$(id -g)" ghcr.io/stencil-hq/roboomp robomp setup
```

The wizard asks for the bot account's token, the repositories, Docker or local, and a model key or gateway. It then:

- derives the commit identity from the token and accepts the bot's pending repo invitations;
- checks write access and detects each repo's stack (`bun.lock`, `Cargo.toml`, `go.mod`, `uv.lock` / `pyproject.toml`);
- verifies the API key or gateway;
- generates the webhook and gh-proxy secrets into a `0600` `.env` (without Docker also `ROBOMP_REPLAY_TOKEN`, the console's lock);
- writes `robomp.toml` and `docker-compose.yml`;
- creates the triage labels and the repository webhooks;
- with Docker on `PATH`, offers to run `docker compose up -d`.

`robomp serve` started without any manifest exits with this hint.


## Quickstart: manifest-attached Docker distribution

Zero `Dockerfile` required — pull the prebuilt image and attach your manifest:

| Image | Contents | Use for |
|---|---|---|
| `ghcr.io/stencil-hq/roboomp:latest` | `base`: roboomp + prebuilt `omp` + `mise` | pure-script, Go, Python, Bun, Node repos |
| `ghcr.io/stencil-hq/roboomp:dev` | `dev`: `base` + C/native build headers and compilers | Rust N-API, CGO, Cython and other native builds |

One read-only mount, `./config:/config:ro`, is shared by `robomp` and `gh-proxy`:

```text
config/
├── robomp.toml        # auto-discovered at /config/robomp.toml
├── prompts/           # optional: fragments/, template overrides, *.append.md
└── agent/             # optional: /config/agent/.agent/{AGENTS.md,rules/}
```

```sh
curl -O https://raw.githubusercontent.com/stencil-hq/roboomp/main/docker-compose.dist.yml
curl -O https://raw.githubusercontent.com/stencil-hq/roboomp/main/.env.example
cp .env.example .env                       # fill in secrets + provider keys
mkdir -p config && $EDITOR config/robomp.toml   # e.g. [repos."owner/repo"] profile = "builtin:python-uv"
docker compose -f docker-compose.dist.yml up -d
docker compose -f docker-compose.dist.yml exec robomp robomp doctor --online
```

On start, `entrypoint.sh` runs `robomp provision` (toolchains, gateway `models.yml`, home files) and then `robomp serve`. Both containers ship healthchecks. See `examples/oh-my-pi/compose.yml` for a complete zero-Dockerfile deployment.

## Quickstart (local, direct mode)

```sh
# the release wheel bundles the web console; omp-rpc is not on PyPI
uv tool install https://github.com/stencil-hq/roboomp/releases/download/v0.2.0/roboomp-0.2.0-py3-none-any.whl \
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
- **`gh-proxy`** — the only container with the PAT (`python -m robomp.proxy`); exposed only on the internal network. It pushes only to `<branch_prefix>/…` branches (`[pr_template]`, default `farm`), so never to a default branch or a tag.

Each concurrent task runs under its own Linux UID slot (`[sandbox] group`, `uid_base`, `isolation`), so agents cannot read each other's workspaces or the orchestrator's state. Every checkout is a repository of its own on top of a shared clone that agents can only read; a push copies its commits into that clone, which is where the proxy pushes from. Agents can use the internet, but not roboomp's own port or any private address except a model gateway roboomp does not relay (`[gateway]` without `token_env`, or the `baseUrl`s in your own `models.yml`): the entrypoint's firewall rejects those for the slot users, which needs `cap_add: [NET_ADMIN]` (dropped before roboomp starts). The container does not start without it. DNS has to be Docker's own resolver, as on any compose network, or a public one.

A contributor's code never runs as the agent. On their pull requests the agent reads files only through tools that see the pull request's head commit and nothing else on disk. It has no shell, only the `run_code` tool, which runs commands (and first the repo's `bootstrap`) as a second user per slot, in a copy of the checkout under `/data/code`. That user is in no shared group and starts with a clean environment, so the agent's checkout, session and gateway token, other tasks and roboomp's state are closed to it. It can use the internet, but no private address: not the model gateway, the Docker host, gh-proxy, the LAN or cloud metadata. Its processes are killed after every command and the copy is deleted with the task. `home_files` stay with the agent, as they may hold credentials; set a registry mirror in the repository's own config or `[workspace.env]`, which both users get. Without slot isolation `run_code` refuses and reviews are read-only. Agents run with `--no-extensions`: a pull request's own `.omp/extensions` never load. On a contributor's pull request omp also starts outside the checkout with `--untrusted-project`, so none of the PR's MCP servers, settings, system prompts, rules, skills or context files load either. That needs an omp release newer than 19.8.14; with an older one PR reviews fail, and `robomp doctor` says so. State lives in the `robomp_data` volume (`/data`).

Target-repo toolchains are declared in `[toolchains]` and installed by `robomp provision`; no derived image is needed. Use the `:dev` image when native headers are required. Releases are published to GHCR by `.github/workflows/release.yml`; `docker-compose.dist.yml` consumes the published image, `docker-compose.yml` builds locally.

```sh
docker compose up -d --build
docker compose exec robomp robomp status
```

## Model gateway (`[gateway]`)

`[gateway]` is rendered into omp's `models.yml` by `robomp provision`. Keys: `type`, `url`, `token_env` (name of the env var holding the token), `provider`, `providers`, `discovery` (`openai-models-list` | `proxy` | `litellm` | `none`), `models`, `headers`, `models_file`.

| `type` | Use |
|---|---|
| `omp-gateway` | omp's pi-native gateway; models discovered from the gateway |
| `openai-compat` | any OpenAI-compatible endpoint (LiteLLM, vLLM, OpenRouter, …) |
| `anthropic-compat` | Anthropic-compatible endpoint |
| `omp-broker` | omp credential broker; restrict with `providers` |
| `models-file` | ship your own `models.yml` via `models_file` (e.g. under `/config`) |

```toml
[gateway]
type = "openai-compat"
url = "https://llm.internal/v1"
token_env = "LLM_GATEWAY_TOKEN"
provider = "internal"
discovery = "litellm"
```

Agents never get the value of `token_env`, since any code they run could read it. They call the gateway through a relay in roboomp (loopback port `ROBOMP_GATEWAY_RELAY_PORT`, default 8082) with a token that ends with their run; the relay passes on model calls only and adds `headers` itself. In a `models_file`, every provider that uses `token_env` needs a `baseUrl`. An `omp-broker` still hands agents the providers' access tokens, as that is its purpose; use `omp-gateway` to keep those away too.

Without `[gateway]`, omp uses direct provider API keys from `.env` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, …). Agents, and the code they run, can read those.

## Toolchains (`[toolchains]`)

```toml
[toolchains]
tools = { node = "22", bun = "1.2", python = "3.12", uv = "latest" }   # installed via mise
rustup = true                                    # rustup + toolchain from rust-toolchain.toml
prepend_shims = { python = "uv run python" }     # shadow anything on PATH
append_shims = { make = "gmake" }                # only fill gaps on PATH
```

Tools are installed by `mise` into `/data/toolchains` (`Settings.toolchains_root`) during `robomp provision` and put on the agent/gate `PATH`. A name may not appear in both shim tables. Toolchains can be set globally, per profile or per repo.

**Security invariant:** only the operator manifest decides toolchains — roboomp never trusts a PR's `.mise.toml` / `.tool-versions`.

`[workspace.home_files]` stages files into the agent's `$AGENT_HOME` (relative path → content; no `..`), e.g. `.npmrc` or `.cargo/config.toml`.

## Configuration

Resolution of the config file: `--config`, then `ROBOMP_CONFIG` (`os.pathsep`-separated list), then `./robomp.toml`, then `/config/robomp.toml`, then every `/config/*/robomp.toml` (see [Several manifests, one deployment](#several-manifests-one-deployment)).

Per-repo policy layers, later wins: global top-level tables → `[profiles.<name>]` → `[repos."owner/repo"]` (select a profile with `profile = "<name>"`). Secrets stay in `.env` (see `.env.example`); `ROBOMP_*` env vars override file values.

Global sections (not overridable per repo):

| Section | Keys |
|---|---|
| `[bot]` | `login`, `git_author_name`, `git_author_email`, `maintainers`, `reviewer_bots`, `brand_name` |
| `[github]` | `mode`, `platform`, `api_url`, `web_url`, `repo_allowlist`, `proxy_url`, `proxy_bind_host`, `proxy_bind_port`, `proxy_max_body_bytes`, `proxy_git_timeout_seconds` |
| `[agent]` | `model`, `provider`, `thinking`, `omp_command`, `max_event_history`, `task_completion_max_reminders` |
| `[runtime]` | `max_concurrency`, `task_timeout_seconds`, `task_timeout_hard_grace_seconds`, `request_timeout_seconds`, `event_max_retries`, `event_retry_delays`, `shutdown_drain_timeout_seconds`, `shutdown_kill_timeout_seconds`, `reclaim_workspace_caches` |
| `[paths]` | `workspace_root`, `sqlite_path`, `log_dir`, `agent_home_dir` |
| `[server]` | `bind_host`, `bind_port`, `gateway_relay_port` |
| `[rate_limit]` | `window_seconds`, `default`, `contributor`, `unlimited`, `pr_requests` (times an issue's author may send the bot back to its PR, default 3) |
| `[question_autoclose]` | `enabled`, `hours`, `scan_seconds` |
| `[issue_index]` | `sync_seconds` |
| `[sandbox]` | `group`, `uid_base`, `isolation` |
| `[gateway]` | see [Model gateway](#model-gateway-gateway) |

Per-repo policy (global, profile or repo level): `workspace`, `gates`, `artifact_caches`, `toolchains`, `agent`, `maintainers`, `reviewer_bots`, `triage`, `pr_review`, `pr_template`, `media`, `release`, `prompts`, `prompts_dir`.

### Images in PR and comment bodies (`[media]`)

`gh_open_pr` and `gh_post_comment` publish worktree images the body references — `![alt](path)` or `<img src="path">` with a relative path — and rewrite the links before posting. Files upload as GitHub user attachments (the storage drag-and-drop and `gh --attach` use) and link as `https://github.com/user-attachments/assets/<id>`, which renders in private repos for anyone with access. Paths must stay inside the worktree, be regular `.png`/`.jpg`/`.jpeg`/`.gif`/`.webp` files whose bytes match the extension, and fit `max_image_bytes`; otherwise the tool fails and nothing is posted. Uploads need a user token (classic or fine-grained PAT) with write access — GitHub App tokens are refused — and github.com or a ghe.com tenant; Forgejo and GitHub Enterprise Server return an error.

```toml
[media]
max_image_bytes = 8388608       # default: 8 MiB; GitHub caps images at 10 MiB
```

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
on = ["push", "open_pr"]                 # stages
mutates = true                           # output is amended into HEAD
when_files = ["pyproject.toml"]          # also: when_package_json_script
timeout = 600
```

Read-only gates (`mutates = false`) block publishing on failure. The agent may pass `skip_gates` (gate names) to a publishing host tool to bypass only the gates failing for breakage it did not cause; every other gate still runs, and each skip is recorded in the audit log.

`[workspace]` also takes:

- `shared_caches = [{ name, path, env }]` — host directory shared across workspaces, exported via `env`. Add `per_slot = true` for Cargo's target directory and other tools that chmod files they rewrite: each agent slot gets its own `slot-<uid>` subdirectory, at the cost of one copy per slot on disk. `max_gb` empties such a subdirectory after a task that left it larger. Later runs execute what is in these directories, so runs on a contributor's pull request cannot enter them and start from empty ones in their own workspace. `pr_check = "cargo fetch --locked --offline"` lets them read (never write) a directory when that command, run as the user for contributors' code, succeeds in a copy of their checkout. Older versions let them write here: after upgrading, stop roboomp and empty the shared cache directories once.
- `private_caches = [{ name, relpath, env }]` — per-workspace directory (safe across UID slots).
- `follow = { commands, env }` — what `robomp cache follow owner/repo` builds from each new default-branch commit, to fill a compile cache every agent can read. Run it as a service of its own under a user no agent has, with its own `/data`: runs trust what it writes, pull requests included. [`examples/tern`](examples/tern) sets this up for Rust with [kache](https://github.com/kunobi-ninja/kache).
- `reclaim_dirs` / `reclaim_max_depth` — directories deleted when a workspace is released.
- `env` — extra environment for bootstrap, gates and the agent.

`[[artifact_caches]]` restore expensive build outputs keyed by file content. With `build_command` (+ `build_on_miss = true`) a miss is rebuilt automatically; `robomp cache warm` prebuilds every missing cache:

```toml
[[profiles.rs.artifact_caches]]
name = "natives"
key_paths = ["crates/", "Cargo.lock"]
output_dir = "target/release"
required_globs = ["*.node"]              # also: required_files
include_target_triple = true
max_entries_per_repo = 8
max_bytes = 4294967296
build_command = ["bun", "run", "build:native"]
build_on_miss = true
```

### Which cache for what

| Cache | Shared by | Written by | Trimmed by |
|---|---|---|---|
| `shared_caches` (Cargo registry, rustup, uv) | all agents; pull requests read it if its `pr_check` passes | agents on trusted work | the tool itself |
| `shared_caches` with `per_slot` (Cargo's target directory) | later tasks on the same slot | that slot | `max_gb`, after each task |
| compile cache, main store (`follow`) | all agents and pull requests | only `robomp cache follow` | `KACHE_MAX_SIZE` |
| compile cache, slot store | later tasks on the same slot | that slot | `KACHE_MAX_SIZE` |
| `private_caches` | one workspace | its agent | released with the workspace |
| `[[artifact_caches]]` | all agents and pull requests | trusted work and `robomp cache warm` | `max_entries_per_repo`, `max_bytes` |

Anything written by a contributor's pull request stays in its workspace.

### Compile cache (Rust)

Every workspace is a new checkout, so Cargo rebuilds a whole workspace for each task even when nothing changed. [kache](https://github.com/kunobi-ninja/kache) (in the `:dev` image) stores each compiled crate under a hash of what went into it and restores it anywhere. One trusted builder fills a store from the default branch; agents read it and keep what they build themselves in a store of their own:

```toml
[[profiles.rs.workspace.shared_caches]]
name = "rustup"
path = "/data/cache/rustup"
env = "RUSTUP_HOME"
pr_check = "cargo --version"             # before cargo's: that check runs cargo

[[profiles.rs.workspace.shared_caches]]
name = "cargo"
path = "/data/cache/cargo"
env = "CARGO_HOME"
pr_check = "cargo fetch --locked --offline --target x86_64-unknown-linux-gnu"

[[profiles.rs.workspace.shared_caches]]
name = "target"
path = "/data/cache/target"
env = "CARGO_TARGET_DIR"
per_slot = true
max_gb = 40

[[profiles.rs.workspace.shared_caches]]
name = "kache"
path = "/data/cache/kache"
env = "KACHE_CACHE_DIR"
per_slot = true

[profiles.rs.workspace.env]
RUSTC_WRAPPER = "kache"
CARGO_INCREMENTAL = "0"                  # incremental builds bypass kache
KACHE_READONLY_STORE = "/data/cache/kache-main"
KACHE_MAX_SIZE = "10GiB"
KACHE_TRUST_DAEMON_EXECUTION = "1"

[profiles.rs.workspace.follow]
commands = [                             # what agents and gates compile
  "cargo clippy --workspace --all-targets --locked --keep-going",
  "cargo test --workspace --no-run --locked",
]
env = { KACHE_CACHE_DIR = "/data/cache/kache-main", KACHE_RUNTIME_DIR = "/data/kache-run", KACHE_READONLY_STORE = "", KACHE_MAX_SIZE = "100GiB" }
```

Then run `robomp cache follow owner/repo` as a service of its own, as in [`examples/tern/compose.yml`](examples/tern/compose.yml). It checks the default branch every 5 minutes (`--every`) and builds new commits from empty build directories, so that everything still in use counts as used when kache evicts the oldest entries. Give it its own `/data` and no credentials: only the store is shared with the agents, and they must not be able to write to it.

A unit is only found if everything that went into it is the same for the builder and the agent:

- **Paths**: `CARGO_HOME` and `RUSTUP_HOME` must be the same path in both containers. The checkout and the target directory may differ.
- **Toolchain**: pin `rust-src` in `rust-toolchain.toml`, as kache keys every crate by whether it is installed. One agent installing it by hand otherwise cuts everyone off from the store.
- **Source**: `env!("CARGO_MANIFEST_DIR")` ties a crate, and all crates that depend on it, to one checkout. Read the variable at run time in tests, and use relative `include_*!` paths.
- **Flags**: `follow.commands` must build with the profiles, features and `RUSTFLAGS` agents use. With `[resolver] feature-unification = "workspace"` in `.cargo/config.toml`, a `--workspace` build also covers `-p` builds, unless the profile sets `lto = "off"`: cargo passes that on to proc macros' dependencies only when it builds a proc-macro crate itself. Use `lto = false` with `rustflags = ["-Clto=off"]`.

To see how it does, run `kache report --since 1h` as a slot, with its `KACHE_CACHE_DIR`: a fresh checkout of the default branch should be above 90% hits. If it is not, build one crate with `KACHE_LOG=trace` on both sides and compare the lines containing `[key:<crate>]`; the first one that differs is the cause. Agents that edit a crate always rebuild it and what depends on it.

To reset the cache, stop the service and delete the store and the service's `/data`. Both are rebuilt.

## Profiles & multi-repo

Built-in profiles: `builtin:python-uv`, `builtin:rust-cargo`, `builtin:node-bun`, `builtin:go`. Any profile may `extends` another (built-in or yours); chains resolve base-first.

```toml
[profiles.mine]
extends = "builtin:python-uv"

[repos."owner/api"]
profile = "mine"
maintainers = ["alice"]
reviewer_bots = ["coderabbitai"]
agent = { model = "anthropic/claude-opus-5-5", thinking = "high" }
toolchains = { tools = { python = "3.13" } }

[repos."owner/legacy"]
profile = "builtin:go"
enabled = false        # keep the table, drop from the allowlist
```

Per-repo overrides: `enabled`, `agent` (`model`, `provider`, `thinking`), `maintainers`, `reviewer_bots`, `toolchains`, plus every per-repo policy section.

## Several manifests, one deployment

One roboomp process can serve several projects from separate manifests while sharing the process, gh-proxy, data volume, caches, toolchains, gateway and slot pool. List them with `ROBOMP_CONFIG=a/robomp.toml:b/robomp.toml`, or mount one directory per project and let discovery pick up every `/config/<name>/robomp.toml`:

```text
config/
├── oh-my-pi/robomp.toml   # + prompts/, …
└── tern/robomp.toml
```

- **Lanes.** Each manifest is a lane named by its top-level `name` (default: its directory name). `[runtime].max_concurrency` in a manifest caps that lane's in-flight tasks, so one busy project cannot starve the other; a manifest without it shares the pool uncapped. `ROBOMP_MAX_CONCURRENCY` is the total slot count and must be at least the sum of lane caps.
- **Missed webhooks.** GitHub does not retry a failed delivery. At startup and then every `ROBOMP_ISSUE_INDEX_SYNC_SECONDS` (default 900) robomp compares the issue and PR numbers GitHub has handed out with the deliveries it received, and queues open ones it never heard of. Missed comments, pushes and labels leave no such gap: to have failed deliveries of the last three days resent as well, give gh-proxy a `ROBOMP_WEBHOOK_TOKEN` (fine-grained, "Webhooks: read and write" on the served repos, created by an admin of them).
- **Light slots.** Issue triage and PR reviews start in `ROBOMP_LIGHT_CONCURRENCY` (default 2) extra slots that take no lane capacity and block native (Cargo) builds. Labels, answers, closes and most reviews finish there. When a triage verdict leads to a PR (`[triage] auto_pr_types`), or the agent asks for a build with `request_build_slot`, the event queues for a regular slot and continues the same session with the same model.
- **Scoped per manifest:** `[agent]` `model`/`provider`/`thinking`, `[bot]` `maintainers`/`reviewer_bots`, and every profile/repo table — they apply only to that manifest's repos.
- **Shared:** every other global key (`[bot]` login, `[github]`, `[paths]`, `[server]`, `[gateway]`, …) is deployment-wide. Manifests that set the same key must agree; startup fails naming both manifests otherwise. A repo may be declared in only one manifest, lane names must be unique, and `home_files` at the same path must have identical content.
- A single manifest behaves exactly as before.

## Repository-owned build recipes

Keep commands and artifact paths in the target repo's `.omp/robo/build.toml`:

```toml
[recipes.check]
command = ["bun", "run", "check"]

[recipes.build-native]
command = ["bun", "run", "build:native"]

[artifact_caches.native]
recipe = "build-native"
key_paths = ["crates", "Cargo.lock"]
output_dir = "native"
required_globs = ["*.node"]
```

Select recipes by name in the operator-owned `robomp.toml`:

```toml
[[repos."owner/repo".gates]]
name = "check"
recipe = "check"
on = ["push", "open_pr"]
timeout = 900

[[repos."owner/repo".artifact_caches]]
name = "native"
from_repo = true
build_on_miss = true
max_entries_per_repo = 8
```

Bootstrap steps also accept `recipe` instead of `command`. A repo recipe may declare `when_files`; gate recipes may also use `when_package_json_script`. Cache recipes are unconditional, and repo-backed caches do not use image seeds.

Roboomp resolves selected recipes from the forge's default branch before checkout; missing or invalid definitions stop the task. Unselected recipes never run. Check stages, timeouts, cache quotas and locations, and toolchain provisioning stay under operator control. Changes to `.omp/robo/` trigger the same PR refusal as prompt changes, even when repo prompts are disabled. The checkout still supplies the code a recipe runs, so PR workspaces must stay isolated and cannot publish artifact caches. The recipe and output definition are part of the artifact key; existing entries use the old key and rebuild on a miss.

## Prompt & taxonomy customization

**Tier 1 — additive.** `prompts/fragments/<name>.md` is exposed to every template as `{{custom.<name>}}` (inline overrides: `[prompts] fragments = { name = "…" }`). `<dir>/<template>.append.md` appends to a bundled template.

To let a repository maintain its own agent prompt fragments, opt in from the deployment manifest:

```toml
[repos."owner/repo".prompts]
from_default_branch = true
```

Roboomp reads `.omp/robo/<name>.md` from the forge's default branch. PR branches, alternate PR bases, and uncommitted worktree files never supply fragments. For opted-in repos, Roboomp skips PRs that change `.omp/robo/` (including renames into or out of it) and reacts 👎 instead of running an agent. Pushes to open PRs recheck this policy without scheduling a new review. Maintainers should review prompt changes themselves and protect the default branch.

For agent tasks, repo fragments override copies in `prompts/fragments/`; operator `fragments` and `fragment_files` set in the manifest still take precedence. Repositories cannot supply template or tool overrides this way.

Standard fragment slots:

| Fragment | Injected into |
|---|---|
| `philosophy.md` | project philosophy and **things to avoid** — BOTH issue triage/fix (`system_append.md`) AND PR review (`system_append_pr_review.md`) |
| `merit_gate.md` | whether a request/PR merits work |
| `triage_rules.md` | issue triage |
| `pr_review_rubric.md` | PR review ranking |

Agent-level context goes in `/config/agent/.agent/AGENTS.md` and `/config/agent/.agent/rules/`.

**Tier 2 — overrides.** `<dir>/<template>.md` replaces the bundled template (first match across repo → profile → global prompt dirs). `host_tools.toml` deep-merges tables; `todo_phases.toml` replaces whole task kinds.

Templates use `{{dotted.path}}` and `{{#if …}}…{{else}}…{{/if}}` and see `default_branch`, `gates`, `triage`, `pr_review`, `pr_template`.

Taxonomy:

- `[triage]` — `primary_types`, `auto_pr_types`, `priority_required_types`, `priority_labels`, `area_labels`, `platform_labels`, `custom_dimensions.<name> = { prefix, parent_label, description }`, `triaged_label`, `needs_info_label`, `duplicate_label` (`""` disables a label).
- `[pr_review]` — `enabled`, `skip_bots`, `rank_labels`, `type_labels`, `area_labels`, `triaged_label`, `custom_dimensions`.
- `[pr_template]` — `required_sections` (fix PRs), `feature_sections` (PRs on `enhancement` / `proposal` issues; unset = `required_sections`), `require_closing_keyword`, `branch_prefix`.
- `[release]` — `enabled`, `commit_prefix`, `tag_prefix`: a default-branch commit whose message is `<commit_prefix><version>` is a release, tagged `<tag_prefix><version>`.

## Reference profiles

- `examples/python-uv/` — extends `builtin:python-uv` (uv + ruff + pytest).
- `examples/rust-cargo/` — extends `builtin:rust-cargo` (cargo fmt / clippy / test).
- `examples/oh-my-pi/` — full monorepo setup on the `:dev` image: Bun + Rust natives via `[toolchains]`, artifact caches with `build_on_miss`, default-branch prompt fragments, a compile cache for its crates, and a zero-Dockerfile `compose.yml`.
- `examples/tern/` — `stencil-hq/tern` native GPU UI workspace: Rust 2024 nightly via `rustup` + `just` gates (fmt / boundary / clippy / test), Bun CSS/TS lint, `uv`, Go SDK, default-branch prompt fragments, and a thin `Dockerfile` adding the Mesa headless GPU layer over `:dev`.

Copy the example into `./config/` (or its `[profiles.*]` block into your `robomp.toml`) and point `[repos."owner/repo"]` at it.

## CLI

| Command | Purpose |
|---|---|
| `robomp setup` | Guided install: checks access, writes config + `.env`, creates labels and webhooks |
| `robomp init` | Scaffold config, `.env.example`, fragments, compose file |
| `robomp config check [--json]` | Validate config and resolved per-repo profiles |
| `robomp provision` | Install toolchains, render gateway `models.yml`, stage home files (run by `entrypoint.sh`) |
| `robomp doctor [--online]` | Diagnose config, toolchains, prompts and caches; `--online` also checks forge + gateway reachability |
| `robomp labels sync [--dry-run]` | Create/update the configured taxonomy labels on every repo |
| `robomp cache warm` | Build missing `[[artifact_caches]]` entries via `build_command` |
| `robomp cache follow owner/repo` | Keep a compile cache filled from the default branch (`[workspace.follow]`) |
| `robomp serve` | Run the webhook server and worker pool |
| `robomp triage owner/repo#N` | Enqueue a manual triage |
| `robomp replay <delivery_id>` | Re-run a recorded webhook delivery, if roboomp would still act on it |
| `robomp status` | Queue / issue summary |
| `robomp cleanup owner/repo#N` | Drop a workspace |

Global option: `--config PATH`.

## HTTP endpoints

`POST /webhook/github` (HMAC-SHA256; bad signature → `401`, accepted → `202`, deduplicated on delivery ID), `GET /healthz` and `/readyz` are open. `GET /events`, `/issues`, `/releases`, `POST /replay` and the console API share the console's optional auth (below). The operator console is served at `/`.

### Operator console

The console (built from `web/`) is served at `/` and at its client routes (`/queue`, `/runs`, `/runs/<delivery>`, `/notes`, `/logs`, `/repos`, `/repos/<owner>/<name>`, `/setup`), so links deep-link.

The console and its API are open to anyone who can connect to roboomp, so publish the port only where you trust everyone, such as a tailnet or loopback. Agents and pull request code cannot connect, thanks to the firewall the container insists on; without slot isolation or outside Docker there is none, and the console admits nobody until `ROBOMP_REPLAY_TOKEN` is set (`openssl rand -hex 32`). You can also set the token to lock an open console. Then unlock it once per browser by entering the token, which roboomp exchanges for an HttpOnly, SameSite=Strict session cookie (30 days; rotating the token signs every browser out) and never puts in the page. Scripts send the token as `X-Robomp-Replay-Token` instead (`curl -H "X-Robomp-Replay-Token: $ROBOMP_REPLAY_TOKEN" http://localhost:8080/api/overview`).

Set `ROBOMP_PUBLIC_URL` (e.g. `https://robomp.example.com`) so the setup page can check and repair each repository's webhook at `<public_url>/webhook/github`; in proxy mode gh-proxy needs `ROBOMP_PUBLIC_URL` and `GITHUB_WEBHOOK_SECRET` too and only ever writes a webhook pointing there.

JSON API under `/api` (snake_case keys, timestamps as stored ISO-8601 UTC, errors as `{"detail": ...}`, list paging through an opaque `cursor` and `next_cursor`):

| Endpoint | Purpose |
|---|---|
| `GET /api/session`, `POST /api/session`, `DELETE /api/session` | Whether this browser is signed in · exchange `{"token": …}` for the session cookie · sign out |
| `GET /api/config` | Instance (brand, bot, version, start time, GitHub mode), lanes, served repos |
| `GET /api/overview` | Queued / running / 24 h counts, lanes, running runs, recent failures, hourly throughput, repo summaries |
| `GET /api/runs` | Runs newest first; filters `repo`, `state=a,b`, `kind`, `q` (delivery-id prefix, `owner/repo#N` or title), `include_skipped`. Title and kind filters scan at most 1000 rows per page; `next_cursor` continues the scan |
| `GET /api/runs/{delivery}` | One run with payload, last error, issue state and the issue's other runs |
| `GET /api/runs/{delivery}/tools` | Host-tool audit rows written during the run |
| `GET /api/runs/{delivery}/trace` | The run's omp session entries (`cursor` = last seen entry id, `tail=N` for the newest N); long text is truncated |
| `GET /api/runs/{delivery}/trace/stream` | Server-sent events: `entry` (replay, then live), `state`, `end` |
| `GET /api/runs/{delivery}/trace/{entry}` | One trace entry, untruncated |
| `POST /api/runs/{delivery}/retry` · `/cancel` · `/promote` | Requeue a finished or cancelled run (`409` with the reason when roboomp skipped the event, or would under today's config) · skip a queued run or stop a running one · move a queued run to the front of its lane |
| `POST /api/triage` | Queue an issue (`{"issue": "owner/repo#N"}` or its URL) as if just opened |
| `GET /api/queue` | Per lane: running runs and the queue in claim order |
| `GET /api/repos`, `GET /api/repos/{owner}/{name}` | Repository summaries; one repo's summary and resolved profile |
| `GET /api/repos/{owner}/{name}/items` | Open (or all) issues and PRs from the local index with roboomp's state and latest run |
| `GET /api/repos/{owner}/{name}/releases` | Release-sentinel state |
| `POST /api/repos/{owner}/{name}/backlog` | `robomp backlog` for one repo (`{"dry_run": true}` previews) |
| `GET /api/logs`, `GET /api/logs/stream` | `robomp.log.jsonl` paged backwards (filters `level`, `logger`, `repo`, `delivery`, `q`); live tail as server-sent `log` events |
| `GET /api/setup`, `POST /api/setup/check` | Setup checklist: config problems and `robomp doctor` checks; `{"online": true}` adds forge checks and per-repo access, webhook, labels, invitation and backlog checks |
| `POST /api/setup/repos/{owner}/{name}/labels` · `/webhook`, `POST /api/setup/invitations/accept` | Sync taxonomy labels (`dry_run` diff) · create or repair the webhook · accept the bot's pending invitation |

Queued runs are claimed by priority (raised by promote), then age, within each lane's capacity.

## Security posture

- Webhooks are HMAC-verified; bot-authored events are ignored.
- In proxy mode the PAT never enters the agent container.
- Agents run in per-task UID slots and per-issue checkouts; only audited host tools touch the forge.
- The console shows run traces, tool calls, errors and logs with every secret roboomp holds replaced by `<redacted:SETTING>`, and forge tokens it does not hold by `<redacted:forge token>`. Provider keys that agents hold themselves, such as `ANTHROPIC_API_KEY`, are not covered.
- Per-author rate limits (`[rate_limit]`); maintainers (`[bot] maintainers`) may authorize implementations.
- Once the bot has a PR open, only maintainers, reviewer bots and the issue's author can send it back to work on it, the author `pr_requests` times. A maintainer's word wins.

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

Console development (the SolidJS app in `web/`):

```sh
bun --cwd=web run dev:mock     # mock API on :8080 (MOCK_PORT=… to move it)
bun --cwd=web run dev          # Vite on :5173, proxies /api, /healthz, /webhook to ROBOMP_DEV_API
```

- `ROBOMP_DEV_API` (default `http://127.0.0.1:8080`) points Vite at the backend: the mock, or a real `uv run robomp serve`. Vite copies the backend's injected page config, and the proxy keeps everything same-origin, so the `robomp_console` session cookie works as in production.
- The mock's replay token is `mock-token`. `MOCK_AUTOLOGIN=1 bun --cwd=web run dev:mock` opens the console already unlocked, `MOCK_OPEN=1` needs no token at all.
- The console's components and styles come from Stencil's design system, `@stencil-hq/ui`. A compiled copy holding only what `web/src` imports lives in `web/vendor/stencil-ui`; it is generated, so never edit it. After importing another name from the package, or to pick up a newer package, run `bun --cwd=web run vendor:ui` next to a checkout of the package (`STENCIL_UI=<path to packages/ui>`, default `../scl.so/packages/ui` beside this repository) and commit the result.

Integration smoke test: `ROBOMP_INTEGRATION=1 uv run pytest tests/test_worker_smoke.py` (needs `omp` on `PATH`).
