"""Prompt template loader + renderer.

Templates use a tiny mustache-style language. We do not import a real
template engine: the rules are deliberately restrictive (no expressions, no
code execution) so a malformed prompt cannot render with surprising
side-effects.

- `{{dotted.path}}` substitutes a scope value (missing -> "", list/tuple ->
  comma-joined).
- `{{#if dotted.path}}...{{else}}...{{/if}}` keeps one branch depending on the
  value's truthiness (whitespace-only strings are falsy). Blocks nest. A block
  tag alone on its line consumes that line, and a standalone block that renders
  empty also drops one of the blank lines around it.
- Unbalanced or malformed block tags raise `ValueError`.

Resolution for template `<name>`, highest precedence first:

1. the first `<dir>/<name>` in `RepoProfile.prompts_dirs` (repo -> profile ->
   global), else the bundled `robomp.prompts/<name>`;
2. plus every `<dir>/<stem>.append.md` (lowest -> highest precedence), appended
   after a blank line.

TOML data files layer instead of replacing: `host_tools.toml` deep-merges
tables and `todo_phases.toml` replaces whole task kinds.

Every template also sees the repo policy (`default_branch`, `gates`, `triage`,
`pr_review`, `pr_template`) and `custom.<name>` fragments loaded from
`<dir>/fragments/<name>.md` and overlaid by `RepoProfile.prompt_fragments`.
"""

from __future__ import annotations

import re
import stat
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cache, lru_cache
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from robomp.git_ops import DirtyState
from robomp.github_client import CommentInfo, IssueIndexEntry, IssueInfo, PullRequestInfo, RepoInfo
from robomp.issue_index import entry_state
from robomp.repo_config import FEATURE_TYPES, CustomLabelDimension, GateSpec, RepoProfile
from robomp.sandbox import Workspace, is_pr_head_branch
from robomp.steering import Speaker

if TYPE_CHECKING:
    from robomp.worker import ReleaseTaskContext

_BUNDLED_PACKAGE = "robomp.prompts"
STANDARD_FRAGMENTS: tuple[str, ...] = (
    "philosophy",
    "triage_rules",
    "merit_gate",
    "pr_review_rubric",
    "release_notes",
)

# ---------------------------------------------------------------------------
# Template engine
# ---------------------------------------------------------------------------

_TAG = re.compile(
    r"\{\{\s*(?:"
    r"#if\s+(?P<cond>[A-Za-z0-9_.]+)"
    r"|(?P<els>else)"
    r"|(?P<endif>/if)"
    r"|(?P<var>[A-Za-z0-9_.]+)"
    r"|(?P<bad>[#/][^{}]*)"
    r")\s*\}\}"
)


@dataclass(frozen=True, slots=True)
class _Var:
    path: str


@dataclass(frozen=True, slots=True)
class _If:
    path: str
    then: tuple[_Node, ...]
    otherwise: tuple[_Node, ...]
    standalone: bool


_Node = str | _Var | _If


@dataclass(slots=True)
class _Frame:
    path: str
    line: int
    standalone: bool
    then: list[_Node]
    otherwise: list[_Node] | None = None

    @property
    def current(self) -> list[_Node]:
        return self.then if self.otherwise is None else self.otherwise


class _Gap:
    """Marks a standalone block that rendered empty (see `_join`)."""


_GAP = _Gap()


def _line_of(template: str, index: int) -> int:
    return template.count("\n", 0, index) + 1


@lru_cache(maxsize=512)
def _parse(template: str) -> tuple[_Node, ...]:
    root: list[_Node] = []
    stack: list[_Frame] = []
    pos = 0
    for match in _TAG.finditer(template):
        kind = match.lastgroup
        start, end = match.start(), match.end()
        if kind == "bad":
            raise ValueError(f"malformed template tag {match.group(0)!r} at line {_line_of(template, start)}")
        standalone = False
        if kind != "var":
            line_start = template.rfind("\n", 0, start) + 1
            newline = template.find("\n", end)
            line_end = len(template) if newline == -1 else newline
            if not template[line_start:start].strip() and not template[end:line_end].strip():
                standalone = True
                start, end = line_start, (len(template) if newline == -1 else newline + 1)
        current = stack[-1].current if stack else root
        if start > pos:
            current.append(template[pos:start])
        pos = end
        if kind == "var":
            current.append(_Var(match.group("var")))
        elif kind == "cond":
            stack.append(_Frame(match.group("cond"), _line_of(template, match.start()), standalone, []))
        elif kind == "els":
            if not stack or stack[-1].otherwise is not None:
                raise ValueError(f"stray {{{{else}}}} at line {_line_of(template, match.start())}")
            stack[-1].otherwise = []
        else:
            if not stack:
                raise ValueError(f"stray {{{{/if}}}} at line {_line_of(template, match.start())}")
            frame = stack.pop()
            node = _If(frame.path, tuple(frame.then), tuple(frame.otherwise or ()), frame.standalone and standalone)
            (stack[-1].current if stack else root).append(node)
    if stack:
        frame = stack[-1]
        raise ValueError(f"unclosed {{{{#if {frame.path}}}}} opened at line {frame.line}")
    if pos < len(template):
        root.append(template[pos:])
    return tuple(root)


_MISSING: Any = object()


def _resolve(path: str, scope: Mapping[str, Any], missing: Any = None) -> Any:
    value: Any = scope
    for part in path.split("."):
        if isinstance(value, Mapping):
            value = value[part] if part in value else missing
        else:
            value = getattr(value, part, missing)
        if value is None or value is missing:
            return value
    return value


