"""Structured `robomp.toml` configuration: named profiles and per-repo policy.

Layering for a repo, lowest -> highest precedence:

    top-level defaults <- env bridge (Settings) <- profile chain <- [repos."owner/repo"]

The profile chain is the repo's `profile` plus everything it `extends`,
base first. Profiles are `[profiles.<name>]` tables or the built-in
`"builtin:<stack>"` presets from `robomp.builtin_profiles`.

Merging: dict-shaped sections (`workspace`, `toolchains`, `agent`, `triage`,
`pr_review`, `pr_template`, `release`, nested `env` / `home_files` /
`custom_dimensions`, prompt fragments) deep-merge key by key; any list a
narrower layer sets explicitly (`gates`, `artifact_caches`,
`workspace.bootstrap`, `maintainers`, label lists, ...) replaces the inherited
one wholesale. `prompts_dirs` stack instead of replacing: repo dir first, then
profile dirs, then the top-level dir.

Every table rejects unknown keys so typos fail at load time.

One deployment may serve several manifests (`ManifestSet`): each owns its
repos and dispatch lane, and its `[agent]` model / provider / thinking and
`[bot]` maintainers / reviewer_bots become a layer directly above its
top-level defaults instead of feeding `Settings`.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, field_validator, model_validator

GateStage = Literal["push", "open_pr", "retag"]
AgentThinking = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
GatewayType = Literal["omp-gateway", "openai-compat", "anthropic-compat", "omp-broker", "models-file"]
GatewayDiscovery = Literal["openai-models-list", "proxy", "litellm", "none"]

_M = TypeVar("_M", bound=BaseModel)
_T = TypeVar("_T")

_SLUG_PATTERN = r"^[a-z0-9][a-z0-9._-]*$"
_ENV_VAR_PATTERN = r"^[A-Z][A-Z0-9_]{0,127}$"
IntakeKind = Literal["crash", "performance"]
_REPO_KEY_RE = re.compile(r"^[^/\s]+/[^/\s]+$")
_BINARY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_BUILTIN_PREFIX = "builtin:"

# Global `robomp.toml` tables -> {toml key: `Settings` field name}. These feed
# `Settings` field defaults; process env and `.env` still take precedence.
_GLOBAL_SECTION_FIELDS: dict[str, dict[str, str]] = {
    "bot": {
        "login": "bot_login",
        "git_author_name": "git_author_name",
        "git_author_email": "git_author_email",
        "maintainers": "maintainer_logins_raw",
        "reviewer_bots": "reviewer_bots_raw",
        "brand_name": "brand_name",
    },
    "github": {
        "mode": "github_mode",
        "platform": "forge_platform",
        "api_url": "forge_api_url",
        "web_url": "forge_web_url",
        "repo_allowlist": "repo_allowlist_raw",
        "proxy_url": "gh_proxy_url",
        "proxy_bind_host": "gh_proxy_bind_host",
        "proxy_bind_port": "gh_proxy_bind_port",
        "proxy_max_body_bytes": "gh_proxy_max_body_bytes",
        "proxy_git_timeout_seconds": "gh_proxy_git_timeout_seconds",
    },
    "agent": {
        "model": "model",
        "provider": "provider",
        "thinking": "thinking_level",
        "omp_command": "omp_command",
        "max_event_history": "max_event_history",
        "task_completion_max_reminders": "task_completion_max_reminders",
    },
    "runtime": {
        "max_concurrency": "max_concurrency",
        "task_timeout_seconds": "task_timeout_seconds",
        "task_timeout_hard_grace_seconds": "task_timeout_hard_grace_seconds",
        "request_timeout_seconds": "request_timeout_seconds",
        "event_max_retries": "event_max_retries",
        "event_retry_delays": "event_retry_delays_raw",
        "shutdown_drain_timeout_seconds": "shutdown_drain_timeout_seconds",
        "shutdown_kill_timeout_seconds": "shutdown_kill_timeout_seconds",
        "reclaim_workspace_caches": "reclaim_workspace_caches",
    },
    "paths": {
        "workspace_root": "workspace_root",
        "sqlite_path": "sqlite_path",
        "log_dir": "log_dir",
        "agent_home_dir": "agent_home_dir",
        "toolchains_root": "toolchains_root",
    },
    "server": {
        "bind_host": "bind_host",
        "bind_port": "bind_port",
        "gateway_relay_port": "gateway_relay_port",
    },
    "rate_limit": {
        "window_seconds": "rate_limit_window_seconds",
        "default": "rate_limit_default",
        "contributor": "rate_limit_contributor",
        "pr_requests": "rate_limit_pr_requests",
        "unlimited": "rate_limit_unlimited_raw",
    },
    "question_autoclose": {
        "enabled": "question_autoclose_enabled",
        "hours": "question_autoclose_hours",
        "scan_seconds": "question_autoclose_scan_seconds",
    },
    "issue_index": {
        "sync_seconds": "issue_index_sync_seconds",
    },
    "retro": {
        "scan_seconds": "retro_scan_seconds",
    },
    "sandbox": {
        "group": "slot_group",
        "uid_base": "slot_uid_base",
        "isolation": "slot_isolation",
    },
}

# Global-table keys that each manifest of a multi-manifest deployment scopes to
# its own repos (agent selection, directive logins) or lane (concurrency cap)
# instead of feeding the deployment-wide `Settings`.
_SCOPED_GLOBAL_KEYS: dict[str, frozenset[str]] = {
    "agent": frozenset({"model", "provider", "thinking"}),
    "bot": frozenset({"maintainers", "reviewer_bots"}),
    "runtime": frozenset({"max_concurrency"}),
}
# Global-table keys whose values are unioned across manifests rather than shared.
_UNIONED_GLOBAL_KEYS: dict[str, frozenset[str]] = {"github": frozenset({"repo_allowlist"})}


def _base_dir(info: ValidationInfo) -> Path | None:
    context = info.context
    if isinstance(context, Mapping):
        base = context.get("base_dir")
        if isinstance(base, Path):
            return base
    return None


def _anchor(path: Path, base: Path | None) -> Path:
    """Expand `~` and anchor a relative path at the config file's directory."""
    path = path.expanduser()
    if base is not None and not path.is_absolute():
        return Path(os.path.normpath(base / path))
    return path


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _coerce_csv(value: object) -> str:
    """TOML list / scalar -> comma-separated string."""
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return str(value)


def _csv_tuple(value: object) -> tuple[str, ...]:
    """TOML list / comma-separated string -> tuple of non-blank stripped items."""
    pieces = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return tuple(item for item in (str(piece).strip() for piece in pieces) if item)


def _split_models(value: str | None) -> list[str]:
    """`model` strings may be a single id or a comma-separated pool."""
    return [piece.strip() for piece in (value or "").split(",") if piece.strip()]


