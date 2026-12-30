"""Runtime configuration for roboomp.

Precedence (highest first): explicit init kwargs > process env > `.env` >
`robomp.toml` global tables > field defaults. `load_settings()` is the
entrypoint that reads `robomp.toml`; a bare `Settings()` is env-only.

The `robomp.toml` manifests are located via explicit paths, else
`ROBOMP_CONFIG` (env / `.env`; an `os.pathsep`-separated list, blank disables
discovery), else `/config/robomp.toml` when that file exists, else every
`/config/*/robomp.toml` (sorted). Several manifests form one `ManifestSet`
served by this deployment, one dispatch lane each.
"""

from __future__ import annotations

import os
import random
from collections.abc import Iterable
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, NoDecode, PydanticBaseSettingsSource, SettingsConfigDict

from robomp.git_ops import register_secret_env_keys
from robomp.repo_config import (
    ArtifactCacheSpec,
    FileConfig,
    GatewayConfig,
    IntakeConfig,
    Lane,
    ManifestSet,
    PolicyOverrides,
    PrReviewConfig,
    ReleaseConfig,
    RepoProfile,
    load_manifests,
)

ThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
GitHubMode = Literal["auto", "proxy", "direct"]
ForgePlatform = Literal["github", "forgejo"]

# Manifests being applied by the in-flight `load_settings()` call; read by
# `_TomlDefaultsSource` and attached by `Settings` (sources are built per
# instantiation with no hook to pass state through `Settings()`).
_LOADING_MANIFESTS: ContextVar[ManifestSet | None] = ContextVar("robomp_loading_manifests", default=None)
_EMPTY_MANIFESTS = ManifestSet((FileConfig(),))

# A slot's code user (`robomp.code_user`) is this far above the slot's own UID.
CODE_UID_OFFSET = 1000

# Auto-discovered `robomp.toml` when neither a path nor `ROBOMP_CONFIG` is
# given; when absent, every `<its dir>/*/<its name>` is discovered instead.
DEFAULT_CONFIG_PATH = Path("/config/robomp.toml")

