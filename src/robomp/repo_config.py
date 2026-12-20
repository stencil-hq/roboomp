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
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Iterable, Mapping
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
    },
    "rate_limit": {
        "window_seconds": "rate_limit_window_seconds",
        "default": "rate_limit_default",
        "contributor": "rate_limit_contributor",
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
    "sandbox": {
        "group": "slot_group",
        "uid_base": "slot_uid_base",
        "isolation": "slot_isolation",
    },
}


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


class BootstrapStep(_Frozen):
    """Workspace setup command run before an agent session starts."""

    name: str
    command: tuple[str, ...] = Field(min_length=1)
    when_files: tuple[str, ...] = ()
    timeout: float = Field(300.0, gt=0)
    best_effort: bool = True


class GateSpec(_Frozen):
    """Check the bot runs before pushing, opening a PR, or retagging."""

    name: str
    command: tuple[str, ...] = Field(min_length=1)
    on: tuple[GateStage, ...] = Field(("push", "open_pr", "retag"), min_length=1)
    mutates: bool = False
    when_files: tuple[str, ...] = ()
    when_package_json_script: str | None = None
    timeout: float = Field(600.0, gt=0)


class SharedCacheSpec(_Frozen):
    """Host cache directory shared across workspaces, exported via `env`."""

    name: str
    path: str
    env: str


class PrivateCacheSpec(_Frozen):
    """Per-workspace cache directory (relative to the workspace), exported via `env`."""

    name: str
    relpath: str
    env: str


class ArtifactCacheSpec(_Frozen):
    """Build-output cache keyed by git tree hashes of `key_paths`."""

    name: str = Field(pattern=_SLUG_PATTERN)
    key_paths: tuple[str, ...] = Field(min_length=1)
    output_dir: str = Field(min_length=1)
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
    required_sections: tuple[str, ...] = ("## Repro", "## Cause", "## Fix", "## Verification")
    require_closing_keyword: bool = True
    branch_prefix: str = Field("farm", pattern=_SLUG_PATTERN)