def _check_binary_name(kind: str, value: str) -> None:
    if not _BINARY_NAME_RE.match(value) or ".." in value:
        raise ValueError(f"{kind} {value!r} must be a plain file name matching {_BINARY_NAME_RE.pattern} without '..'")


def _check_token(kind: str, value: str) -> None:
    if not value.strip() or any(char.isspace() for char in value):
        raise ValueError(f"{kind} {value!r} must be non-empty without whitespace")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _BuildStep(_Frozen):
    name: str
    command: tuple[str, ...] = ()
    recipe: str | None = Field(None, pattern=_SLUG_PATTERN)
    when_files: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _command_source(self) -> _BuildStep:
        if bool(self.command) == (self.recipe is not None):
            raise ValueError(f"{self.name!r}: set exactly one of command or recipe")
        if self.recipe is not None and self.when_files:
            raise ValueError(f"{self.name!r}: when_files belongs to the repository recipe")
        return self


class BootstrapStep(_BuildStep):
    """Workspace setup command run before an agent session starts."""

    timeout: float = Field(300.0, gt=0)
    best_effort: bool = True


class GateSpec(_BuildStep):
    """Check the bot runs before pushing, opening a PR, or retagging."""

    on: tuple[GateStage, ...] = Field(("push", "open_pr", "retag"), min_length=1)
    mutates: bool = False
    when_package_json_script: str | None = None
    timeout: float = Field(600.0, gt=0)

    @model_validator(mode="after")
    def _script_source(self) -> GateSpec:
        if self.recipe is not None and self.when_package_json_script is not None:
            raise ValueError(f"gate {self.name!r}: when_package_json_script belongs to the repository recipe")
        return self


class SharedCacheSpec(_Frozen):
    """Host cache directory shared across workspaces, exported via `env`.

    `per_slot` gives each agent slot its own subdirectory. Slots run as
    different UIDs and only a file's owner may chmod it, so a tool that rewrites
    existing entries with their mode (Cargo build scripts calling `fs::copy`)
    fails with EPERM on another slot's output. `max_gb` empties a slot's
    directory after a task that left it larger.

    A run on a contributor's pull request gets an empty directory of its own
    instead, unless `pr_check` is set: that shell command runs in the pull
    request's checkout with the shared directory readable but not writable, and
    if it succeeds the run uses the directory that way.
    """

    name: str
    path: str
    env: str
    per_slot: bool = False
    max_gb: float | None = Field(None, gt=0)
    pr_check: str | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def _fitting_options(self) -> SharedCacheSpec:
        if self.max_gb is not None and not self.per_slot:
            raise ValueError(f"shared cache {self.name!r}: max_gb needs per_slot, runs may be using a shared one")
        if self.pr_check is not None and self.per_slot:
            raise ValueError(f"shared cache {self.name!r}: pr_check cannot open a per_slot directory")
        return self

    def slot_path(self, slot_uid: int) -> str:
        """The directory a `per_slot` cache reserves for `slot_uid`."""
        return str(PurePosixPath(self.path) / f"slot-{slot_uid}")


def _distinct_caches(specs: Iterable[SharedCacheSpec]) -> tuple[SharedCacheSpec, ...]:
    """One spec per absolute path; raises `ValueError` when declarations of a path would provision it differently."""
    unique: dict[str, SharedCacheSpec] = {}
    for spec in specs:
        if not PurePosixPath(spec.path).is_absolute():
            continue
        first = unique.setdefault(spec.path, spec)
        for option, same in (
            ("per_slot", first.per_slot == spec.per_slot),
            ("pr_check", (first.pr_check is None) == (spec.pr_check is None)),
            ("max_gb", first.max_gb == spec.max_gb),
        ):
            if not same:
                raise ValueError(f"shared cache path {spec.path!r} is declared with different {option} settings")
    return tuple(unique.values())


class FollowSpec(_Frozen):
    """What `robomp cache follow` builds from each new commit of the default branch."""

    # Shell commands, run in order; a failing one does not stop the next.
    commands: tuple[str, ...] = Field(min_length=1)
    # On top of `workspace.env` and the cache variables.
    env: dict[str, str] = Field(default_factory=dict)


class PrivateCacheSpec(_Frozen):
    """Per-workspace cache directory (relative to the workspace), exported via `env`."""

    name: str
    relpath: str
    env: str