def _lookup(path: str, scope: Mapping[str, Any]) -> str:
    value = _resolve(path, scope)
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _emit(nodes: Iterable[_Node], scope: Mapping[str, Any], out: list[str | _Gap]) -> None:
    for node in nodes:
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, _Var):
            out.append(_lookup(node.path, scope))
        else:
            branch = node.then if _truthy(_resolve(node.path, scope)) else node.otherwise
            mark = len(out)
            _emit(branch, scope, out)
            if node.standalone and all(part is _GAP or part == "" for part in out[mark:]):
                del out[mark:]
                out.append(_GAP)


def _join(parts: list[str | _Gap]) -> str:
    """Concatenate rendered parts, dropping one blank line around each empty standalone block.

    A standalone block already consumed its own tag lines; when it rendered
    nothing and sat between two blank lines (or at the template edge), one of
    those blank lines goes too so the paragraph spacing stays single.
    """
    chunks: list[str] = []
    tail = ""
    pending = False
    for part in parts:
        if isinstance(part, _Gap):
            if not chunks or tail == "\n\n":
                pending = True
            continue
        if not part:
            continue
        if pending and part.startswith("\n"):
            part = part[1:]
        pending = False
        if part:
            chunks.append(part)
            tail = (tail + part)[-2:]
    if pending and chunks and tail == "\n\n":
        chunks[-1] = chunks[-1][:-1]
    return "".join(chunks)


def render(template: str, scope: Mapping[str, Any]) -> str:
    if "{{" not in template:
        return template
    out: list[str | _Gap] = []
    _emit(_parse(template), scope, out)
    return _join(out)


def extract_placeholders(template: str) -> set[str]:
    """Dotted paths a template references via `{{path}}` or `{{#if path}}`."""
    return {
        match.group("cond") or match.group("var")
        for match in _TAG.finditer(template)
        if match.group("cond") or match.group("var")
    }


# ---------------------------------------------------------------------------
# Layered loading
# ---------------------------------------------------------------------------


def _profile_dirs(profile: RepoProfile | None) -> tuple[Path, ...]:
    return profile.prompts_dirs if profile is not None else ()


def _mtime(path: Path) -> int | None:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None


def _existing(dirs: Iterable[Path], filename: str) -> tuple[tuple[Path, int], ...]:
    """`(path, mtime)` for every `<dir>/<filename>` that exists, in `dirs` order.

    The mtime keys the caches below so edited overrides are picked up without a
    restart.
    """
    found: list[tuple[Path, int]] = []
    for directory in dirs:
        path = directory / filename
        mtime = _mtime(path)
        if mtime is not None:
            found.append((path, mtime))
    return tuple(found)


@cache
def _bundled_text(name: str) -> str | None:
    resource = resources.files(_BUNDLED_PACKAGE).joinpath(name)
    return resource.read_text(encoding="utf-8") if resource.is_file() else None


def _bundled_names(suffix: str) -> list[str]:
    return sorted(entry.name for entry in resources.files(_BUNDLED_PACKAGE).iterdir() if entry.name.endswith(suffix))


@cache
def _compose(name: str, override: tuple[Path, int] | None, appends: tuple[tuple[Path, int], ...]) -> str:
    if override is not None:
        text = override[0].read_text(encoding="utf-8")
    else:
        bundled = _bundled_text(name)
        if bundled is None:
            raise FileNotFoundError(f"no bundled prompt template named {name!r}")
        text = bundled
    for path, _ in appends:
        text = f"{text.rstrip(chr(10))}\n\n{path.read_text(encoding='utf-8')}"
    return text


def _load(name: str, *, profile: RepoProfile | None = None) -> str:
    dirs = _profile_dirs(profile)
    if not dirs:
        return _compose(name, None, ())
    overrides = _existing(dirs, name)
    appends = _existing(reversed(dirs), f"{name[:-3]}.append.md") if name.endswith(".md") else ()
    return _compose(name, overrides[0] if overrides else None, appends)


def _parse_toml(source: str, text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{source}: invalid TOML: {exc}") from exc


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(value, Mapping) and isinstance(current, Mapping):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _merge_top_level(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    return {**base, **override}


_TOML_MERGERS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]] = {
    "todo_phases.toml": _merge_top_level,
}


@cache
def _merged_toml(name: str, layers: tuple[tuple[Path, int], ...]) -> Mapping[str, Any]:
    data = _parse_toml(name, _compose(name, None, ()))
    merge = _TOML_MERGERS.get(name, _deep_merge)
    for path, _ in layers:
        data = merge(data, _parse_toml(str(path), path.read_text(encoding="utf-8")))
    return data


def _load_toml(name: str, *, profile: RepoProfile | None = None) -> Mapping[str, Any]:
    """Bundled `<name>` overlaid by every `<dir>/<name>`, lowest -> highest precedence."""
    return _merged_toml(name, _existing(reversed(_profile_dirs(profile)), name))


def _fragment_files(profile: RepoProfile | None) -> Iterable[Path]:
    """Every `<dir>/fragments/*.md`, lowest -> highest precedence."""
    for directory in reversed(_profile_dirs(profile)):
        fragments_dir = directory / "fragments"
        if fragments_dir.is_dir():
            yield from sorted(path for path in fragments_dir.glob("*.md") if path.is_file())


def _load_fragments(profile: RepoProfile | None) -> dict[str, str]:
    """Raw `custom.<name>` fragments: standard names default to ""."""
    fragments = dict.fromkeys(STANDARD_FRAGMENTS, "")
    if profile is None:
        return fragments
    for path in _fragment_files(profile):
        fragments[path.stem] = path.read_text(encoding="utf-8")
    fragments.update(profile.prompt_fragments)
    return fragments