# `robomp.toml` keys (as `Settings` field names) the gh-proxy process honours.
_PROXY_TOML_FIELDS = frozenset(
    {
        "forge_platform",
        "forge_api_url",
        "forge_web_url",
        "gh_proxy_bind_host",
        "gh_proxy_bind_port",
        "gh_proxy_max_body_bytes",
        "gh_proxy_git_timeout_seconds",
        "repo_allowlist_raw",
    }
)


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _coerce_csv(value: object) -> str:
    """TOML lists / scalars -> the comma-separated form the `*_raw` fields hold."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return str(value)


def _parse_logins(items: Iterable[str], *, strip_bot_suffix: bool = False) -> frozenset[str]:
    logins = (item.strip().lstrip("@").lower() for item in items)
    if strip_bot_suffix:
        logins = (login.removesuffix("[bot]") for login in logins)
    return frozenset(login for login in logins if login)


def _parse_model_pool(value: str | None) -> tuple[str, ...]:
    return tuple(piece.strip() for piece in (value or "").split(",") if piece.strip())


def split_config_paths(value: str) -> tuple[Path, ...]:
    """`os.pathsep`-separated manifest list -> paths (blank entries dropped)."""
    return tuple(Path(piece.strip()).expanduser() for piece in value.split(os.pathsep) if piece.strip())


def default_config_paths() -> tuple[Path, ...]:
    """`DEFAULT_CONFIG_PATH` when it is a file, else every `<its dir>/*/<its name>`, sorted."""
    if DEFAULT_CONFIG_PATH.is_file():
        return (DEFAULT_CONFIG_PATH,)
    root = DEFAULT_CONFIG_PATH.parent
    if not root.is_dir():
        return ()
    return tuple(sorted(path for path in root.glob(f"*/{DEFAULT_CONFIG_PATH.name}") if path.is_file()))


def _coerce_config_paths(value: object) -> object:
    if value is None:
        return ()
    if isinstance(value, str):
        return split_config_paths(value)
    if isinstance(value, Path):
        return (value,)
    return value


def _normalize_forge_url(value: str) -> str:
    cleaned = value.strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        raise ValueError(f"forge URL must start with http:// or https://: {value!r}")
    return cleaned


class _TomlDefaultsSource(PydanticBaseSettingsSource):
    """Lowest-precedence source: `robomp.toml` global tables, keyed by env alias
    so env / `.env` values for the same field win in the source merge.

    `only` restricts the source to those field names (gh-proxy reads a subset).
    """

    def __init__(self, settings_cls: type[BaseSettings], *, only: frozenset[str] | None = None) -> None:
        super().__init__(settings_cls)
        self._only = only

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        manifests = _LOADING_MANIFESTS.get()
        if manifests is None:
            return {}
        fields = self.settings_cls.model_fields
        return {
            (fields[name].alias or name): value
            for name, value in manifests.flat_env_defaults().items()
            if self._only is None or name in self._only
        }


class Settings(BaseSettings):
    """Strongly-typed runtime configuration.

    Loaded from process env, optionally pre-populated by `.env`; global
    defaults can come from `robomp.toml` via `load_settings()`.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Parsed `robomp.toml` manifests, attached while `load_settings()` builds
    # the instance. None for env-only deployments.
    _manifests: ManifestSet | None = PrivateAttr(default=None)
    _intake_urls: dict[str, SecretStr] = PrivateAttr(default_factory=dict)
    _intake_tokens: dict[str, SecretStr] = PrivateAttr(default_factory=dict)
    _gateway_token: SecretStr | None = PrivateAttr(default=None)

    # Paths of the `robomp.toml` manifests in effect (informational once loaded).
    config_files: Annotated[tuple[Path, ...], NoDecode] = Field((), alias="ROBOMP_CONFIG")

    # GitHub / forge access. `auto` picks gh-proxy when ROBOMP_GH_PROXY_URL is
    # set and direct PAT otherwise; `proxy` / `direct` pin the mode and reject
    # credentials belonging to the other one.
    github_mode: GitHubMode = Field("auto", alias="ROBOMP_GITHUB_MODE")
    forge_platform: ForgePlatform = Field("github", alias="ROBOMP_FORGE_PLATFORM")
    forge_api_url: str = Field("https://api.github.com", alias="ROBOMP_FORGE_API_URL")
    forge_web_url: str = Field("https://github.com", alias="ROBOMP_FORGE_WEB_URL")

    # GitHub
    # `github_token` is REQUIRED on the gh-proxy side (it holds the PAT) and
    # OPTIONAL on the orchestrator side when `gh_proxy_url` is configured —
    # the orchestrator then talks to gh-proxy over HMAC RPC and never sees
    # the PAT. Validated end-to-end in `_validate_proxy_or_pat` below.
    github_token: SecretStr | None = Field(None, alias="GITHUB_TOKEN")
    github_webhook_secret: SecretStr = Field(..., alias="GITHUB_WEBHOOK_SECRET")
    bot_login: str = Field(..., alias="ROBOMP_BOT_LOGIN")
    brand_name: str = Field("roboomp", alias="ROBOMP_BRAND_NAME")
    git_author_name: str | None = Field(None, alias="ROBOMP_GIT_AUTHOR_NAME")
    git_author_email: str = Field(..., alias="ROBOMP_GIT_AUTHOR_EMAIL")
    repo_allowlist_raw: str = Field("", alias="ROBOMP_REPO_ALLOWLIST")
    pr_review_enabled: bool = Field(True, alias="ROBOMP_PR_REVIEW_ENABLED")
    # Bot logins (e.g. Forgejo `renovate-bot` — a plain user account with no
    # `[bot]` suffix or `type: Bot`) whose PRs must never enter the review
    # queue. Comma-separated; `@` prefix optional.
    pr_review_skip_bots_raw: str = Field("", alias="ROBOMP_PR_REVIEW_SKIP_BOTS")

    # Release sentinel
    release_sentinel_enabled: bool = Field(False, alias="ROBOMP_RELEASE_SENTINEL_ENABLED")
    release_commit_prefix: str = Field("chore: bump version to ", alias="ROBOMP_RELEASE_COMMIT_PREFIX")
    release_max_rounds: int = Field(5, alias="ROBOMP_RELEASE_MAX_ROUNDS")
    release_task_timeout_seconds: float = Field(3600.0, alias="ROBOMP_RELEASE_TASK_TIMEOUT_SECONDS")
    release_model: str | None = Field(None, alias="ROBOMP_RELEASE_MODEL")

    # gh-proxy. Set BOTH to route GitHub through the proxy; leave both empty
    # to keep PAT-on-orchestrator behavior. Mixing the two (PAT + proxy) is
    # rejected to prevent silent fallback to direct GitHub access.
    gh_proxy_url: str | None = Field(None, alias="ROBOMP_GH_PROXY_URL")
    gh_proxy_hmac_key: SecretStr | None = Field(None, alias="ROBOMP_GH_PROXY_HMAC_KEY")
    # Bind address for `python -m robomp.proxy serve`. Internal-only by
    # default; gh-proxy never exposes a host port.
    gh_proxy_bind_host: str = Field("0.0.0.0", alias="ROBOMP_GH_PROXY_BIND_HOST")
    gh_proxy_bind_port: int = Field(8081, alias="ROBOMP_GH_PROXY_BIND_PORT")

    # gh-proxy: maximum request body size (bytes). Bodies larger than this
    # are rejected with 413 BEFORE the proxy reads them into memory. Tight
    # by design — every typed endpoint payload fits in a few KB.
    gh_proxy_max_body_bytes: int = Field(1 << 20, alias="ROBOMP_GH_PROXY_MAX_BODY_BYTES")
    # Hard wall-clock budget (seconds) for a single git subprocess invoked
    # by gh-proxy. Bounds how long a hung git can pin a request handler.
    gh_proxy_git_timeout_seconds: float = Field(60.0, alias="ROBOMP_GH_PROXY_GIT_TIMEOUT_SECONDS")

    # Model selection
    model: str = Field("anthropic/claude-opus-5-5", alias="ROBOMP_MODEL")
    provider: str | None = Field(None, alias="ROBOMP_PROVIDER")
    thinking_level: ThinkingLevel = Field("high", alias="ROBOMP_THINKING")

    # Runtime
    max_concurrency: int = Field(8, alias="ROBOMP_MAX_CONCURRENCY")
    # Extra slots for triage and PR reviews, without native builds; runs that need one move on to a regular slot.
    light_concurrency: int = Field(2, alias="ROBOMP_LIGHT_CONCURRENCY", ge=1)
    task_timeout_seconds: float = Field(2400.0, alias="ROBOMP_TASK_TIMEOUT_SECONDS")
    task_timeout_hard_grace_seconds: float = Field(60.0, alias="ROBOMP_TASK_TIMEOUT_HARD_GRACE_SECONDS")
    request_timeout_seconds: float = Field(120.0, alias="ROBOMP_REQUEST_TIMEOUT_SECONDS")
    # Cap on streamed agent events per RPC session. Big PRs can stream
    # 100k+ events; raise it when reviews of very large PRs abort.
    max_event_history: int = Field(50_000, alias="ROBOMP_MAX_EVENT_HISTORY", ge=1000)

    # Automatic retry of transiently-failed events. When an event handler
    # raises (and it isn't an operator cancel or a shutdown interrupt), the
    # dispatcher re-queues the delivery with escalating backoff instead of
    # giving up, so ephemeral failures (git fetch timeouts, upstream 5xx/429,
    # flaky RPC startup) self-heal. After `event_max_retries` retries the row
    # stays `failed`. `event_retry_delays_seconds` is a comma-separated backoff
    # schedule: the Nth retry waits the Nth value (last value repeats), jittered.
    # Set `event_max_retries=0` to restore fail-fast behavior.
    event_max_retries: int = Field(3, alias="ROBOMP_EVENT_MAX_RETRIES")
    event_retry_delays_raw: str = Field("30,120,600", alias="ROBOMP_EVENT_RETRY_DELAYS_SECONDS")
    # Premature-end reminder. When a `triage_issue` turn ends without the
    # agent having reached a terminal tool (`gh_open_pr`,
    # `mark_unable_to_reproduce`, `abort_task`) for a `bug`/`documentation`
    # classification, the driver sends up to this many "you stopped before
    # opening a PR — continue" reminder prompts into the same omp session.
    # Set to 0 to disable.
    task_completion_max_reminders: int = Field(2, alias="ROBOMP_TASK_COMPLETION_MAX_REMINDERS")
    omp_command: str = Field("omp", alias="ROBOMP_OMP_COMMAND")

    # Graceful shutdown (Phase B). On SIGTERM the dispatcher stops claiming
    # new work, then waits up to `drain` seconds for in-flight events to
    # complete cleanly; any still running after that get their omp
    # subprocess killed and the row left in `running` so it requeues on
    # next start. Sum of both MUST stay below the compose `stop_grace_period`.
    shutdown_drain_timeout_seconds: float = Field(25.0, alias="ROBOMP_SHUTDOWN_DRAIN_TIMEOUT_SECONDS")
    shutdown_kill_timeout_seconds: float = Field(5.0, alias="ROBOMP_SHUTDOWN_KILL_TIMEOUT_SECONDS")

    # Paths
    workspace_root: Path = Field(Path("./data/workspaces"), alias="ROBOMP_WORKSPACE_ROOT")
    sqlite_path: Path = Field(Path("./data/robomp.sqlite"), alias="ROBOMP_SQLITE_PATH")
    log_dir: Path = Field(Path("./data/logs"), alias="ROBOMP_LOG_DIR")
    # Prompt template override dir; lowest-precedence entry of every repo's
    # `RepoProfile.prompts_dirs` (after repo/profile/global `robomp.toml` dirs).
    prompts_dir: Path | None = Field(None, alias="ROBOMP_PROMPTS_DIR")
    agent_home_dir: Path | None = Field(None, alias="ROBOMP_AGENT_HOME_DIR")
    # Toolchains installed by `robomp.provision` (mise tools, rustup, shims).
    toolchains_root: Path = Field(Path("/data/toolchains"), alias="ROBOMP_TOOLCHAINS_ROOT")

    # Sandbox: per-slot unix users for agent processes.
    slot_group: str = Field("omp", alias="ROBOMP_SLOT_GROUP")
    slot_uid_base: int = Field(2001, alias="ROBOMP_SLOT_UID_BASE")
    slot_isolation: Literal["auto", "enabled", "disabled"] = Field("auto", alias="ROBOMP_SLOT_ISOLATION")

    # Server
    bind_host: str = Field("0.0.0.0", alias="ROBOMP_BIND_HOST")
    bind_port: int = Field(8080, alias="ROBOMP_BIND_PORT")
    # Loopback port of the relay through which agents reach the model gateway
    # (`robomp.gateway_relay`).
    gateway_relay_port: int = Field(8082, alias="ROBOMP_GATEWAY_RELAY_PORT")
    # gh-proxy only, see `_ProxyEnvLoader.webhook_token`.
    webhook_token: SecretStr | None = None
    # Base URL the forge reaches robomp at (e.g. https://robomp.example.com).
    # The console derives the webhook delivery URL (`<public_url>/webhook/github`)
    # from it to check and repair repository webhooks. Unset: those checks skip.
    public_url: str | None = Field(None, alias="ROBOMP_PUBLIC_URL")

    # Optional lock on the operator console (`/api/*`, `/events`, `/issues`,
    # `/releases`, `POST /replay`); see `console_open` for what happens without.
    replay_token: SecretStr | None = Field(None, alias="ROBOMP_REPLAY_TOKEN")
    # Set by the container entrypoint once its firewall keeps the slot users off
    # the console and private addresses. Not for operators.
    agent_firewall: bool = Field(False, alias="ROBOMP_AGENT_FIREWALL")

    # Per-submitter rate limiting. `window_seconds` defines the rolling window;
    # `default` is the per-window cap for unknown/first-time submitters;
    # `contributor` is the cap for accounts whose GitHub author_association is
    # `CONTRIBUTOR` (i.e. already has a merged PR). `unlimited_raw` is a
    # comma-separated allowlist of logins that bypass the limiter entirely;
    # accounts with author_association OWNER/MEMBER/COLLABORATOR also bypass.
    rate_limit_window_seconds: float = Field(3600.0, alias="ROBOMP_RATE_LIMIT_WINDOW_SECONDS")
    rate_limit_default: int = Field(3, alias="ROBOMP_RATE_LIMIT_DEFAULT")
    rate_limit_contributor: int = Field(10, alias="ROBOMP_RATE_LIMIT_CONTRIBUTOR")
    rate_limit_unlimited_raw: str = Field("", alias="ROBOMP_RATE_LIMIT_UNLIMITED")
    # How often the author of an issue may send the bot back to the pull request
    # it opened for that issue, in total. 0 leaves that to maintainers.
    rate_limit_pr_requests: int = Field(3, ge=0, alias="ROBOMP_RATE_LIMIT_PR_REQUESTS")
    # Logins (comma-separated, `@` prefix optional, case-insensitive) whose `@bot_login`
    # mentions are treated as authoritative directives. These accounts also
    # bypass rate limiting regardless of `author_association`.
    maintainer_logins_raw: str = Field("", alias="ROBOMP_MAINTAINER_LOGINS")
    # Bot logins (e.g. chatgpt-codex-connector) whose comments/reviews are
    # treated as authoritative directives without requiring an `@bot` mention.
    # Comma-separated; `@` prefix optional.
    reviewer_bots_raw: str = Field("", alias="ROBOMP_REVIEWER_BOTS")

    # Question auto-close. When the bot answers an issue classified as
    # `question`, the comment is suffixed with a 👎-to-keep-open prompt and a
    # row is scheduled in `pending_closures`. The scheduler closes the issue
    # after `question_autoclose_hours` unless the issue author downvoted the
    # comment, a human follow-up arrived, or the issue was closed externally.
    # Set `question_autoclose_enabled=False` (or hours <= 0) to disable.
    question_autoclose_enabled: bool = Field(True, alias="ROBOMP_QUESTION_AUTOCLOSE_ENABLED")
    question_autoclose_hours: float = Field(4.0, alias="ROBOMP_QUESTION_AUTOCLOSE_HOURS")
    question_autoclose_scan_seconds: float = Field(60.0, alias="ROBOMP_QUESTION_AUTOCLOSE_SCAN_SECONDS")
    # Local issue/PR search index. Webhooks keep it fresh in real time; this
    # interval controls the periodic GitHub reconcile (first pass = full
    # backfill of every allowlisted repo). <= 0 disables the reconciler —
    # `gh_search_issues` then falls back to the remote search API until the
    # repo has a sync watermark.
    issue_index_sync_seconds: float = Field(900.0, alias="ROBOMP_ISSUE_INDEX_SYNC_SECONDS")
    # Post-merge regression blame retro scanner. Walks new default-branch fix
    # commits since the last watermark so direct maintainer fixes and follow-ups
    # produce durable repo notes alongside merged PRs. <= 0 disables the loop.
    retro_scan_seconds: float = Field(900.0, alias="ROBOMP_RETRO_SCAN_SECONDS")

    # Build-output caches declared per repo via `[[artifact_caches]]` in
    # `robomp.toml`. Entries live under `<root>/<cache name>/<repo>/<key>`,
    # keyed by the git tree hashes of each cache's `key_paths`; per-cache
    # limits come from the spec. GC sweeps every configured cache on this
    # interval; <= 0 disables the periodic sweep.
    artifact_cache_root: Path = Field(Path("/data/artifact-cache"), alias="ROBOMP_ARTIFACT_CACHE_ROOT")
    artifact_cache_gc_interval_seconds: float = Field(3600.0, alias="ROBOMP_ARTIFACT_CACHE_GC_INTERVAL_SECONDS")

    # Post-run workspace cache reclamation. Between runs, `.omp-tmp`,
    # `.omp-xdg/cache` (including workspace-private caches), and any dirs
    # configured in `workspace.reclaim_dirs` can grow to multiple GB per issue.
    # When enabled, the worker strips them after every event and
    # `WorkerPool.start()` sweeps all workspaces once at boot; `bootstrap_workspace`
    # re-hydrates dependencies on the next run.
    reclaim_workspace_caches: bool = Field(True, alias="ROBOMP_RECLAIM_WORKSPACE_CACHES")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, env_settings, dotenv_settings, file_secret_settings, _TomlDefaultsSource(settings_cls))

    @field_validator("config_files", mode="before")
    @classmethod
    def _split_config_files(cls, value: object) -> object:
        return _coerce_config_paths(value)

    @field_validator("prompts_dir", "agent_home_dir", mode="before")
    @classmethod
    def _blank_path_unset(cls, value: object) -> object:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _attach_manifests(self) -> Settings:
        """Attach the manifests being loaded, check lane capacities, and capture intake env vars."""
        manifests = _LOADING_MANIFESTS.get()
        if manifests is not None:
            self._manifests = manifests
            capped = [(lane.name, lane.capacity) for lane in manifests.lanes() if lane.capacity is not None]
            total = sum(capacity for _, capacity in capped)
            if total > self.max_concurrency:
                detail = ", ".join(f"{name}={capacity}" for name, capacity in capped)
                raise ValueError(
                    f"lane capacities ({detail}) sum to {total}, above the slot pool size "
                    f"ROBOMP_MAX_CONCURRENCY={self.max_concurrency}"
                )
        self._capture_intake_env()
        self._capture_gateway_token()
        return self

    def _capture_gateway_token(self) -> None:
        """Hold `[gateway].token_env`'s value here and keep the variable itself from every child process."""
        name = self.gateway.token_env if self.gateway is not None else None
        if name is None:
            return
        register_secret_env_keys((name,))
        raw = (os.environ.get(name) or "").strip()
        self._gateway_token = SecretStr(raw) if raw else None

    @property
    def gateway_token(self) -> SecretStr | None:
        """The model gateway's own token. Only `robomp.gateway_relay` sends it; agents get a token per run."""
        return self._gateway_token

    def secret_values(self) -> dict[str, str]:
        """Every secret that is set, by the name of the setting or environment variable it came from."""
        secrets: dict[str, object] = {
            field.alias or name: getattr(self, name) for name, field in type(self).model_fields.items()
        }
        if self.gateway is not None and self.gateway.token_env is not None:
            secrets[self.gateway.token_env] = self._gateway_token
        secrets |= self._intake_urls | self._intake_tokens
        return {name: value.get_secret_value() for name, value in secrets.items() if isinstance(value, SecretStr)}

    def _capture_intake_env(self) -> None:
        """Capture intake base URLs, pull tokens and push tokens from process env into private SecretStr maps.

        Registers every referenced env var with `git_ops` so `drop_secret_env()` and child
        subprocess overlays strip both the intake base URL and token before agents run.
        """
        url_vars: set[str] = {"ROBOMP_INTAKE_URL"}
        token_vars: set[str] = {"ROBOMP_INTAKE_TOKEN"}
        push_token_vars: set[str] = {"ROBOMP_INTAKE_PUSH_TOKEN"}
        if self._manifests is not None:
            for manifest in self._manifests.manifests:
                for layers in manifest._policy_stacks(include_profiles=True):
                    # Resolve url_env / token_env declared in any profile or repo layer.
                    for layer in layers:
                        part = layer.intake
                        if part is not None:
                            url_vars.add(part.url_env)
                            token_vars.add(part.token_env)
                            push_token_vars.add(part.push_token_env)
        for key in os.environ:
            if key.startswith("ROBOMP_INTAKE_URL"):
                url_vars.add(key)
            elif key.startswith("ROBOMP_INTAKE_TOKEN"):
                token_vars.add(key)
            elif key.startswith("ROBOMP_INTAKE_PUSH_TOKEN"):
                push_token_vars.add(key)
        urls: dict[str, SecretStr] = {}
        for var in url_vars:
            raw = (os.environ.get(var) or "").strip()
            if raw:
                urls[var] = SecretStr(_normalize_forge_url(raw))
        tokens: dict[str, SecretStr] = {}
        for var in token_vars | push_token_vars:
            raw = (os.environ.get(var) or "").strip()
            if raw and var in push_token_vars and len(raw) < 32:
                raise ValueError(f"{var} must have at least 32 characters")
            if raw:
                tokens[var] = SecretStr(raw)
        self._intake_urls = urls
        self._intake_tokens = tokens
        register_secret_env_keys(url_vars | token_vars | push_token_vars)

    def intake_base_url_for_repo(self, repo: str) -> str | None:
        """Opaque intake base URL for `repo` (read from its configured `intake.url_env`)."""
        cfg: IntakeConfig = self.for_repo(repo).intake
        secret = self._intake_urls.get(cfg.url_env)
        return secret.get_secret_value() if secret is not None else None

    def intake_token_for_repo(self, repo: str) -> str | None:
        """Scoped bearer token for `repo` (read from its configured `intake.token_env`)."""
        cfg: IntakeConfig = self.for_repo(repo).intake
        secret = self._intake_tokens.get(cfg.token_env)
        return secret.get_secret_value() if secret is not None else None

    def intake_push_token_for_repo(self, repo: str) -> str | None:
        """Bearer token applications push `repo`'s profile digests with (`intake.push_token_env`); None when off."""
        secret = self._intake_tokens.get(self.for_repo(repo).intake.push_token_env)
        return secret.get_secret_value() if secret is not None else None

    def intake_env_names(self) -> frozenset[str]:
        """All env var names holding intake base URLs or bearer tokens."""
        names = set(self._intake_urls) | set(self._intake_tokens)
        names.update({"ROBOMP_INTAKE_URL", "ROBOMP_INTAKE_TOKEN", "ROBOMP_INTAKE_PUSH_TOKEN"})
        if self._manifests is not None:
            for manifest in self._manifests.manifests:
                names.update(manifest.all_intake_env_vars())
        return frozenset(names)

    def any_intake_enabled(self) -> bool:
        """Whether at least one allowlisted repo has `[intake].enabled = true`."""
        return any(self.for_repo(repo).intake.enabled for repo in self.repo_allowlist)

    @field_validator("forge_api_url", "forge_web_url", mode="after")
    @classmethod
    def _normalize_forge_urls(cls, value: str) -> str:
        return _normalize_forge_url(value)

    @field_validator("bot_login", mode="after")
    @classmethod
    def _require_bot_login(cls, value: str) -> str:
        cleaned = value.strip().removeprefix("@").lower()
        if cleaned.endswith("[bot]"):
            cleaned = cleaned[:-5]
        if not cleaned:
            raise ValueError("ROBOMP_BOT_LOGIN must be a non-empty GitHub login")
        return cleaned

    @field_validator("replay_token", mode="before")
    @classmethod
    def _blank_replay_disables(cls, value: object) -> object:
        # Treat empty/whitespace strings as unset. Without this,
        # an empty ROBOMP_REPLAY_TOKEN becomes SecretStr("") which the server
        # would happily compare against an empty X-Robomp-Replay-Token header.
        if isinstance(value, str) and not value.strip():
            return None
        if hasattr(value, "get_secret_value"):
            inner = value.get_secret_value()  # type: ignore[attr-defined]
            if isinstance(inner, str) and not inner.strip():
                return None
        return value

    @field_validator("github_token", mode="before")
    @classmethod
    def _blank_token_disables(cls, value: object) -> object:
        """Treat empty/whitespace `GITHUB_TOKEN` as 'unset' so proxy-only
        deployments don't have to remove the env var."""
        if isinstance(value, str) and not value.strip():
            return None
        if hasattr(value, "get_secret_value"):
            inner = value.get_secret_value()  # type: ignore[attr-defined]
            if isinstance(inner, str) and not inner.strip():
                return None
        return value

    @field_validator("public_url", mode="before")
    @classmethod
    def _blank_public_url(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("gh_proxy_url", mode="before")
    @classmethod
    def _blank_proxy_url_disables(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("gh_proxy_hmac_key", mode="before")
    @classmethod
    def _blank_proxy_key_disables(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        if hasattr(value, "get_secret_value"):
            inner = value.get_secret_value()  # type: ignore[attr-defined]
            if isinstance(inner, str) and not inner.strip():
                return None
        return value

    @model_validator(mode="after")
    def _validate_proxy_or_pat(self) -> Settings:
        """Enforce mutual exclusion between PAT and proxy mode.

        `proxy`: PAT forbidden, proxy URL + HMAC key required.
        `direct`: proxy URL / HMAC key forbidden, PAT required.
        `auto`:
        - Both set → reject (silent fallback to direct GitHub would defeat
          the isolation goal).
        - Proxy URL set but no HMAC key (or vice versa) → reject (gh-proxy
          would either be unauthenticated or unreachable).
        - Neither set → also reject; SOMETHING needs to talk to GitHub.
        """
        has_token = self.github_token is not None
        has_url = bool(self.gh_proxy_url)
        has_key = self.gh_proxy_hmac_key is not None
        if self.github_mode == "proxy":
            if has_token:
                raise ValueError(
                    "ROBOMP_GITHUB_MODE=proxy forbids GITHUB_TOKEN — the PAT belongs to gh-proxy, not the orchestrator."
                )
            if not (has_url and has_key):
                raise ValueError("ROBOMP_GITHUB_MODE=proxy requires ROBOMP_GH_PROXY_URL and ROBOMP_GH_PROXY_HMAC_KEY.")
            return self
        if self.github_mode == "direct":
            if has_url or has_key:
                raise ValueError("ROBOMP_GITHUB_MODE=direct forbids ROBOMP_GH_PROXY_URL and ROBOMP_GH_PROXY_HMAC_KEY.")
            if not has_token:
                raise ValueError("ROBOMP_GITHUB_MODE=direct requires GITHUB_TOKEN.")
            return self
        if has_token and has_url:
            raise ValueError(
                "GITHUB_TOKEN and ROBOMP_GH_PROXY_URL are mutually exclusive — "
                "set ONE to choose between direct-PAT and gh-proxy modes."
            )
        if has_url != has_key:
            raise ValueError(
                "ROBOMP_GH_PROXY_URL and ROBOMP_GH_PROXY_HMAC_KEY must both be set together (or both empty)."
            )
        if not has_token and not has_url:
            raise ValueError(
                "no GitHub access configured: set GITHUB_TOKEN, or set "
                "ROBOMP_GH_PROXY_URL + ROBOMP_GH_PROXY_HMAC_KEY to use gh-proxy."
            )
        return self

    @property
    def console_open(self) -> bool:
        """Whether the console needs no token: none is set, and no agent can connect to it.

        The firewall matches slot users, so it says nothing about agents that
        run as robomp's own user (`slot_isolation = "disabled"`).
        """
        return self.replay_token is None and self.agent_firewall and self.slot_isolation != "disabled"

    @property
    def slot_uids(self) -> range:
        """UIDs of every agent slot: the regular ones, then the light ones."""
        return range(self.slot_uid_base, self.slot_uid_base + self.max_concurrency + self.light_concurrency)

    @property
    def code_uids(self) -> range:
        """UIDs that run contributors' code, one per slot; see `robomp.code_user`."""
        slots = self.slot_uids
        return range(slots.start + CODE_UID_OFFSET, slots.stop + CODE_UID_OFFSET)

    @property
    def work_slot_uids(self) -> range:
        """UIDs of the regular slots, which lanes share."""
        return self.slot_uids[: self.max_concurrency]

    @property
    def light_slot_uids(self) -> range:
        """UIDs of the slots for triage and reviews."""
        return self.slot_uids[self.max_concurrency :]

    @property
    def resolved_github_mode(self) -> Literal["proxy", "direct"]:
        if self.github_mode == "proxy" or (self.github_mode == "auto" and self.gh_proxy_url):
            return "proxy"
        return "direct"

    @field_validator(
        "repo_allowlist_raw",
        "rate_limit_unlimited_raw",
        "maintainer_logins_raw",
        "reviewer_bots_raw",
        "pr_review_skip_bots_raw",
        "event_retry_delays_raw",
        mode="before",
    )
    @classmethod
    def _coerce_csv_fields(cls, value: object) -> str:
        return _coerce_csv(value)

    @property
    def repo_allowlist(self) -> frozenset[str]:
        """`ROBOMP_REPO_ALLOWLIST` plus every enabled `[repos]` key of `robomp.toml`;
        repos declared with `enabled = false` are excluded."""
        items = {piece.strip().lower() for piece in self.repo_allowlist_raw.split(",")}
        if self._manifests is not None:
            enabled = self._manifests.configured_repos()
            items |= enabled
            items -= self._manifests.all_declared_repos() - enabled
        return frozenset(item for item in items if item)

    @property
    def manifests(self) -> ManifestSet | None:
        """Parsed `robomp.toml` manifests (None for env-only deployments)."""
        return self._manifests

    def lanes(self) -> tuple[Lane, ...]:
        """One dispatch lane per manifest (empty for env-only deployments)."""
        return () if self._manifests is None else self._manifests.lanes()

    def lane_for_repo(self, repo: str | None) -> Lane | None:
        """The lane owning `repo`; None for unowned repos (they share the global pool)."""
        if repo is None:
            return None
        key = repo.strip().lower()
        return next((lane for lane in self.lanes() if key in lane.repos), None)

    @property
    def gateway(self) -> GatewayConfig | None:
        """`[gateway]` of the manifests, if configured."""
        return None if self._manifests is None else self._manifests.gateway

    def maintainers_for_repo(self, repo: str) -> frozenset[str]:
        """Profile / repo `maintainers` override, else the global maintainer logins."""
        override = self.for_repo(repo).maintainers
        if override is None:
            return self.maintainer_logins
        return _parse_logins(override, strip_bot_suffix=True)

    def reviewer_bots_for_repo(self, repo: str) -> frozenset[str]:
        """Profile / repo `reviewer_bots` override, else the global reviewer bots."""
        override = self.for_repo(repo).reviewer_bots
        if override is None:
            return self.reviewer_bots
        return _parse_logins(override)

    def model_pool_for_repo(self, repo: str) -> tuple[str, ...]:
        """Profile / repo `agent.model` pool, else the global pool (always non-empty)."""
        return _parse_model_pool(self.for_repo(repo).agent.model) or self.model_pool

    def pick_model_for_repo(self, repo: str) -> str:
        return random.choice(self.model_pool_for_repo(repo))

    def provider_for_repo(self, repo: str) -> str | None:
        override = self.for_repo(repo).agent.provider
        return override if override is not None else self.provider

    def thinking_for_repo(self, repo: str) -> ThinkingLevel:
        override = self.for_repo(repo).agent.thinking
        return override if override is not None else self.thinking_level

    def for_repo(self, repo: str) -> RepoProfile:
        """Resolved per-repo policy: `robomp.toml` layers with env settings bridged in.

        Env-level policy settings sit above the top-level `robomp.toml`
        defaults but below the repo's own table and its profile.
        `ROBOMP_PROMPTS_DIR` is the lowest-precedence prompts dir.
        """
        manifests = self._manifests or _EMPTY_MANIFESTS
        profile = manifests.resolve_repo(repo, env_overrides=self._env_policy_overrides())
        if self.prompts_dir is not None and self.prompts_dir not in profile.prompts_dirs:
            profile = profile.model_copy(update={"prompts_dirs": (*profile.prompts_dirs, self.prompts_dir)})
        return profile

    def all_artifact_cache_specs(self) -> tuple[ArtifactCacheSpec, ...]:
        """Every configured artifact cache, unique by name (first declaration wins).

        Order: per manifest, its top-level defaults then profiles; then each
        allowlisted repo's resolved policy.
        """
        specs: dict[str, ArtifactCacheSpec] = {}
        layers: list[tuple[ArtifactCacheSpec, ...]] = []
        for manifest in () if self._manifests is None else self._manifests.manifests:
            layers.append(manifest.resolve_repo("_default").artifact_caches)
            layers.extend(profile.artifact_caches or () for profile in manifest.profiles.values())
        layers.extend(self.for_repo(repo).artifact_caches for repo in sorted(self.repo_allowlist))
        for caches in layers:
            for spec in caches:
                specs.setdefault(spec.name, spec)
        return tuple(specs.values())

    def _env_policy_overrides(self) -> PolicyOverrides:
        """Env policy fields as a policy layer.

        Without `robomp.toml` every field is bridged (env-only deployments);
        with it, only fields set explicitly (env / `.env` / init) are, so
        unset env defaults never mask TOML values.
        """
        bridge_all = self._manifests is None
        explicit = self.model_fields_set

        def wants(name: str) -> bool:
            return bridge_all or name in explicit

        pr_review: dict[str, Any] = {}
        if wants("pr_review_enabled"):
            pr_review["enabled"] = self.pr_review_enabled
        if wants("pr_review_skip_bots_raw"):
            pr_review["skip_bots"] = tuple(sorted(self.pr_review_skip_bots))
        release: dict[str, Any] = {}
        for field_name, key in (
            ("release_sentinel_enabled", "enabled"),
            ("release_commit_prefix", "commit_prefix"),
            ("release_max_rounds", "max_rounds"),
            ("release_task_timeout_seconds", "task_timeout_seconds"),
        ):
            if wants(field_name):
                release[key] = getattr(self, field_name)
        if self.release_model and self.release_model.strip() and wants("release_model"):
            release["models"] = self.release_model_pool
        return PolicyOverrides(pr_review=PrReviewConfig(**pr_review), release=ReleaseConfig(**release))

    def any_release_sentinel_enabled(self) -> bool:
        if self.release_sentinel_enabled:
            return True
        return any(self.for_repo(repo).release.enabled for repo in self.repo_allowlist)

    @property
    def rate_limit_unlimited(self) -> frozenset[str]:
        return _parse_logins(self.rate_limit_unlimited_raw.split(","))

    @property
    def reviewer_bots(self) -> frozenset[str]:
        return _parse_logins(self.reviewer_bots_raw.split(","))

    @property
    def pr_review_skip_bots(self) -> frozenset[str]:
        return _parse_logins(self.pr_review_skip_bots_raw.split(","))

    @property
    def maintainer_logins(self) -> frozenset[str]:
        return _parse_logins(self.maintainer_logins_raw.split(","), strip_bot_suffix=True)

    def allows(self, full_name: str) -> bool:
        return full_name.lower() in self.repo_allowlist

    @property
    def model_pool(self) -> tuple[str, ...]:
        """ROBOMP_MODEL may be a single id or a comma-separated list; this
        returns the parsed pool (always non-empty)."""
        return _parse_model_pool(self.model) or (self.model,)

    def pick_model(self) -> str:
        """Random selection from the pool (uniform). One-element pools return that one."""
        return random.choice(self.model_pool)

    @property
    def release_model_pool(self) -> tuple[str, ...]:
        """Release-specific model pool, falling back to the general pool."""
        return _parse_model_pool(self.release_model) or self.model_pool

    def pick_release_model(self) -> str:
        """Select a release model, falling back to the general selector."""
        if not self.release_model or not self.release_model.strip():
            return self.pick_model()
        return random.choice(self.release_model_pool)

    @property
    def event_retry_delays(self) -> tuple[float, ...]:
        """Parsed backoff schedule in seconds; always non-empty."""
        vals: list[float] = []
        for piece in self.event_retry_delays_raw.split(","):
            piece = piece.strip()
            if not piece:
                continue
            try:
                seconds = float(piece)
            except ValueError:
                continue
            if seconds >= 0:
                vals.append(seconds)
        return tuple(vals) or (30.0,)

    def retry_delay_seconds(self, retry_index: int) -> float:
        """Backoff before the `retry_index`-th retry (1-based), with jitter.

        Clamps to the last configured delay; applies ±20% jitter so a
        fleet-wide outage doesn't replay every event in lockstep.
        """
        delays = self.event_retry_delays
        idx = min(max(retry_index, 1), len(delays)) - 1
        return delays[idx] * (0.8 + random.random() * 0.4)

    @property
    def resolved_author_name(self) -> str:
        """Falls back to bot_login if ROBOMP_GIT_AUTHOR_NAME isn't set."""
        return (self.git_author_name or self.bot_login).strip()

    def ensure_paths(self) -> None:
        for path in (self.workspace_root, self.sqlite_path.parent, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)


class _ConfigLocator(BaseSettings):
    """Reads only `ROBOMP_CONFIG` (env / `.env`) to find the `robomp.toml` manifests."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    config_files: Annotated[tuple[Path, ...], NoDecode] = Field((), alias="ROBOMP_CONFIG")

    @field_validator("config_files", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        return _coerce_config_paths(value)


def _discover_config_paths(config_paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """`config_paths`, else `ROBOMP_CONFIG` (env / `.env`; blank disables
    discovery), else `default_config_paths()`."""
    if config_paths:
        return tuple(Path(path).expanduser() for path in config_paths)
    locator = _ConfigLocator()
    if "config_files" in locator.model_fields_set:
        return locator.config_files
    return default_config_paths()


def load_settings(*config_paths: Path) -> Settings:
    """Build `Settings`, layering the discovered `robomp.toml` manifests underneath
    env / `.env` and attaching them."""
    paths = _discover_config_paths(config_paths)
    if not paths:
        return Settings()  # type: ignore[call-arg]
    token = _LOADING_MANIFESTS.set(load_manifests(paths))
    try:
        settings = Settings()  # type: ignore[call-arg]
    finally:
        _LOADING_MANIFESTS.reset(token)
    settings.config_files = paths
    return settings


@cache
def get_settings() -> Settings:
    return load_settings()


def reset_settings_cache() -> None:
    """Invalidate the cached settings (tests)."""
    get_settings.cache_clear()


class _ProxyEnvLoader(BaseSettings):
    """Minimal env loader for `python -m robomp.proxy serve`.

    Validates only the fields the gh-proxy container actually needs
    (PAT, HMAC key, bind address, paths). Keeping this separate from the
    orchestrator-mode `Settings()` ctor avoids dragging in
    `_validate_proxy_or_pat` and friends, which would reject a perfectly
    valid proxy deployment (no webhook secret, no bot_login, no proxy URL)
    before `serve()` can give a specific error.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    github_token: SecretStr = Field(..., alias="GITHUB_TOKEN")
    gh_proxy_hmac_key: SecretStr = Field(..., alias="ROBOMP_GH_PROXY_HMAC_KEY")
    gh_proxy_bind_host: str = Field("0.0.0.0", alias="ROBOMP_GH_PROXY_BIND_HOST")
    gh_proxy_bind_port: int = Field(8081, alias="ROBOMP_GH_PROXY_BIND_PORT")
    workspace_root: Path = Field(Path("./data/workspaces"), alias="ROBOMP_WORKSPACE_ROOT")
    log_dir: Path = Field(Path("./data/logs"), alias="ROBOMP_LOG_DIR")
    gh_proxy_max_body_bytes: int = Field(1 << 20, alias="ROBOMP_GH_PROXY_MAX_BODY_BYTES")
    gh_proxy_git_timeout_seconds: float = Field(60.0, alias="ROBOMP_GH_PROXY_GIT_TIMEOUT_SECONDS")
    forge_platform: ForgePlatform = Field("github", alias="ROBOMP_FORGE_PLATFORM")
    forge_api_url: str = Field("https://api.github.com", alias="ROBOMP_FORGE_API_URL")
    forge_web_url: str = Field("https://github.com", alias="ROBOMP_FORGE_WEB_URL")
    repo_allowlist_raw: str = Field("", alias="ROBOMP_REPO_ALLOWLIST")
    # Optional: token with webhook access, used only to read and resend the
    # deliveries of robomp's own webhook. The bot's PAT needs no such access.
    webhook_token: SecretStr | None = Field(None, alias="ROBOMP_WEBHOOK_TOKEN")
    # Optional: with both set, the proxy may create/repair repository webhooks,
    # but only ones delivering to `<public_url>/webhook/github`.
    public_url: str | None = Field(None, alias="ROBOMP_PUBLIC_URL")
    github_webhook_secret: SecretStr | None = Field(None, alias="GITHUB_WEBHOOK_SECRET")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml_source = _TomlDefaultsSource(settings_cls, only=_PROXY_TOML_FIELDS)
        return (init_settings, env_settings, dotenv_settings, file_secret_settings, toml_source)

    @field_validator("forge_api_url", "forge_web_url", mode="after")
    @classmethod
    def _normalize_forge_urls(cls, value: str) -> str:
        return _normalize_forge_url(value)

    @field_validator("repo_allowlist_raw", mode="before")
    @classmethod
    def _coerce_allowlist(cls, value: object) -> str:
        return _coerce_csv(value)

    @field_validator("github_token", "gh_proxy_hmac_key", mode="before")
    @classmethod
    def _reject_blank(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("must be a non-empty string")
        if hasattr(value, "get_secret_value"):
            inner = value.get_secret_value()  # type: ignore[attr-defined]
            if isinstance(inner, str) and not inner.strip():
                raise ValueError("must be a non-empty string")
        return value


def load_proxy_settings(*config_paths: Path) -> Settings:
    """Build a `Settings` instance suitable for the gh-proxy process.

    Only the env vars the proxy actually consumes are required; the
    orchestrator-only fields (webhook secret, bot_login, …) are set to
    inert placeholders since `proxy.server` never reads them. Skips the
    `Settings()` cross-field validator (which presumes orchestrator
    semantics) by routing through `model_construct`.

    The shared `robomp.toml` manifests (discovered like `load_settings`)
    supply the `[github]` forge / proxy keys and the union of their repo
    allowlists underneath env.
    """
    paths = _discover_config_paths(config_paths)
    manifests = load_manifests(paths) if paths else None
    token = _LOADING_MANIFESTS.set(manifests)
    try:
        loader = _ProxyEnvLoader()  # type: ignore[call-arg]
    finally:
        _LOADING_MANIFESTS.reset(token)
    settings = Settings.model_construct(
        config_files=paths,
        repo_allowlist_raw=loader.repo_allowlist_raw,
        github_token=loader.github_token,
        webhook_token=loader.webhook_token
        if loader.webhook_token and loader.webhook_token.get_secret_value()
        else None,
        github_webhook_secret=loader.github_webhook_secret or SecretStr(""),
        public_url=(loader.public_url or "").strip() or None,
        bot_login="gh-proxy",
        git_author_email="gh-proxy@invalid",
        gh_proxy_url=None,
        gh_proxy_hmac_key=loader.gh_proxy_hmac_key,
        gh_proxy_bind_host=loader.gh_proxy_bind_host,
        gh_proxy_bind_port=loader.gh_proxy_bind_port,
        workspace_root=loader.workspace_root,
        log_dir=loader.log_dir,
        gh_proxy_max_body_bytes=loader.gh_proxy_max_body_bytes,
        gh_proxy_git_timeout_seconds=loader.gh_proxy_git_timeout_seconds,
        forge_platform=loader.forge_platform,
        forge_api_url=loader.forge_api_url,
        forge_web_url=loader.forge_web_url,
    )
    settings._manifests = manifests
    return settings