class ArtifactCacheSpec(_Frozen):
    """Build-output cache keyed by git tree hashes of `key_paths`."""

    name: str = Field(pattern=_SLUG_PATTERN)
    from_repo: bool = False
    key_paths: tuple[str, ...] = ()
    output_dir: str = ""
    required_globs: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()
    include_target_triple: bool = True
    seed_dir: Path | None = None
    max_entries_per_repo: int = Field(8, ge=1)
    max_bytes: int = Field(4 * 1024**3, ge=0)
    # Command (run in the checkout) that produces `output_dir` on a cache miss.
    build_command: tuple[str, ...] = ()
    build_timeout: float = Field(1800.0, gt=0)
    # Run `build_command` automatically when a lookup misses.
    build_on_miss: bool = False

    @field_validator("output_dir")
    @classmethod
    def _relative_output_dir(cls, value: str) -> str:
        if not value:
            return value  # A repository-backed cache does not declare its output in the manifest.
        pure = PurePosixPath(value)
        if pure.is_absolute() or value.startswith("\\") or ".." in pure.parts or not pure.parts:
            raise ValueError(f"output_dir must be a relative path inside the checkout without '..': {value!r}")
        return value

    @field_validator("seed_dir")
    @classmethod
    def _anchor_seed_dir(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        return None if value is None else _anchor(value, _base_dir(info))

    @model_validator(mode="after")
    def _require_outputs(self) -> ArtifactCacheSpec:
        if self.from_repo:
            if (
                self.key_paths
                or self.output_dir
                or self.required_globs
                or self.required_files
                or self.build_command
                or self.seed_dir is not None
            ):
                raise ValueError(
                    f"artifact cache {self.name!r}: from_repo cannot be combined with a local definition or seed"
                )
            return self
        if not self.key_paths or not self.output_dir:
            raise ValueError(f"artifact cache {self.name!r}: key_paths and output_dir are required")
        if not self.required_globs and not self.required_files:
            raise ValueError(f"artifact cache {self.name!r}: set required_globs and/or required_files")
        if self.build_on_miss and not self.build_command:
            raise ValueError(f"artifact cache {self.name!r}: build_on_miss requires build_command")
        return self


class ToolchainConfig(_Frozen):
    """Toolchains `robomp.provision` installs under `toolchains_root`.

    `tools` maps mise tool names to versions; `rustup` installs the rustup
    launcher. Shims map a shim file name to the binary it forwards to:
    `prepend_shims` shadow anything else on PATH, `append_shims` only fill in
    when nothing else provides the name.
    """

    tools: dict[str, str] = Field(default_factory=dict)
    rustup: bool = False
    prepend_shims: dict[str, str] = Field(default_factory=dict)
    append_shims: dict[str, str] = Field(default_factory=dict)

    @field_validator("tools")
    @classmethod
    def _valid_tools(cls, value: dict[str, str]) -> dict[str, str]:
        for name, version in value.items():
            _check_token("tool name", name)
            _check_token(f"tool {name!r} version", version)
        return value

    @field_validator("prepend_shims", "append_shims")
    @classmethod
    def _valid_shims(cls, value: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        for shim, target in value.items():
            _check_binary_name(f"{info.field_name} name", shim)
            _check_binary_name(f"{info.field_name} target for {shim!r}", target)
        return value

    @model_validator(mode="after")
    def _disjoint_shims(self) -> ToolchainConfig:
        both = sorted(self.prepend_shims.keys() & self.append_shims.keys())
        if both:
            raise ValueError(f"shims declared in both prepend_shims and append_shims: {', '.join(both)}")
        return self

    @property
    def is_empty(self) -> bool:
        return not (self.tools or self.rustup or self.prepend_shims or self.append_shims)


class AgentOverrides(_Frozen):
    """Per-profile / per-repo agent selection; unset keys fall back to `[agent]` / env."""

    model: str | None = None
    provider: str | None = None
    thinking: AgentThinking | None = None

    @field_validator("model", "provider", mode="before")
    @classmethod
    def _blank_unset(cls, value: object) -> object:
        return _blank_to_none(value)


class GatewayConfig(_Frozen):
    """`[gateway]`: the model gateway agents talk to, rendered into omp's `models.yml`."""

    type: GatewayType
    url: str | None = None
    token_env: str | None = None
    provider: str | None = None
    providers: tuple[str, ...] = ()
    discovery: GatewayDiscovery = "openai-models-list"
    models: tuple[str, ...] = ()
    headers: dict[str, str] = Field(default_factory=dict)
    models_file: Path | None = None

    @field_validator("url", "token_env", "provider", "models_file", mode="before")
    @classmethod
    def _blank_unset(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("url")
    @classmethod
    def _normalize_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        scheme, _, rest = cleaned.partition("://")
        if scheme not in ("http", "https") or not rest:
            raise ValueError(f"gateway url must start with http:// or https://: {value!r}")
        return cleaned

    @field_validator("token_env")
    @classmethod
    def _valid_token_env(cls, value: str | None) -> str | None:
        if value is not None and not _ENV_NAME_RE.match(value):
            raise ValueError(f"gateway token_env {value!r} must match {_ENV_NAME_RE.pattern}")
        return value

    @field_validator("provider")
    @classmethod
    def _valid_provider(cls, value: str | None) -> str | None:
        if value is not None:
            _check_token("gateway provider", value)
        return value

    @field_validator("providers", "models")
    @classmethod
    def _valid_names(cls, value: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        for item in value:
            _check_token(f"gateway {info.field_name} entry", item)
        _dedupe_names(f"gateway {info.field_name}", value)
        return value

    @field_validator("headers")
    @classmethod
    def _valid_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not name.strip() or ":" in name or any(char.isspace() for char in name):
                raise ValueError(f"gateway header name {name!r} is invalid")
        return value

    @field_validator("models_file")
    @classmethod
    def _anchor_models_file(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        return None if value is None else _anchor(value, _base_dir(info))

    @model_validator(mode="after")
    def _type_requirements(self) -> GatewayConfig:
        if self.type == "models-file":
            if self.models_file is None:
                raise ValueError("gateway type 'models-file' requires models_file")
            if self.url is not None:
                raise ValueError("gateway type 'models-file' does not take url")
            return self
        if self.url is None:
            raise ValueError(f"gateway type {self.type!r} requires url")
        if self.models_file is not None:
            raise ValueError(f"gateway type {self.type!r} does not take models_file (use type = 'models-file')")
        return self


class WorkspaceConfig(_Frozen):
    bootstrap: tuple[BootstrapStep, ...] = ()
    reclaim_dirs: tuple[str, ...] = ()
    reclaim_max_depth: int = Field(4, ge=1)
    shared_caches: tuple[SharedCacheSpec, ...] = ()
    private_caches: tuple[PrivateCacheSpec, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    follow: FollowSpec | None = None
    # Files staged into the agent's `$AGENT_HOME`: relative path -> content.
    home_files: dict[str, str] = Field(default_factory=dict)

    @field_validator("home_files")
    @classmethod
    def _relative_home_files(cls, value: dict[str, str]) -> dict[str, str]:
        for relpath in value:
            pure = PurePosixPath(relpath)
            if (
                not relpath.strip()
                or pure.is_absolute()
                or "\\" in relpath
                or ".." in pure.parts
                or not pure.parts
                or pure.parts == (".",)
            ):
                raise ValueError(f"home_files key must be a relative path inside $AGENT_HOME without '..': {relpath!r}")
        return value


class CustomLabelDimension(_Frozen):
    prefix: str = Field(min_length=1)
    parent_label: str | None = None
    description: str = ""


def _blank_label_is_none(value: object) -> object:
    # TOML has no null: `triaged_label = ""` disables the label.
    if isinstance(value, str) and not value.strip():
        return None
    return value


FEATURE_TYPES: tuple[str, ...] = ("enhancement", "proposal")
"""Primary types that ask for new behavior: discussion-only unless listed in `TriageConfig.auto_pr_types`;
their PRs use `PrTemplateConfig.feature_sections`."""


class TriageConfig(_Frozen):
    primary_types: tuple[str, ...] = (
        "bug",
        "enhancement",
        "question",
        "proposal",
        "documentation",
        "wontfix",
        "invalid",
        "duplicate",
    )
    # Types that open a PR without maintainer sign-off; any other type needs an authorizing directive.
    auto_pr_types: tuple[str, ...] = ("bug", "documentation")
    priority_required_types: tuple[str, ...] = ("bug",)
    priority_labels: tuple[str, ...] = ("prio:p0", "prio:p1", "prio:p2", "prio:p3")
    area_labels: tuple[str, ...] = ()
    platform_labels: tuple[str, ...] = ()
    custom_dimensions: dict[str, CustomLabelDimension] = Field(default_factory=dict)
    triaged_label: str | None = "triaged"
    needs_info_label: str | None = "needs-info"
    duplicate_label: str | None = "duplicate"

    @field_validator("triaged_label", "needs_info_label", "duplicate_label", mode="before")
    @classmethod
    def _blank_labels(cls, value: object) -> object:
        return _blank_label_is_none(value)


class PrReviewConfig(_Frozen):
    enabled: bool = True
    skip_bots: tuple[str, ...] = ()
    rank_labels: tuple[str, ...] = ("review:p0", "review:p1", "review:p2", "review:p3")
    type_labels: tuple[str, ...] = ("feat", "fix", "docs", "refactor", "perf", "test", "chore", "ci", "build")
    area_labels: tuple[str, ...] | None = None
    triaged_label: str | None = "triaged"
    custom_dimensions: dict[str, CustomLabelDimension] | None = None

    @field_validator("triaged_label", mode="before")
    @classmethod
    def _blank_labels(cls, value: object) -> object:
        return _blank_label_is_none(value)


class PrTemplateConfig(_Frozen):
    """`[pr_template]`: body sections `gh_open_pr` requires, by the linked issue's classification."""

    # Fix PRs: every classification outside `FEATURE_TYPES`.
    required_sections: tuple[str, ...] = ("## Repro", "## Cause", "## Fix", "## Verification")
    # Feature PRs: issues classified in `FEATURE_TYPES`; unset = `required_sections`.
    feature_sections: tuple[str, ...] | None = None
    require_closing_keyword: bool = True
    branch_prefix: str = Field("farm", pattern=_SLUG_PATTERN)

    def sections_for(self, classification: str | None) -> tuple[str, ...]:
        """Sections a PR body must contain when its issue is classified `classification`."""
        if classification in FEATURE_TYPES and self.feature_sections is not None:
            return self.feature_sections
        return self.required_sections


class MediaConfig(_Frozen):
    """`[media]`: limits for images that bot-authored PR and comment bodies embed.

    Worktree images referenced from a body upload as GitHub user attachments (the
    drag-and-drop storage) and the links are rewritten; GitHub caps images at 10 MiB.
    """

    max_image_bytes: int = Field(8 * 1024**2, gt=0, le=10 * 1024**2)


class ReleaseConfig(_Frozen):
    enabled: bool = False
    commit_prefix: str = "chore: bump version to "
    tag_prefix: str = "v"
    max_rounds: int = Field(5, ge=1)
    task_timeout_seconds: float = Field(3600.0, gt=0)
    models: tuple[str, ...] = ()


class IntakeConfig(_Frozen):
    """`[intake]`: pull-based crash and performance profile intake (see RFC 001).

    The opaque intake base URL and scoped bearer token are read strictly from
    environment variables (`url_env`, `token_env`) so manifests and repo files
    never embed real backend URLs, paths, or credentials.
    """

    enabled: bool = False
    url_env: str = Field("ROBOMP_INTAKE_URL", pattern=_ENV_VAR_PATTERN)
    token_env: str = Field("ROBOMP_INTAKE_TOKEN", pattern=_ENV_VAR_PATTERN)
    # RFC 002: while this variable is set, applications may push profile digests with that token.
    push_token_env: str = Field("ROBOMP_INTAKE_PUSH_TOKEN", pattern=_ENV_VAR_PATTERN)
    kinds: tuple[IntakeKind, ...] = ("crash", "performance")
    poll_interval_seconds: float = Field(300.0, ge=5.0, le=86400.0)
    heartbeat_interval_seconds: float = Field(300.0, ge=10.0, le=3600.0)
    lease_seconds: int = Field(3600, ge=60, le=7200)
    max_inflight: int = Field(1, ge=1, le=16)
    draft_pr: bool = False
    task_timeout_seconds: float | None = Field(None, gt=0)
    models: tuple[str, ...] = ()

    @field_validator("kinds", mode="after")
    @classmethod
    def _dedupe_kinds(cls, value: tuple[IntakeKind, ...]) -> tuple[IntakeKind, ...]:
        return tuple(dict.fromkeys(value))

    @model_validator(mode="after")
    def _require_kinds_when_enabled(self) -> IntakeConfig:
        if self.enabled and not self.kinds:
            raise ValueError("intake.kinds must not be empty when intake.enabled is true")
        return self


class NotesConfig(_Frozen):
    """`[notes]`: post-merge regression blame analysis and per-repo institutional memory."""

    enabled: bool = True
    retro_enabled: bool = False
    max_commits_per_scan: int = Field(10, ge=1, le=200)
    max_notes_per_file: int = Field(4, ge=1, le=20)
    max_notes_per_dir: int = Field(10, ge=1, le=50)
    max_injected_notes: int = Field(5, ge=0, le=15)
    pre_push_advisory: bool = True
    models: tuple[str, ...] = ()
    thinking: AgentThinking | None = None
    task_timeout_seconds: float = Field(180.0, gt=0)
    refactor_file_threshold: int = Field(40, ge=5)
    recent_days_threshold: int = Field(30, ge=1)


class PromptsConfig(_Frozen):
    """`[prompts]` table: template override dir plus named prompt fragments."""

    dir: Path | None = None
    fragments: dict[str, str] = Field(default_factory=dict)
    fragment_files: dict[str, Path] = Field(default_factory=dict)
    from_default_branch: bool | None = None

    @field_validator("dir")
    @classmethod
    def _anchor_dir(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        return None if value is None else _anchor(value, _base_dir(info))

    @field_validator("fragment_files")
    @classmethod
    def _anchor_fragment_files(cls, value: dict[str, Path], info: ValidationInfo) -> dict[str, Path]:
        base = _base_dir(info)
        return {name: _anchor(path, base) for name, path in value.items()}

    @model_validator(mode="after")
    def _disjoint_fragments(self) -> PromptsConfig:
        both = sorted(self.fragments.keys() & self.fragment_files.keys())
        if both:
            raise ValueError(f"prompt fragments defined both inline and as files: {', '.join(both)}")
        return self


def _dedupe_names(kind: str, names: Iterable[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"duplicate {kind} name {name!r}")
        seen.add(name)


class RepoProfile(_Frozen):
    """Fully-resolved policy for one repository.

    `agent`, `maintainers` and `reviewer_bots` hold only profile / repo
    overrides (plus the owning manifest's `[agent]` / `[bot]` values when
    several manifests are served); `Settings` falls back to the global ones.
    """

    enabled: bool = True
    toolchains: ToolchainConfig = Field(default_factory=ToolchainConfig)
    agent: AgentOverrides = Field(default_factory=AgentOverrides)
    maintainers: tuple[str, ...] | None = None
    reviewer_bots: tuple[str, ...] | None = None
    prompts_dirs: tuple[Path, ...] = ()
    prompt_fragments: dict[str, str] = Field(default_factory=dict)
    load_repo_prompt_fragments: bool = False
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    gates: tuple[GateSpec, ...] = ()
    artifact_caches: tuple[ArtifactCacheSpec, ...] = ()
    triage: TriageConfig = Field(default_factory=TriageConfig)
    pr_review: PrReviewConfig = Field(default_factory=PrReviewConfig)
    pr_template: PrTemplateConfig = Field(default_factory=PrTemplateConfig)
    release: ReleaseConfig = Field(default_factory=ReleaseConfig)
    intake: IntakeConfig = Field(default_factory=IntakeConfig)
    notes: NotesConfig = Field(default_factory=NotesConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)

    @model_validator(mode="after")
    def _unique_names(self) -> RepoProfile:
        _dedupe_names("gate", (gate.name for gate in self.gates))
        _dedupe_names("artifact cache", (cache.name for cache in self.artifact_caches))
        return self

    @property
    def uses_repo_build(self) -> bool:
        """Whether the operator selected any default-branch recipe or artifact definition."""
        return (
            any(step.recipe is not None for step in self.workspace.bootstrap)
            or any(gate.recipe is not None for gate in self.gates)
            or any(spec.from_repo for spec in self.artifact_caches)
        )

    @property
    def protects_repo_config(self) -> bool:
        """Whether incoming PRs must leave the repository's Robomp policy directory alone."""
        return self.load_repo_prompt_fragments or self.uses_repo_build

    def gates_for_stage(self, stage: GateStage) -> tuple[GateSpec, ...]:
        return tuple(gate for gate in self.gates if stage in gate.on)

    def effective_pr_review_areas(self) -> tuple[str, ...]:
        return self.pr_review.area_labels if self.pr_review.area_labels is not None else self.triage.area_labels

    def effective_pr_review_custom_dimensions(self) -> dict[str, CustomLabelDimension]:
        if self.pr_review.custom_dimensions is not None:
            return self.pr_review.custom_dimensions
        return self.triage.custom_dimensions


class PolicyOverrides(_Frozen):
    """One partial policy layer (top-level defaults, a profile, a repo, or the env bridge).

    `None` / unset means "inherit"; section models keep track of which keys
    were set explicitly so merging only applies those.
    """

    prompts_dir: Path | None = None
    prompts: PromptsConfig = Field(default_factory=PromptsConfig)
    workspace: WorkspaceConfig | None = None
    gates: tuple[GateSpec, ...] | None = None
    artifact_caches: tuple[ArtifactCacheSpec, ...] | None = None
    triage: TriageConfig | None = None
    pr_review: PrReviewConfig | None = None
    pr_template: PrTemplateConfig | None = None
    release: ReleaseConfig | None = None
    intake: IntakeConfig | None = None
    notes: NotesConfig | None = None
    media: MediaConfig | None = None
    toolchains: ToolchainConfig | None = None
    agent: AgentOverrides | None = None
    maintainers: tuple[str, ...] | None = None
    reviewer_bots: tuple[str, ...] | None = None

    @field_validator("prompts_dir")
    @classmethod
    def _anchor_prompts_dir(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        return None if value is None else _anchor(value, _base_dir(info))

    @model_validator(mode="after")
    def _single_prompts_dir(self) -> PolicyOverrides:
        if self.prompts_dir is not None and self.prompts.dir is not None:
            raise ValueError("set either prompts_dir or prompts.dir, not both")
        return self

    @property
    def effective_prompts_dir(self) -> Path | None:
        return self.prompts_dir if self.prompts_dir is not None else self.prompts.dir


class ProfileOverrides(PolicyOverrides):
    """`[profiles.<name>]`: a reusable policy layer, optionally extending another profile."""

    extends: str | None = None

    @field_validator("extends", mode="before")
    @classmethod
    def _blank_extends(cls, value: object) -> object:
        return _blank_to_none(value)


class RepoOverrides(PolicyOverrides):
    """`[repos."owner/repo"]`: optional profile reference plus overrides.

    `enabled = false` keeps the table but drops the repo from the allowlist.
    """

    profile: str | None = None
    enabled: bool = True

    @field_validator("profile", mode="before")
    @classmethod
    def _blank_profile(cls, value: object) -> object:
        return _blank_to_none(value)


def _builtin_profiles() -> Mapping[str, PolicyOverrides]:
    # Deferred: `robomp.builtin_profiles` builds its presets from this module's models.
    from robomp.builtin_profiles import BUILTIN_PROFILES

    return BUILTIN_PROFILES


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _merge_section(layers: Iterable[PolicyOverrides], attr: str, model: type[_M]) -> _M:
    merged: dict[str, Any] = {}
    for layer in layers:
        part = getattr(layer, attr)
        if part is not None:
            merged = _deep_merge(merged, part.model_dump(exclude_unset=True))
    return model.model_validate(merged)


def _last_set(layers: Iterable[PolicyOverrides], attr: str, default: _T) -> _T:
    result = default
    for layer in layers:
        value = getattr(layer, attr)
        if value is not None:
            result = value
    return result


def _load_fragments(prompts: PromptsConfig) -> dict[str, str]:
    loaded = dict(prompts.fragments)
    for name, path in prompts.fragment_files.items():
        if not path.is_file():
            raise ValueError(f"prompt fragment {name!r}: file {path} does not exist")
        loaded[name] = path.read_text(encoding="utf-8")
    return loaded


class FileConfig(PolicyOverrides):
    """Parsed `robomp.toml`. The inherited policy fields are the top-level defaults.

    Top-level `[agent]` is the global settings table feeding `Settings`
    (model / provider / thinking ...); `[profiles.*.agent]` and
    `[repos.*.agent]` are `AgentOverrides` layered on top of it.

    `name` names the manifest's dispatch lane (see `ManifestSet`).
    """

    name: str | None = Field(None, pattern=_SLUG_PATTERN)
    bot: dict[str, Any] = Field(default_factory=dict)
    github: dict[str, Any] = Field(default_factory=dict)
    agent: dict[str, Any] = Field(default_factory=dict)  # type: ignore[assignment]
    runtime: dict[str, Any] = Field(default_factory=dict)
    paths: dict[str, Any] = Field(default_factory=dict)
    server: dict[str, Any] = Field(default_factory=dict)
    rate_limit: dict[str, Any] = Field(default_factory=dict)
    question_autoclose: dict[str, Any] = Field(default_factory=dict)
    issue_index: dict[str, Any] = Field(default_factory=dict)
    retro: dict[str, Any] = Field(default_factory=dict)
    sandbox: dict[str, Any] = Field(default_factory=dict)

    gateway: GatewayConfig | None = None
    profiles: dict[str, ProfileOverrides] = Field(default_factory=dict)
    repos: dict[str, RepoOverrides] = Field(default_factory=dict)

    _config_dir: Path | None = PrivateAttr(default=None)
    _source_path: Path | None = PrivateAttr(default=None)

    @property
    def config_dir(self) -> Path | None:
        """Directory holding the parsed `robomp.toml` (None unless loaded via `load_file_config`)."""
        return self._config_dir

    @property
    def source_path(self) -> Path | None:
        """The parsed `robomp.toml` itself (None unless loaded via `load_file_config`)."""
        return self._source_path

    @property
    def lane_name(self) -> str:
        """`name`, else the manifest's directory name, else `"default"`."""
        if self.name is not None:
            return self.name
        if self._config_dir is not None and self._config_dir.name:
            return self._config_dir.name
        return "default"

    @property
    def label(self) -> str:
        """Human-readable manifest identity for error messages."""
        return f"{self.lane_name!r} ({self._source_path})" if self._source_path is not None else repr(self.lane_name)

    @field_validator("name", mode="before")
    @classmethod
    def _blank_name(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator(*_GLOBAL_SECTION_FIELDS)
    @classmethod
    def _known_section_keys(cls, value: dict[str, Any], info: ValidationInfo) -> dict[str, Any]:
        section = str(info.field_name)
        allowed = _GLOBAL_SECTION_FIELDS[section]
        unknown = sorted(value.keys() - allowed.keys())
        if unknown:
            raise ValueError(
                f"unknown key(s) in [{section}]: {', '.join(unknown)} (allowed: {', '.join(sorted(allowed))})"
            )
        if section == "paths":
            base = _base_dir(info)
            return {key: str(_anchor(Path(str(raw)), base)) for key, raw in value.items()}
        return value

    @field_validator("repos", mode="before")
    @classmethod
    def _normalize_repo_keys(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized: dict[str, Any] = {}
        for raw_key, entry in value.items():
            key = str(raw_key).strip().lower()
            if not _REPO_KEY_RE.match(key):
                raise ValueError(f"repo key {raw_key!r} must look like 'owner/repo'")
            if key in normalized:
                raise ValueError(f"repo {raw_key!r} is configured more than once (keys are case-insensitive)")
            normalized[key] = entry
        return normalized

    @field_validator("profiles")
    @classmethod
    def _reserved_profile_names(cls, value: dict[str, ProfileOverrides]) -> dict[str, ProfileOverrides]:
        reserved = sorted(name for name in value if name.startswith(_BUILTIN_PREFIX))
        if reserved:
            raise ValueError(f"profile names starting with {_BUILTIN_PREFIX!r} are reserved: {', '.join(reserved)}")
        return value

    @model_validator(mode="after")
    def _top_level_logins_under_bot(self) -> FileConfig:
        if self.maintainers is not None or self.reviewer_bots is not None:
            raise ValueError(
                "set global maintainers / reviewer_bots under [bot]; "
                "top-level keys are only for [profiles.*] and [repos.*] tables"
            )
        return self

    @model_validator(mode="after")
    def _profiles_exist(self) -> FileConfig:
        for name in self.profiles:
            self._resolve_profile_chain(name)
        builtins = _builtin_profiles()
        for repo, overrides in self.repos.items():
            profile = overrides.profile
            if profile is not None and profile not in self.profiles and profile not in builtins:
                raise ValueError(
                    f"repo {repo!r} references unknown profile {profile!r} (known: {self._known_profiles()})"
                )
        return self

    def _known_profiles(self) -> str:
        return ", ".join([*sorted(self.profiles), *sorted(_builtin_profiles())])

    def _resolve_profile_chain(self, name: str) -> list[PolicyOverrides]:
        """Profile `name` plus every profile it `extends`, base first."""
        builtins = _builtin_profiles()
        chain: list[PolicyOverrides] = []
        seen: list[str] = []
        current: str | None = name
        while current is not None:
            if current in seen:
                raise ValueError(f"profile cycle: {' -> '.join([*seen, current])}")
            layer: PolicyOverrides
            if current in self.profiles:
                layer = self.profiles[current]
                parent = self.profiles[current].extends
            elif current in builtins:
                layer = builtins[current]
                parent = None
            else:
                referrer = f"profile {seen[-1]!r} extends" if seen else "reference to"
                raise ValueError(f"{referrer} unknown profile {current!r} (known: {self._known_profiles()})")
            seen.append(current)
            chain.append(layer)
            current = parent
        chain.reverse()
        return chain

    def _layers(
        self, repo: str, env_overrides: PolicyOverrides | None = None
    ) -> tuple[list[PolicyOverrides], RepoOverrides | None]:
        """Policy layers for `repo`, lowest precedence first: defaults, env, profile chain, repo."""
        repo_layer = self.repos.get(repo.strip().lower())
        layers: list[PolicyOverrides] = [self]
        if env_overrides is not None:
            layers.append(env_overrides)
        if repo_layer is not None:
            if repo_layer.profile is not None:
                layers.extend(self._resolve_profile_chain(repo_layer.profile))
            layers.append(repo_layer)
        return layers, repo_layer

    def configured_repos(self) -> frozenset[str]:
        """Repos with a `[repos]` table that are not `enabled = false`."""
        return frozenset(repo for repo, overrides in self.repos.items() if overrides.enabled)

    def all_declared_repos(self) -> frozenset[str]:
        """Every `[repos]` key, including disabled ones."""
        return frozenset(self.repos)

    def _allowlist_entries(self) -> tuple[str, ...]:
        """`[github].repo_allowlist` entries, lowercased."""
        raw = self.github.get("repo_allowlist", "")
        pieces = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
        return tuple(name for name in (str(piece).strip().lower() for piece in pieces) if name)

    def allowlisted_repos(self) -> tuple[str, ...]:
        """`[github].repo_allowlist` plus enabled `[repos]` keys, minus `enabled = false` repos."""
        enabled = self.configured_repos()
        disabled = self.all_declared_repos() - enabled
        names = [*self._allowlist_entries(), *sorted(enabled)]
        return tuple(dict.fromkeys(name for name in names if name not in disabled))

    def claimed_repos(self) -> frozenset[str]:
        """Every repo this manifest names: `[repos]` keys (disabled included) and allowlist entries."""
        return self.all_declared_repos() | frozenset(self._allowlist_entries())

    def scoped_overrides(self) -> PolicyOverrides:
        """`[agent]` model / provider / thinking and `[bot]` maintainers / reviewer_bots as a policy layer.

        Multi-manifest deployments layer this directly above the manifest's
        top-level defaults so each manifest's agent and logins stay with its repos.
        """
        agent = {key: _coerce_csv(self.agent[key]) for key in ("model", "provider") if key in self.agent}
        if "thinking" in self.agent:
            agent["thinking"] = self.agent["thinking"]
        logins = {key: _csv_tuple(self.bot[key]) for key in ("maintainers", "reviewer_bots") if key in self.bot}
        return PolicyOverrides(agent=AgentOverrides(**agent) if agent else None, **logins)

    def _policy_stacks(self, *, include_profiles: bool) -> list[list[PolicyOverrides]]:
        """Layer stacks for the top-level defaults, optionally every `[profiles]` entry, then each enabled repo."""
        stacks: list[list[PolicyOverrides]] = [[self]]
        if include_profiles:
            stacks.extend([self, *self._resolve_profile_chain(name)] for name in self.profiles)
        stacks.extend(self._layers(repo)[0] for repo in sorted(self.configured_repos()))
        return stacks

    def all_toolchain_configs(self) -> tuple[ToolchainConfig, ...]:
        """Distinct non-empty merged toolchains of the top-level defaults and every enabled repo
        (whose stacks include the profiles they reference)."""
        unique: dict[str, ToolchainConfig] = {}
        for layers in self._policy_stacks(include_profiles=False):
            toolchains = _merge_section(layers, "toolchains", ToolchainConfig)
            if not toolchains.is_empty:
                unique.setdefault(json.dumps(toolchains.model_dump(), sort_keys=True), toolchains)
        return tuple(unique.values())

    def all_shared_caches(self) -> tuple[SharedCacheSpec, ...]:
        """`workspace.shared_caches` across defaults, profiles, and enabled repos, one per absolute path."""
        return _distinct_caches(
            spec
            for layers in self._policy_stacks(include_profiles=True)
            for spec in _merge_section(layers, "workspace", WorkspaceConfig).shared_caches
        )

    def all_home_files(self) -> dict[str, str]:
        """`workspace.home_files` merged across defaults, profiles, then enabled repos (later wins)."""
        merged: dict[str, str] = {}
        for layers in self._policy_stacks(include_profiles=True):
            merged.update(_merge_section(layers, "workspace", WorkspaceConfig).home_files)
        return merged

    def all_configured_models(self) -> tuple[str, ...]:
        """Every model id named in `[agent].model`, profile / repo `agent.model`, and `release.models`."""
        models: dict[str, None] = {}
        raw_global = self.agent.get("model")
        for model in _split_models(None if raw_global is None else str(raw_global)):
            models.setdefault(model)
        for layers in self._policy_stacks(include_profiles=True):
            for model in _split_models(_merge_section(layers[1:], "agent", AgentOverrides).model):
                models.setdefault(model)
            for entry in _merge_section(layers, "release", ReleaseConfig).models:
                for model in _split_models(entry):
                    models.setdefault(model)
            for entry in _merge_section(layers, "notes", NotesConfig).models:
                for model in _split_models(entry):
                    models.setdefault(model)
            for entry in _merge_section(layers, "intake", IntakeConfig).models:
                for model in _split_models(entry):
                    models.setdefault(model)
        return tuple(models)

    def all_intake_env_vars(self) -> frozenset[str]:
        """Every env var name referenced by any `[intake]` block in this manifest."""
        names: set[str] = set()
        for layers in self._policy_stacks(include_profiles=True):
            cfg = _merge_section(layers, "intake", IntakeConfig)
            names.add(cfg.url_env)
            names.add(cfg.token_env)
            names.add(cfg.push_token_env)
        return frozenset(names)

    def resolve_repo(
        self, repo: str, *, env_overrides: PolicyOverrides | None = None, scope_globals: bool = False
    ) -> RepoProfile:
        """Merge defaults <- `env_overrides` <- profile chain <- repo into a `RepoProfile`.

        Unknown repos resolve to the top-level defaults (plus `env_overrides`).
        `scope_globals` adds `scoped_overrides()` right above the defaults.
        """
        layers, repo_layer = self._layers(repo, env_overrides)
        if scope_globals:
            layers.insert(1, self.scoped_overrides())
        # The top-level `[agent]` table is a global settings section, not `AgentOverrides`.
        agent_layers = layers[1:]
        inherit_logins: tuple[str, ...] | None = None

        prompts_dirs: dict[Path, None] = {}
        for layer in reversed(layers):
            directory = layer.effective_prompts_dir
            if directory is not None:
                prompts_dirs.setdefault(directory)

        fragments: dict[str, str] = {}
        load_repo_prompt_fragments = False
        for layer in layers:
            fragments.update(_load_fragments(layer.prompts))
            if layer.prompts.from_default_branch is not None:
                load_repo_prompt_fragments = layer.prompts.from_default_branch

        return RepoProfile(
            enabled=repo_layer.enabled if repo_layer is not None else True,
            toolchains=_merge_section(layers, "toolchains", ToolchainConfig),
            agent=_merge_section(agent_layers, "agent", AgentOverrides),
            maintainers=_last_set(layers, "maintainers", inherit_logins),
            reviewer_bots=_last_set(layers, "reviewer_bots", inherit_logins),
            prompts_dirs=tuple(prompts_dirs),
            prompt_fragments=fragments,
            load_repo_prompt_fragments=load_repo_prompt_fragments,
            workspace=_merge_section(layers, "workspace", WorkspaceConfig),
            gates=_last_set(layers, "gates", ()),
            artifact_caches=_last_set(layers, "artifact_caches", ()),
            triage=_merge_section(layers, "triage", TriageConfig),
            pr_review=_merge_section(layers, "pr_review", PrReviewConfig),
            pr_template=_merge_section(layers, "pr_template", PrTemplateConfig),
            release=_merge_section(layers, "release", ReleaseConfig),
            intake=_merge_section(layers, "intake", IntakeConfig),
            notes=_merge_section(layers, "notes", NotesConfig),
            media=_merge_section(layers, "media", MediaConfig),
        )

    def flat_env_defaults(self) -> dict[str, Any]:
        """Global tables flattened to `Settings` field names (only explicitly-set keys).

        Enabled `[repos]` keys are appended to `repo_allowlist_raw`; repos
        with `enabled = false` are removed from it.
        """
        out: dict[str, Any] = {}
        for section, mapping in _GLOBAL_SECTION_FIELDS.items():
            for key, value in getattr(self, section).items():
                out[mapping[key]] = value
        if self.repos:
            out["repo_allowlist_raw"] = ",".join(self.allowlisted_repos())
        return out


@dataclass(frozen=True, slots=True)
class Lane:
    """A manifest's share of the worker pool: its repos and optional concurrency cap."""

    name: str
    capacity: int | None
    repos: frozenset[str]


def _shared_global_items(manifest: FileConfig) -> dict[tuple[str, str], Any]:
    """`(section, key) -> value` of every deployment-wide global key the manifest sets."""
    items: dict[tuple[str, str], Any] = {}
    for section in _GLOBAL_SECTION_FIELDS:
        skip = _SCOPED_GLOBAL_KEYS.get(section, frozenset()) | _UNIONED_GLOBAL_KEYS.get(section, frozenset())
        for key, value in getattr(manifest, section).items():
            if key not in skip:
                items[(section, key)] = value
    return items


class ManifestSet:
    """One or more `robomp.toml` manifests served by a single deployment.

    Each manifest owns its repos and forms one dispatch `Lane`. With several
    manifests, `[agent]` model / provider / thinking and `[bot]` maintainers /
    reviewer_bots become the lowest policy layer of the owning manifest's repos
    and `[runtime].max_concurrency` caps its lane; every other global key is
    deployment-wide and must agree across manifests. A single manifest behaves
    exactly like the plain `FileConfig` (globals feed `Settings`, uncapped lane).
    """

    __slots__ = ("_owners", "manifests")

    def __init__(self, manifests: Sequence[FileConfig]) -> None:
        if not manifests:
            raise ValueError("at least one robomp.toml manifest is required")
        self.manifests: tuple[FileConfig, ...] = tuple(manifests)
        self._owners: dict[str, FileConfig] = {}
        self._validate()

    def _validate(self) -> None:
        lane_owner: dict[str, FileConfig] = {}
        for manifest in self.manifests:
            other = lane_owner.setdefault(manifest.lane_name, manifest)
            if other is not manifest:
                raise ValueError(
                    f"manifests {other.label} and {manifest.label} share lane name {manifest.lane_name!r}; "
                    "set a distinct top-level `name` in one of them"
                )
            for repo in sorted(manifest.claimed_repos()):
                owner = self._owners.setdefault(repo, manifest)
                if owner is not manifest:
                    raise ValueError(f"repo {repo!r} is declared in both manifests {owner.label} and {manifest.label}")
        if len(self.manifests) == 1:
            return
        for manifest in self.manifests:
            try:
                manifest.scoped_overrides()
            except ValueError as exc:
                raise ValueError(f"manifest {manifest.label}: invalid [agent] / [bot] value: {exc}") from exc
        self.lanes()
        shared: dict[tuple[str, str], tuple[FileConfig, Any]] = {}
        for manifest in self.manifests:
            for (section, key), value in _shared_global_items(manifest).items():
                first = shared.setdefault((section, key), (manifest, value))
                if first[1] != value:
                    raise ValueError(
                        f"manifests {first[0].label} and {manifest.label} set different values for "
                        f"[{section}].{key}: {first[1]!r} vs {value!r}"
                    )
        gateways = [(m, m.gateway) for m in self.manifests if m.gateway is not None]
        for manifest, gateway in gateways[1:]:
            if gateway != gateways[0][1]:
                raise ValueError(f"manifests {gateways[0][0].label} and {manifest.label} configure different [gateway]")
        home_files: dict[str, tuple[FileConfig, str]] = {}
        for manifest in self.manifests:
            for relpath, content in manifest.all_home_files().items():
                first_home = home_files.setdefault(relpath, (manifest, content))
                if first_home[1] != content:
                    raise ValueError(
                        f"manifests {first_home[0].label} and {manifest.label} set different content "
                        f"for workspace.home_files {relpath!r}"
                    )

    @property
    def scoped(self) -> bool:
        """True when manifests scope their agent / login / concurrency keys (several manifests)."""
        return len(self.manifests) > 1

    @property
    def config_dirs(self) -> tuple[Path, ...]:
        return tuple(m.config_dir for m in self.manifests if m.config_dir is not None)

    @property
    def gateway(self) -> GatewayConfig | None:
        return next((m.gateway for m in self.manifests if m.gateway is not None), None)

    def owner(self, repo: str) -> FileConfig | None:
        """The manifest declaring `repo` (in `[repos]` or its allowlist), if any."""
        return self._owners.get(repo.strip().lower())

    def configured_repos(self) -> frozenset[str]:
        return frozenset().union(*(m.configured_repos() for m in self.manifests))

    def all_declared_repos(self) -> frozenset[str]:
        return frozenset().union(*(m.all_declared_repos() for m in self.manifests))

    def resolve_repo(self, repo: str, *, env_overrides: PolicyOverrides | None = None) -> RepoProfile:
        """Resolve `repo` in its owning manifest; unknown repos get the first manifest's defaults."""
        manifest = self.owner(repo) or self.manifests[0]
        return manifest.resolve_repo(repo, env_overrides=env_overrides, scope_globals=self.scoped)

    def flat_env_defaults(self) -> dict[str, Any]:
        """Deployment-wide `Settings` defaults: the single manifest's globals, or the
        shared (conflict-checked) globals of every manifest with the allowlists unioned."""
        if not self.scoped:
            return self.manifests[0].flat_env_defaults()
        scoped_fields = {
            _GLOBAL_SECTION_FIELDS[section][key] for section, keys in _SCOPED_GLOBAL_KEYS.items() for key in keys
        }
        out: dict[str, Any] = {}
        for manifest in self.manifests:
            for name, value in manifest.flat_env_defaults().items():
                if name not in scoped_fields:
                    out[name] = value
        out["repo_allowlist_raw"] = ",".join(
            dict.fromkeys(repo for m in self.manifests for repo in m.allowlisted_repos())
        )
        return out

    def lanes(self) -> tuple[Lane, ...]:
        """One lane per manifest; capacities come from `[runtime].max_concurrency` only when scoped."""
        lanes: list[Lane] = []
        for manifest in self.manifests:
            raw = manifest.runtime.get("max_concurrency") if self.scoped else None
            capacity = None if raw is None else int(raw)
            if capacity is not None and capacity < 1:
                raise ValueError(f"manifest {manifest.label}: [runtime].max_concurrency must be >= 1, got {capacity}")
            lanes.append(Lane(manifest.lane_name, capacity, frozenset(manifest.allowlisted_repos())))
        return tuple(lanes)

    def all_toolchain_configs(self) -> tuple[ToolchainConfig, ...]:
        unique: dict[str, ToolchainConfig] = {}
        for manifest in self.manifests:
            for toolchains in manifest.all_toolchain_configs():
                unique.setdefault(json.dumps(toolchains.model_dump(), sort_keys=True), toolchains)
        return tuple(unique.values())

    def all_shared_caches(self) -> tuple[SharedCacheSpec, ...]:
        return _distinct_caches(spec for m in self.manifests for spec in m.all_shared_caches())

    def all_home_files(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for manifest in self.manifests:
            merged.update(manifest.all_home_files())
        return merged

    def all_configured_models(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(model for m in self.manifests for model in m.all_configured_models()))


def load_file_config(path: Path) -> FileConfig:
    """Parse a `robomp.toml`; relative paths resolve against its directory."""
    path = Path(path).expanduser()
    with path.open("rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: invalid TOML: {exc}") from exc
    config_dir = path.absolute().parent
    config = FileConfig.model_validate(data, context={"base_dir": config_dir})
    config._config_dir = config_dir
    config._source_path = path.absolute()
    return config


def load_manifests(paths: Sequence[Path]) -> ManifestSet:
    """Parse every manifest and validate them as one deployment (see `ManifestSet`)."""
    return ManifestSet(tuple(load_file_config(path) for path in paths))