# ---------------------------------------------------------------------------
# Profile scope
# ---------------------------------------------------------------------------

_NEUTRAL_PROFILE = RepoProfile()

_FIX_GUIDANCE: dict[str, str] = {
    "repro": "<exact command or steps that reproduce the problem, and the observed failure>",
    "cause": "<root cause, citing the responsible code>",
    "fix": "<what changed and why it addresses the cause>",
    "verification": "<commands run and their results: the reproduction now passes and the checks are green>",
}
_FEATURE_GUIDANCE: dict[str, str] = {
    "motivation": "<the issue's ask and what users can do after this change that they could not before>",
    "design": "<approach and alternatives weighed, citing the touched code; decisions left to the maintainer>",
    "verification": "<commands run and their results: tests covering the new behavior pass and the checks are green>",
}


def _repo_default_branch(repo: Any) -> str:
    return str(getattr(repo, "default_branch", None) or "main")


def _ticks(items: Iterable[str]) -> str:
    return ", ".join(f"`{item}`" for item in items)


def _gate_command(gate: GateSpec) -> str:
    return f"`{' '.join(gate.command)}`"


def _gate_chain(gates: Iterable[GateSpec]) -> str:
    return " → ".join(
        f"`{gate.name}`: {_gate_command(gate)}" + (" (auto-amended into HEAD)" if gate.mutates else "")
        for gate in gates
    )


def _dimension_doc(key: str, dimension: CustomLabelDimension) -> str:
    rule = f"one label starting with `{dimension.prefix}`"
    if dimension.description.strip():
        return f"- `{key}`: {dimension.description.strip()} ({rule})"
    return f"- `{key}`: {rule}"


def _gates_scope(profile: RepoProfile) -> dict[str, Any]:
    push = _gate_chain(profile.gates_for_stage("push"))
    open_pr = _gate_chain(profile.gates_for_stage("open_pr"))
    retag = _gate_chain(profile.gates_for_stage("retag"))
    mutating = ", ".join(_gate_command(gate) for gate in profile.gates if gate.mutates)
    return {
        "push": push,
        "open_pr": open_pr,
        "retag": retag,
        "has_push": bool(push),
        "has_open_pr": bool(open_pr),
        "has_retag": bool(retag),
        "has_any": bool(profile.gates),
        "mutating_commands": mutating,
        "has_mutating": bool(mutating),
    }


def _triage_scope(profile: RepoProfile) -> dict[str, Any]:
    triage = profile.triage
    docs: list[str] = []
    if triage.priority_labels:
        required = (
            f"required for {_ticks(triage.priority_required_types)}" if triage.priority_required_types else "optional"
        )
        docs.append(f"- `priority`: exactly one of {_ticks(triage.priority_labels)} ({required})")
    if triage.area_labels:
        docs.append(f"- `area`: every matching label from {_ticks(triage.area_labels)} (zero or more)")
    if triage.platform_labels:
        docs.append(
            f"- `platform`: at most one of {_ticks(triage.platform_labels)}, only when the issue is platform-specific"
        )
    docs.extend(_dimension_doc(key, dim) for key, dim in triage.custom_dimensions.items())
    labels_doc = "\n".join(docs)
    return {
        "primary_types": _ticks(triage.primary_types),
        "auto_pr_types": _ticks(triage.auto_pr_types),
        "opens_pr": {primary: primary in triage.auto_pr_types for primary in (*triage.primary_types, *FEATURE_TYPES)},
        "feature_pr_types": _ticks(t for t in FEATURE_TYPES if t in triage.auto_pr_types),
        "discussion_types": _ticks(t for t in FEATURE_TYPES if t not in triage.auto_pr_types),
        "priority_required_types": _ticks(triage.priority_required_types),
        "priority_labels": _ticks(triage.priority_labels),
        "area_labels": _ticks(triage.area_labels),
        "platform_labels": _ticks(triage.platform_labels),
        "has_priority": bool(triage.priority_labels),
        "has_areas": bool(triage.area_labels),
        "has_platforms": bool(triage.platform_labels),
        "labels_doc": labels_doc,
        "has_labels_doc": bool(labels_doc),
    }


def _pr_review_scope(profile: RepoProfile) -> dict[str, Any]:
    review = profile.pr_review
    areas = profile.effective_pr_review_areas()
    docs: list[str] = []
    if review.rank_labels:
        docs.append(f"- `rank`: exactly one of {_ticks(review.rank_labels)}")
    if review.type_labels:
        docs.append(f"- `type`: exactly one of {_ticks(review.type_labels)}")
    if areas:
        docs.append(f"- `area`: every matching label from {_ticks(areas)} (zero or more)")
    docs.extend(_dimension_doc(key, dim) for key, dim in profile.effective_pr_review_custom_dimensions().items())
    docs.append("- `rationale`: one sentence justifying the classification")
    return {
        "rank_labels": _ticks(review.rank_labels),
        "type_labels": _ticks(review.type_labels),
        "area_labels": _ticks(areas),
        "has_ranks": bool(review.rank_labels),
        "has_types": bool(review.type_labels),
        "has_areas": bool(areas),
        "categories_doc": "\n".join(docs),
    }


def _pr_body_template(
    sections: Iterable[str], guidance: Mapping[str, str], *, closing_keyword: bool, issue_number: int | str | None
) -> str:
    blocks = [f"{heading}\n{guidance.get(heading.lstrip('#').strip().lower(), '<details>')}" for heading in sections]
    if closing_keyword:
        blocks.append(f"Fixes #{issue_number if issue_number is not None else '<N>'}")
    return "\n\n".join(blocks)


