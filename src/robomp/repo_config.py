"""Structured `robomp.toml` configuration: named profiles and per-repo policy.

Layering for a repo, lowest -> highest precedence:

    top-level defaults <- env bridge (Settings) <- [profiles.<name>] <- [repos."owner/repo"]

Merging: dict-shaped sections (`workspace`, `triage`, `pr_review`,
`pr_template`, `release`, nested `env` / `custom_dimensions`, prompt
fragments) deep-merge key by key; any list a narrower layer sets explicitly
(`gates`, `artifact_caches`, `workspace.bootstrap`, label lists, ...) replaces
the inherited one wholesale. `prompts_dirs` stack instead of replacing:
repo dir first, then profile dir, then the top-level dir.

Every table rejects unknown keys so typos fail at load time.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

GateStage = Literal["push", "open_pr", "retag"]

_M = TypeVar("_M", bound=BaseModel)
_T = TypeVar("_T")

_SLUG_PATTERN = r"^[a-z0-9][a-z0-9._-]*$"
_REPO_KEY_RE = re.compile(r"^[^/\s]+/[^/\s]+$")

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
        return self


class WorkspaceConfig(_Frozen):
    bootstrap: tuple[BootstrapStep, ...] = ()
    reclaim_dirs: tuple[str, ...] = ()
    reclaim_max_depth: int = Field(4, ge=1)
    shared_caches: tuple[SharedCacheSpec, ...] = ()
    private_caches: tuple[PrivateCacheSpec, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)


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
    """Fully-resolved policy for one repository."""

    prompts_dirs: tuple[Path, ...] = ()
    prompt_fragments: dict[str, str] = Field(default_factory=dict)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    gates: tuple[GateSpec, ...] = ()
    artifact_caches: tuple[ArtifactCacheSpec, ...] = ()
    triage: TriageConfig = Field(default_factory=TriageConfig)
    pr_review: PrReviewConfig = Field(default_factory=PrReviewConfig)
    pr_template: PrTemplateConfig = Field(default_factory=PrTemplateConfig)
    release: ReleaseConfig = Field(default_factory=ReleaseConfig)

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


class RepoOverrides(PolicyOverrides):
    """`[repos."owner/repo"]`: optional profile reference plus overrides."""

    profile: str | None = None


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
    """Parsed `robomp.toml`. The inherited policy fields are the top-level defaults."""

    bot: dict[str, Any] = Field(default_factory=dict)
    github: dict[str, Any] = Field(default_factory=dict)
    agent: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)
    paths: dict[str, Any] = Field(default_factory=dict)
    server: dict[str, Any] = Field(default_factory=dict)
    rate_limit: dict[str, Any] = Field(default_factory=dict)
    question_autoclose: dict[str, Any] = Field(default_factory=dict)
    issue_index: dict[str, Any] = Field(default_factory=dict)
    sandbox: dict[str, Any] = Field(default_factory=dict)

    profiles: dict[str, PolicyOverrides] = Field(default_factory=dict)
    repos: dict[str, RepoOverrides] = Field(default_factory=dict)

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

    @model_validator(mode="after")
    def _profiles_exist(self) -> FileConfig:
        for repo, overrides in self.repos.items():
            if overrides.profile is not None and overrides.profile not in self.profiles:
                known = ", ".join(sorted(self.profiles)) or "none defined"
                raise ValueError(f"repo {repo!r} references unknown profile {overrides.profile!r} (known: {known})")
        return self

    def configured_repos(self) -> frozenset[str]:
        return frozenset(self.repos)

    def resolve_repo(self, repo: str, *, env_overrides: PolicyOverrides | None = None) -> RepoProfile:
        """Merge defaults <- `env_overrides` <- profile <- repo into a `RepoProfile`.

        Unknown repos resolve to the top-level defaults (plus `env_overrides`).
        """
        repo_layer = self.repos.get(repo.strip().lower())
        profile_layer = self.profiles[repo_layer.profile] if repo_layer and repo_layer.profile else None
        layers = [layer for layer in (self, env_overrides, profile_layer, repo_layer) if layer is not None]

        prompts_dirs: dict[Path, None] = {}
        for layer in reversed(layers):
            directory = layer.effective_prompts_dir
            if directory is not None:
                prompts_dirs.setdefault(directory)

        fragments: dict[str, str] = {}
        for layer in layers:
            fragments.update(_load_fragments(layer.prompts))

        return RepoProfile(
            prompts_dirs=tuple(prompts_dirs),
            prompt_fragments=fragments,
            workspace=_merge_section(layers, "workspace", WorkspaceConfig),
            gates=_last_set(layers, "gates", ()),
            artifact_caches=_last_set(layers, "artifact_caches", ()),
            triage=_merge_section(layers, "triage", TriageConfig),
            pr_review=_merge_section(layers, "pr_review", PrReviewConfig),
            pr_template=_merge_section(layers, "pr_template", PrTemplateConfig),
            release=_merge_section(layers, "release", ReleaseConfig),
        )

    def flat_env_defaults(self) -> dict[str, Any]:
        """Global tables flattened to `Settings` field names (only explicitly-set keys).

        `[repos]` keys are appended to `repo_allowlist_raw`.
        """
        out: dict[str, Any] = {}
        for section, mapping in _GLOBAL_SECTION_FIELDS.items():
            for key, value in getattr(self, section).items():
                out[mapping[key]] = value
        if self.repos:
            existing = out.get("repo_allowlist_raw", "")
            pieces = existing if isinstance(existing, (list, tuple)) else str(existing).split(",")
            names = [str(piece).strip().lower() for piece in pieces]
            names.extend(sorted(self.repos))
            out["repo_allowlist_raw"] = ",".join(dict.fromkeys(name for name in names if name))
        return out


def load_file_config(path: Path) -> FileConfig:
    """Parse a `robomp.toml`; relative paths resolve against its directory."""
    path = Path(path).expanduser()
    with path.open("rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: invalid TOML: {exc}") from exc
    return FileConfig.model_validate(data, context={"base_dir": path.absolute().parent})