class MediaConfig(_Frozen):
    """`[media]`: where images that bot-authored PR and comment bodies embed are published.

    Worktree images referenced from a body are committed, content-addressed, to
    `branch` (an orphan branch the bot creates on first use) and linked by commit.
    """

    branch: str = Field("robomp-assets", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    max_image_bytes: int = Field(8 * 1024**2, gt=0)

    @field_validator("branch")
    @classmethod
    def _plain_branch(cls, value: str) -> str:
        if ".." in value or value.endswith(("/", ".lock")) or "//" in value:
            raise ValueError(f"media.branch is not a valid branch name: {value!r}")
        return value


class ReleaseConfig(_Frozen):
    enabled: bool = False
    commit_prefix: str = "chore: bump version to "
    tag_prefix: str = "v"
    max_rounds: int = Field(5, ge=1)
    task_timeout_seconds: float = Field(3600.0, gt=0)
    models: tuple[str, ...] = ()


class PromptsConfig(_Frozen):
    """`[prompts]` table: template override dir plus named prompt fragments."""

    dir: Path | None = None
    fragments: dict[str, str] = Field(default_factory=dict)
    fragment_files: dict[str, Path] = Field(default_factory=dict)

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
    overrides; `Settings` falls back to the global `[agent]` / `[bot]` values.
    """

    enabled: bool = True
    toolchains: ToolchainConfig = Field(default_factory=ToolchainConfig)
    agent: AgentOverrides = Field(default_factory=AgentOverrides)
    maintainers: tuple[str, ...] | None = None
    reviewer_bots: tuple[str, ...] | None = None
    prompts_dirs: tuple[Path, ...] = ()
    prompt_fragments: dict[str, str] = Field(default_factory=dict)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    gates: tuple[GateSpec, ...] = ()
    artifact_caches: tuple[ArtifactCacheSpec, ...] = ()
    triage: TriageConfig = Field(default_factory=TriageConfig)
    pr_review: PrReviewConfig = Field(default_factory=PrReviewConfig)
    pr_template: PrTemplateConfig = Field(default_factory=PrTemplateConfig)
    release: ReleaseConfig = Field(default_factory=ReleaseConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)

    @model_validator(mode="after")
    def _unique_names(self) -> RepoProfile:
        _dedupe_names("gate", (gate.name for gate in self.gates))
        _dedupe_names("artifact cache", (cache.name for cache in self.artifact_caches))
        return self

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
    """

    bot: dict[str, Any] = Field(default_factory=dict)
    github: dict[str, Any] = Field(default_factory=dict)
    agent: dict[str, Any] = Field(default_factory=dict)  # type: ignore[assignment]
    runtime: dict[str, Any] = Field(default_factory=dict)
    paths: dict[str, Any] = Field(default_factory=dict)
    server: dict[str, Any] = Field(default_factory=dict)
    rate_limit: dict[str, Any] = Field(default_factory=dict)
    question_autoclose: dict[str, Any] = Field(default_factory=dict)
    issue_index: dict[str, Any] = Field(default_factory=dict)
    sandbox: dict[str, Any] = Field(default_factory=dict)

    gateway: GatewayConfig | None = None
    profiles: dict[str, ProfileOverrides] = Field(default_factory=dict)
    repos: dict[str, RepoOverrides] = Field(default_factory=dict)

    _config_dir: Path | None = PrivateAttr(default=None)

    @property
    def config_dir(self) -> Path | None:
        """Directory holding the parsed `robomp.toml` (None unless loaded via `load_file_config`)."""
        return self._config_dir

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

    def all_shared_cache_paths(self) -> tuple[str, ...]:
        """Distinct absolute `workspace.shared_caches` paths across defaults, profiles, and enabled repos."""
        paths: dict[str, None] = {}
        for layers in self._policy_stacks(include_profiles=True):
            for spec in _merge_section(layers, "workspace", WorkspaceConfig).shared_caches:
                if PurePosixPath(spec.path).is_absolute():
                    paths.setdefault(spec.path)
        return tuple(paths)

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
        return tuple(models)

    def resolve_repo(self, repo: str, *, env_overrides: PolicyOverrides | None = None) -> RepoProfile:
        """Merge defaults <- `env_overrides` <- profile chain <- repo into a `RepoProfile`.

        Unknown repos resolve to the top-level defaults (plus `env_overrides`).
        """
        layers, repo_layer = self._layers(repo, env_overrides)
        # The top-level `[agent]` table is a global settings section, not `AgentOverrides`.
        agent_layers = layers[1:]
        inherit_logins: tuple[str, ...] | None = None

        prompts_dirs: dict[Path, None] = {}
        for layer in reversed(layers):
            directory = layer.effective_prompts_dir
            if directory is not None:
                prompts_dirs.setdefault(directory)

        fragments: dict[str, str] = {}
        for layer in layers:
            fragments.update(_load_fragments(layer.prompts))

        return RepoProfile(
            enabled=repo_layer.enabled if repo_layer is not None else True,
            toolchains=_merge_section(layers, "toolchains", ToolchainConfig),
            agent=_merge_section(agent_layers, "agent", AgentOverrides),
            maintainers=_last_set(layers, "maintainers", inherit_logins),
            reviewer_bots=_last_set(layers, "reviewer_bots", inherit_logins),
            prompts_dirs=tuple(prompts_dirs),
            prompt_fragments=fragments,
            workspace=_merge_section(layers, "workspace", WorkspaceConfig),
            gates=_last_set(layers, "gates", ()),
            artifact_caches=_last_set(layers, "artifact_caches", ()),
            triage=_merge_section(layers, "triage", TriageConfig),
            pr_review=_merge_section(layers, "pr_review", PrReviewConfig),
            pr_template=_merge_section(layers, "pr_template", PrTemplateConfig),
            release=_merge_section(layers, "release", ReleaseConfig),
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
            existing = out.get("repo_allowlist_raw", "")
            pieces = existing if isinstance(existing, (list, tuple)) else str(existing).split(",")
            names = [str(piece).strip().lower() for piece in pieces]
            enabled = self.configured_repos()
            names.extend(sorted(enabled))
            disabled = self.all_declared_repos() - enabled
            out["repo_allowlist_raw"] = ",".join(dict.fromkeys(name for name in names if name and name not in disabled))
        return out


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
    return config