def _policy_scope(
    profile: RepoProfile | None,
    *,
    default_branch: str,
    issue_number: int | str | None,
) -> dict[str, Any]:
    profile = profile if profile is not None else _NEUTRAL_PROFILE
    template = profile.pr_template
    closing = template.require_closing_keyword
    feature = template.feature_sections or ()
    return {
        "default_branch": default_branch,
        "gates": _gates_scope(profile),
        "triage": _triage_scope(profile),
        "pr_review": _pr_review_scope(profile),
        "pr_template": {
            "required_sections": _ticks(template.required_sections),
            "has_required_sections": bool(template.required_sections),
            "has_feature_template": template.feature_sections is not None,
            "feature_sections": _ticks(feature),
            "require_closing_keyword": closing,
            "body_template": _pr_body_template(
                template.required_sections, _FIX_GUIDANCE, closing_keyword=closing, issue_number=issue_number
            ),
            "standalone_body_template": _pr_body_template(
                template.required_sections, _FIX_GUIDANCE, closing_keyword=False, issue_number=None
            ),
            "feature_body_template": _pr_body_template(
                feature, _FEATURE_GUIDANCE, closing_keyword=closing, issue_number=issue_number
            ),
        },
    }


def _render_fragments(raw: Mapping[str, str], scope: Mapping[str, Any]) -> dict[str, str]:
    return {name: render(text, scope).lstrip("\n").rstrip() for name, text in raw.items()}


def _profile_scope(
    profile: RepoProfile | None,
    *,
    default_branch: str = "main",
    issue_number: int | str | None = None,
) -> dict[str, Any]:
    """Repo policy exposed to every template: gates, label taxonomy, PR template, fragments."""
    scope = _policy_scope(profile, default_branch=default_branch, issue_number=issue_number)
    scope["custom"] = _render_fragments(_load_fragments(profile), scope)
    return scope


def _full_scope(
    template: str,
    scope: Mapping[str, Any],
    *,
    profile: RepoProfile | None,
    default_branch: str,
    issue_number: int | str | None,
) -> dict[str, Any]:
    full = {**_policy_scope(profile, default_branch=default_branch, issue_number=issue_number), **scope}
    # Fragments see the call scope too (e.g. `{{issue.number}}`); skip the
    # fragment directory scan for templates that never reference them.
    full["custom"] = _render_fragments(_load_fragments(profile), full) if "custom" in template else {}
    return full


def _render_with_profile(
    template: str,
    scope: Mapping[str, Any],
    *,
    profile: RepoProfile | None,
    default_branch: str = "main",
    issue_number: int | str | None = None,
) -> str:
    if "{{" not in template:
        return template
    return render(
        template,
        _full_scope(template, scope, profile=profile, default_branch=default_branch, issue_number=issue_number),
    )


def _prompt(
    name: str,
    scope: Mapping[str, Any],
    *,
    profile: RepoProfile | None,
    default_branch: str = "main",
    issue_number: int | str | None = None,
) -> str:
    return _render_with_profile(
        _load(name, profile=profile),
        scope,
        profile=profile,
        default_branch=default_branch,
        issue_number=issue_number,
    )


# ---------------------------------------------------------------------------
# TOML-backed data
# ---------------------------------------------------------------------------


def _require_mapping(value: Any, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{context} must be a table")
    return value


def _require_nonempty_str(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context} must be a non-empty string")
    return value


def seed_phases(task_kind: str, *, profile: RepoProfile | None = None) -> list[dict[str, Any]]:
    raw_phases = _load_toml("todo_phases.toml", profile=profile).get(task_kind, [])
    if not isinstance(raw_phases, list):
        raise ValueError(f"todo_phases.toml[{task_kind!r}] must be a list of phases")

    phases: list[dict[str, Any]] = []
    for phase_index, raw_phase in enumerate(raw_phases):
        phase = _require_mapping(raw_phase, f"todo_phases.toml[{task_kind!r}][{phase_index}]")
        name = _require_nonempty_str(
            phase.get("name"),
            f"todo_phases.toml[{task_kind!r}][{phase_index}].name",
        )
        raw_tasks = phase.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError(f"todo_phases.toml[{task_kind!r}][{phase_index}].tasks must be a non-empty list")
        tasks = [
            _require_nonempty_str(
                task,
                f"todo_phases.toml[{task_kind!r}][{phase_index}].tasks[{task_index}]",
            )
            for task_index, task in enumerate(raw_tasks)
        ]
        phases.append({"name": name, "tasks": tasks})
    return phases


def _host_tool_entry(tool_name: str, profile: RepoProfile | None) -> Mapping[str, Any]:
    return _require_mapping(
        _load_toml("host_tools.toml", profile=profile).get(tool_name),
        f"host_tools.toml[{tool_name!r}]",
    )


def _render_tool_text(raw: Any, context: str, *, profile: RepoProfile | None, default_branch: str) -> str:
    text = _require_nonempty_str(raw, context)
    try:
        rendered = _render_with_profile(text, {}, profile=profile, default_branch=default_branch).strip()
    except ValueError as exc:
        raise ValueError(f"{context}: {exc}") from exc
    if not rendered:
        raise ValueError(f"{context} renders to an empty string")
    return rendered


def host_tool_description(
    tool_name: str,
    *,
    profile: RepoProfile | None = None,
    default_branch: str = "main",
) -> str:
    return _render_tool_text(
        _host_tool_entry(tool_name, profile).get("description"),
        f"host_tools.toml[{tool_name!r}].description",
        profile=profile,
        default_branch=default_branch,
    )


def host_tool_parameter_description(
    tool_name: str,
    parameter_name: str,
    *,
    profile: RepoProfile | None = None,
    default_branch: str = "main",
) -> str:
    parameters = _require_mapping(
        _host_tool_entry(tool_name, profile).get("parameters"),
        f"host_tools.toml[{tool_name!r}].parameters",
    )
    return _render_tool_text(
        parameters.get(parameter_name),
        f"host_tools.toml[{tool_name!r}].parameters[{parameter_name!r}]",
        profile=profile,
        default_branch=default_branch,
    )


def classify_next_step(
    primary: str,
    *,
    profile: RepoProfile | None = None,
    default_branch: str = "main",
) -> str:
    steps = _require_mapping(
        _host_tool_entry("classify_issue", profile).get("next_steps"),
        "host_tools.toml['classify_issue'].next_steps",
    )
    return _render_tool_text(
        steps.get(primary),
        f"host_tools.toml['classify_issue'].next_steps[{primary!r}]",
        profile=profile,
        default_branch=default_branch,
    )


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def system_append(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    bot_login: str,
    profile: RepoProfile | None = None,
) -> str:
    return _prompt(
        "system_append.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "bot_login": bot_login,
            # Runs on a contributor's checkout have other tools for reading files.
            "pr_checkout": is_pr_head_branch(workspace.branch),
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def system_append_pr_review(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    bot_login: str,
    profile: RepoProfile | None = None,
) -> str:
    return _prompt(
        "system_append_pr_review.md",
        {"repo": repo, "issue": issue, "workspace": workspace, "bot_login": bot_login},
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def system_append_release(
    *,
    repo: RepoInfo,
    release: ReleaseTaskContext,
    workspace: Workspace,
    release_commit_prefix: str,
    profile: RepoProfile | None = None,
) -> str:
    """Render the invariant release-repair instructions for every round."""
    return _prompt(
        "system_append_release.md",
        {
            "repo": repo,
            "release": release,
            "workspace": workspace,
            "release_commit_prefix": release_commit_prefix,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def kickoff_release(
    *,
    repo: RepoInfo,
    release: ReleaseTaskContext,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Render the first failed-CI round for a release."""
    return _prompt(
        "kickoff_release.md",
        {"repo": repo, "release": release, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def followup_release(
    *,
    repo: RepoInfo,
    release: ReleaseTaskContext,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Render a later or crash-resumed failed-CI release round."""
    return _prompt(
        "followup_release.md",
        {"repo": repo, "release": release, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def _render_candidates(candidates: list[IssueIndexEntry] | None) -> str:
    """Render `issue_index.duplicate_candidates` output as a markdown list for the kickoff."""
    if candidates is None:
        return "(local issue index not built yet; rely on `gh_search_issues`)"
    if not candidates:
        return "(no similar issues or PRs in the local index)"
    return "\n".join(
        f"- #{c.number} ({'PR' if c.is_pull_request else 'issue'}, {entry_state(c)}) {c.title}" for c in candidates
    )


def kickoff(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    candidates: list[IssueIndexEntry] | None,
    repo_notes: str = "",
    profile: RepoProfile | None = None,
) -> str:
    """First-triage prompt; `candidates` are the local index's closest text matches to `issue`."""
    return _prompt(
        "kickoff_issue.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "candidates": _render_candidates(candidates),
            "repo_notes": repo_notes,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def kickoff_pr_review(
    *,
    repo: RepoInfo,
    pr: PullRequestInfo,
    workspace: Workspace,
    repo_notes: str = "",
    profile: RepoProfile | None = None,
) -> str:
    return _prompt(
        "kickoff_pr_review.md",
        {"repo": repo, "pr": pr, "workspace": workspace, "repo_notes": repo_notes},
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def system_append_retro(
    *,
    repo: RepoInfo,
    profile: RepoProfile | None = None,
) -> str:
    """System prompt for Stage-2 post-merge regression blame retro synthesis."""
    return _prompt(
        "system_append_retro.md",
        {"repo": repo},
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def kickoff_retro(
    *,
    repo: RepoInfo,
    dossier: str,
    profile: RepoProfile | None = None,
) -> str:
    """Kickoff prompt carrying a Stage-1 regression blame dossier."""
    return _prompt(
        "kickoff_retro.md",
        {"repo": repo, "dossier": dossier},
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def resume_triage(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Resume prompt for a `triage_issue` task whose omp session already exists."""
    return _prompt(
        "resume_triage.md",
        {"repo": repo, "issue": issue, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def resume_moved(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Prompt that continues a light run's session in a regular slot."""
    return _prompt(
        "resume_moved.md",
        {"repo": repo, "issue": issue, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def completion_reminder(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Reminder injected when a triage turn ends before a terminal tool fired."""
    return _prompt(
        "completion_reminder.md",
        {"repo": repo, "issue": issue, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def review_completion_reminder(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    profile: RepoProfile | None = None,
) -> str:
    """Reminder injected when a PR review turn ends before submission."""
    return _prompt(
        "review_completion_reminder.md",
        {"repo": repo, "issue": issue, "workspace": workspace},
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def dirty_state_reminder(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    dirty: DirtyState,
    profile: RepoProfile | None = None,
) -> str:
    """Reminder injected when the worktree has uncommitted or unpushed work.

    Fired by `worker._drive_turn` after the model emits a terminal turn but
    leaves changes behind that the bot would otherwise discard. The summary
    embedded in the template comes from `git_ops.inspect_dirty_state` so the
    agent sees the exact paths / commits it forgot about.
    """
    return _prompt(
        "dirty_state_reminder.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "dirty": {
                "uncommitted": dirty.uncommitted,
                "unpushed": dirty.unpushed,
                "summary": dirty.summary,
            },
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def _render_thread(messages: tuple, standings: Mapping[str, str] = MappingProxyType({})) -> str:
    """Render a `tuple[ThreadMessage, ...]` as a markdown block for prompt embed.

    Duck-typed: any object with `.kind / .author / .body / .created_at` and
    optional `.path / .line / .state` works. Kept here (not in worker.py) so
    persona owns the prompt-shape.

    `standings` labels lowercase logins with whose word they carry.
    """
    if not messages:
        return "(no prior conversation)"
    parts: list[str] = []
    for m in messages:
        kind = getattr(m, "kind", "comment")
        author = getattr(m, "author", "") or "unknown"
        if standing := standings.get(author.lower()):
            author += f" ({standing})"
        body = getattr(m, "body", "") or ""
        ts = getattr(m, "created_at", "") or ""
        if kind in ("issue_body", "pr_body"):
            header = f"### @{author} — {'PR body' if kind == 'pr_body' else 'issue body'}"
        elif kind == "review_comment":
            path = getattr(m, "path", None)
            line = getattr(m, "line", None)
            anchor = f"`{path}`" + (f":L{line}" if isinstance(line, int) else "")
            header = f"### @{author} — review comment on {anchor}"
        elif kind == "review":
            state = getattr(m, "state", None) or "COMMENTED"
            header = f"### @{author} — review ({state})"
        else:
            header = f"### @{author} — comment"
        if ts:
            header += f" *({ts})*"
        parts.append(header)
        parts.append("")
        parts.append(body.rstrip())
        parts.append("")
    return "\n".join(parts).rstrip()


def kickoff_directive(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    directive: Any,
    profile: RepoProfile | None = None,
) -> str:
    """Kickoff for an untriaged issue that arrived via a maintainer mention.

    `directive` is duck-typed to anything with `body`, `author`, and `thread`
    attributes (see `worker.DirectiveInfo`). Imported lazily to avoid a
    persona → worker circular dependency.
    """
    return _prompt(
        "kickoff_directive.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "directive": {"body": directive.body, "author": directive.author},
            "thread": _render_thread(getattr(directive, "thread", ()) or ()),
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def _inbound_scope(issue: IssueInfo, pr_number: int | None) -> dict[str, Any]:
    """Describe the thread the inbound webhook arrived on.

    For PR conversations and review comments `pr_number` is the PR; for
    regular issue comments it's None and we fall back to the issue. The
    `kind` field lets prompts say "PR" or "issue" without branching in the
    template.
    """
    if pr_number is not None:
        return {"kind": "PR", "number": pr_number}
    return {"kind": "issue", "number": issue.number}


def _origin_scope(issue: IssueInfo) -> dict[str, Any]:
    if issue.is_pull_request:
        return {"description": "originating issue unknown; handling this PR directly"}
    return {"description": f"originating issue #{issue.number}"}


def followup_comment(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    comment: CommentInfo,
    workspace: Workspace,
    pr_status: str,
    pr_number: int | None = None,
    thread: tuple = (),
    speaker: Speaker = Speaker(),
    maintainers: frozenset[str] = frozenset(),
    profile: RepoProfile | None = None,
) -> str:
    standings = {issue.author.lower(): Speaker("author").standing}
    standings |= dict.fromkeys(maintainers, Speaker("maintainer").standing)
    return _prompt(
        "followup_comment.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "comment": comment,
            "speaker": speaker,
            "thread": _render_thread(thread, standings),
            "state": {"pr_status": pr_status},
            "inbound": _inbound_scope(issue, pr_number),
            "origin": _origin_scope(issue),
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def directive(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    comment: CommentInfo,
    workspace: Workspace,
    directive: Any,
    pr_status: str,
    pr_number: int | None = None,
    profile: RepoProfile | None = None,
) -> str:
    """Follow-up flavor for a comment that is a maintainer directive."""
    return _prompt(
        "directive.md",
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "comment": comment,
            "directive": {"body": directive.body, "author": directive.author},
            "thread": _render_thread(getattr(directive, "thread", ()) or ()),
            "state": {"pr_status": pr_status},
            "inbound": _inbound_scope(issue, pr_number),
            "origin": _origin_scope(issue),
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
        issue_number=issue.number,
    )


def followup_review(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    pr_number: int,
    comment_author: str,
    comment_body: str,
    comment_path: str,
    comment_line_range: str,
    speaker: Speaker = Speaker(),
    profile: RepoProfile | None = None,
) -> str:
    return _prompt(
        "followup_review.md",
        {
            "repo": repo,
            "workspace": workspace,
            "pr": {"number": pr_number},
            "comment": {
                "author": comment_author,
                "body": comment_body,
                "path": comment_path,
                "line_range": comment_line_range,
            },
            "speaker": speaker,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def system_append_intake(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    bot_login: str,
    profile: RepoProfile | None = None,
) -> str:
    """System prompt for autonomous crash and performance diagnostic fix tasks."""
    return _prompt(
        "system_append_intake.md",
        {
            "repo": repo,
            "workspace": workspace,
            "bot_login": bot_login,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def kickoff_crash(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    diagnostic: Mapping[str, Any],
    repo_notes: str = "",
    profile: RepoProfile | None = None,
) -> str:
    """Initial prompt for a crash diagnostic fix task."""
    return _prompt(
        "kickoff_crash.md",
        {
            "repo": repo,
            "workspace": workspace,
            "diagnostic": diagnostic,
            "repo_notes": repo_notes,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def kickoff_performance(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    diagnostic: Mapping[str, Any],
    repo_notes: str = "",
    profile: RepoProfile | None = None,
) -> str:
    """Initial prompt for a performance profile optimization task."""
    return _prompt(
        "kickoff_performance.md",
        {
            "repo": repo,
            "workspace": workspace,
            "diagnostic": diagnostic,
            "repo_notes": repo_notes,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def kickoff_digest(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    diagnostic: Mapping[str, Any],
    repo_notes: str = "",
    profile: RepoProfile | None = None,
) -> str:
    """Initial prompt for a pushed profile digest (`push_intake.digest_prompt_fields`)."""
    return _prompt(
        "kickoff_digest.md",
        {
            "repo": repo,
            "workspace": workspace,
            "diagnostic": diagnostic,
            "repo_notes": repo_notes,
        },
        profile=profile,
        default_branch=_repo_default_branch(repo),
    )


def unable_to_reproduce_comment(*, diagnosis: str, info_needed: str, profile: RepoProfile | None = None) -> str:
    return _prompt(
        "unable_to_reproduce_comment.md",
        {"diagnosis": diagnosis, "info_needed": info_needed},
        profile=profile,
    )


def duplicate_close_comment(*, header: str, body: str, profile: RepoProfile | None = None) -> str:
    """Comment `gh_close_duplicate` posts: `header` (`Duplicate of #N` / `Fixed in <sha>`) leads so GitHub links it."""
    return _render_with_profile(
        _load("duplicate_close_comment.md", profile=profile).rstrip(),
        {"header": header, "body": body},
        profile=profile,
    )


def finalized_issue_comment(*, profile: RepoProfile | None = None) -> str:
    return _prompt("finalized_issue_comment.md", {}, profile=profile).strip()


def finalized_pr_comment(*, profile: RepoProfile | None = None) -> str:
    return _prompt("finalized_pr_comment.md", {}, profile=profile).strip()


def bare_mention_reply(*, profile: RepoProfile | None = None) -> str:
    """Reply to a mention with no instruction; the wording is the same for every profile."""
    return "What would you like me to do?"


def question_autoclose_suffix(hours: float, *, profile: RepoProfile | None = None) -> str:
    """Render the 👎-to-keep-open suffix appended to the bot's question answers.

    `hours` is rendered without trailing zeros for whole values (e.g. `4`
    rather than `4.0`); fractional windows render with one decimal.
    """
    if float(hours).is_integer():
        rendered = str(int(hours))
    else:
        rendered = f"{hours:g}"
    return _render_with_profile(
        _load("question_autoclose_suffix.md", profile=profile).rstrip(),
        {"hours": rendered},
        profile=profile,
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_SAMPLE_ISSUE_NUMBER = 1


def _sample_scope(default_branch: str) -> dict[str, Any]:
    """Union of every call scope the bundled prompts render with, filled with dummy values."""
    from robomp.worker import ReleaseTaskContext

    root = Path("/nonexistent/robomp-validate")
    return {
        "repo": RepoInfo(
            full_name="octo/sample",
            default_branch=default_branch,
            clone_url="https://example.invalid/octo/sample.git",
            private=False,
        ),
        "issue": IssueInfo(
            repo="octo/sample",
            number=_SAMPLE_ISSUE_NUMBER,
            title="Sample issue",
            body="Sample body",
            state="open",
            author="reporter",
            labels=("bug",),
            is_pull_request=False,
        ),
        "workspace": Workspace(
            root=root,
            repo_dir=root / "repo",
            session_dir=root / "session",
            context_dir=root / "context",
            artifacts_dir=root / "artifacts",
            branch="farm/1/sample",
            repo_full_name="octo/sample",
            issue_number=_SAMPLE_ISSUE_NUMBER,
        ),
        "pr": PullRequestInfo(
            repo="octo/sample",
            number=2,
            html_url="https://example.invalid/octo/sample/pull/2",
            head_ref="feature",
            base_ref=default_branch,
            state="open",
            author="contributor",
            head_repo="contributor/sample",
            title="Sample PR",
            body="Sample PR body",
            head_sha="0" * 40,
        ),
        "release": ReleaseTaskContext(
            tag="v1.0.0",
            version="1.0.0",
            round=1,
            max_rounds=5,
            head_sha="0" * 40,
            default_branch=default_branch,
            failures_text="## CI (failure)",
            run_urls=("https://example.invalid/runs/1",),
        ),
        "release_commit_prefix": "chore: release ",
        "bot_login": "sample-bot",
        "candidates": "(no similar issues or PRs in the local index)",
        "repo_notes": "- **[Note #1 · invariant] Sample invariant** (`src/sample.py`)\n  Rule: keep sample invariant.",
        "dossier": "# Fix commit `000000000000` on `octo/sample`",
        "comment": {
            "id": 1,
            "author": "maintainer",
            "body": "Sample comment",
            "created_at": "2026-01-01T00:00:00Z",
            "path": "src/sample.py",
            "line_range": "L1-L2",
        },
        "directive": {"body": "Sample directive", "author": "maintainer"},
        "speaker": Speaker("author", request=3, cap=3),
        "thread": "(no prior conversation)",
        "state": {"pr_status": "no PR yet"},
        "inbound": {"kind": "issue", "number": _SAMPLE_ISSUE_NUMBER},
        "origin": {"description": f"originating issue #{_SAMPLE_ISSUE_NUMBER}"},
        "dirty": {"uncommitted": 1, "unpushed": 0, "summary": "1 uncommitted change"},
        "diagnosis": "Sample diagnosis",
        "info_needed": "Sample info",
        "header": "Duplicate of #1",
        "body": "Sample body",
        "pr_checkout": False,
        "hours": "4",
        "diagnostic": {
            "target": "linux-x86_64",
            "version": "1.0.0",
            "commit": "0" * 40,
            "process": "app",
            "thread": "main",
            "location": "src/main.rs:10:5",
            "system": "- `os`: linux",
            "message": "index out of bounds",
            "backtrace": "#00 app::main (src/main.rs:10:5)",
            "log_path": str(root / "context" / "diagnostic_log.txt"),
            "trace_ms": "15000",
            "profile_summary": "- Events: 10",
            "trace_path": str(root / "context" / "profile_trace.json"),
            "summary_path": str(root / "context" / "profile_summary.md"),
            "app": "app",
            "period": "2026-01-01 00:00 to 2026-01-02 00:00 UTC",
            "report": "| Function | Self |",
            "report_path": str(root / "context" / "profile_digest.md"),
            "earlier": "- Not changed (not_actionable): app::idle only waits",
        },
    }


def _check_template(
    context: str,
    template: str,
    scope: Mapping[str, Any],
    *,
    profile: RepoProfile,
    default_branch: str,
) -> list[str]:
    """Render `template` against `scope` + profile policy; report syntax errors and unknown placeholders."""
    try:
        full = _full_scope(
            template, scope, profile=profile, default_branch=default_branch, issue_number=_SAMPLE_ISSUE_NUMBER
        )
        render(template, full)
    except ValueError as exc:
        return [f"{context}: {exc}"]
    return [
        f"{context}: unknown placeholder {{{{{path}}}}}"
        for path in sorted(extract_placeholders(template))
        if path.split(".", 1)[0] != "custom" and _resolve(path, full, _MISSING) is _MISSING
    ]


def _validate_host_tools(profile: RepoProfile, default_branch: str) -> list[str]:
    try:
        tools = _load_toml("host_tools.toml", profile=profile)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return [f"host_tools.toml: {exc}"]
    errors: list[str] = []
    texts: list[tuple[str, Any]] = []
    for tool_name, entry in tools.items():
        context = f"host_tools.toml[{tool_name!r}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{context} must be a table")
            continue
        texts.append((f"{context}.description", entry.get("description")))
        for table in ("parameters", "next_steps"):
            values = entry.get(table)
            if values is None:
                continue
            if not isinstance(values, Mapping):
                errors.append(f"{context}.{table} must be a table")
                continue
            texts.extend((f"{context}.{table}[{key!r}]", value) for key, value in values.items())
    for context, raw in texts:
        try:
            _render_tool_text(raw, context, profile=profile, default_branch=default_branch)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        errors.extend(_check_template(context, raw, {}, profile=profile, default_branch=default_branch))
    classify_issue = tools.get("classify_issue")
    next_steps = classify_issue.get("next_steps") if isinstance(classify_issue, Mapping) else None
    for primary in profile.triage.primary_types:
        if not isinstance(next_steps, Mapping) or primary not in next_steps:
            errors.append(
                f"host_tools.toml['classify_issue'].next_steps has no entry for triage primary type {primary!r}"
            )
    return errors


def _validate_todo_phases(profile: RepoProfile) -> list[str]:
    try:
        kinds = _load_toml("todo_phases.toml", profile=profile)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return [f"todo_phases.toml: {exc}"]
    errors: list[str] = []
    for kind in kinds:
        try:
            seed_phases(kind, profile=profile)
        except ValueError as exc:
            errors.append(str(exc))
    return errors


def _validate_fragments(profile: RepoProfile, scope: Mapping[str, Any], default_branch: str) -> list[str]:
    errors: list[str] = []
    for path in _fragment_files(profile):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        errors.extend(_check_template(str(path), text, scope, profile=profile, default_branch=default_branch))
    for name, text in profile.prompt_fragments.items():
        errors.extend(
            _check_template(f"prompt fragment {name!r}", text, scope, profile=profile, default_branch=default_branch)
        )
    return errors


def validate_prompts(profile: RepoProfile, *, default_branch: str = "main") -> list[str]:
    """Load and render every prompt, data file, and fragment for `profile`.

    Returns human-readable error messages; an empty list means the profile's
    prompt layering is usable.
    """
    scope = _sample_scope(default_branch)
    errors: list[str] = []
    for name in _bundled_names(".md"):
        try:
            template = _load(name, profile=profile)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
            continue
        errors.extend(_check_template(name, template, scope, profile=profile, default_branch=default_branch))
    errors.extend(_validate_todo_phases(profile))
    errors.extend(_validate_host_tools(profile, default_branch))
    errors.extend(_validate_fragments(profile, scope, default_branch))
    return errors


__all__ = [
    "STANDARD_FRAGMENTS",
    "bare_mention_reply",
    "classify_next_step",
    "completion_reminder",
    "directive",
    "dirty_state_reminder",
    "duplicate_close_comment",
    "extract_placeholders",
    "finalized_issue_comment",
    "finalized_pr_comment",
    "followup_comment",
    "followup_release",
    "followup_review",
    "host_tool_description",
    "host_tool_parameter_description",
    "kickoff",
    "kickoff_crash",
    "kickoff_digest",
    "kickoff_directive",
    "kickoff_performance",
    "kickoff_pr_review",
    "kickoff_release",
    "kickoff_retro",
    "question_autoclose_suffix",
    "render",
    "resume_moved",
    "resume_triage",
    "review_completion_reminder",
    "seed_phases",
    "system_append",
    "system_append_pr_review",
    "system_append_release",
    "system_append_retro",
    "system_append_intake",
    "unable_to_reproduce_comment",
    "validate_prompts",
]
