"""`robomp labels sync`: create / recolor the labels a repo profile's taxonomy uses."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass

from robomp.github_backend import GitHubBackend
from robomp.repo_config import CustomLabelDimension, RepoProfile

# GitHub's stock colors / descriptions where a default label exists.
_PRIMARY_TYPES: dict[str, tuple[str, str]] = {
    "bug": ("d73a4a", "Something isn't working"),
    "enhancement": ("a2eeef", "New feature or request"),
    "question": ("d876e3", "Further information is requested"),
    "proposal": ("c5def5", "Design proposal open for discussion"),
    "documentation": ("0075ca", "Improvements or additions to documentation"),
    "wontfix": ("ffffff", "This will not be worked on"),
    "invalid": ("e4e669", "This doesn't seem right"),
    "duplicate": ("cfd3d7", "This issue or pull request already exists"),
}
# Most to least urgent: red -> orange -> yellow -> blue.
_PRIORITY_GRADIENT = ("b60205", "d93f0b", "fbca04", "1d76db")
# Deterministic fallback palette for custom names (muted, readable with dark or light text).
_FALLBACK_PALETTE = (
    "5319e7",
    "0e8a16",
    "006b75",
    "1d76db",
    "fbca04",
    "d93f0b",
    "b60205",
    "c2e0c6",
    "bfdadc",
    "f9d0c4",
    "d4c5f9",
    "fef2c0",
)
_AREA_COLOR = "bfd4f2"
_PLATFORM_COLOR = "d4c5f9"
_DIMENSION_COLOR = "fef2c0"
_TRIAGED_COLOR = "0e8a16"
_NEEDS_INFO_COLOR = "fbca04"


@dataclass(frozen=True, slots=True)
class LabelSpec:
    name: str
    color: str
    description: str


def _fallback_color(name: str) -> str:
    digest = hashlib.sha256(name.casefold().encode("utf-8")).digest()
    return _FALLBACK_PALETTE[digest[0] % len(_FALLBACK_PALETTE)]


def _ranked(labels: Iterable[str], kind: str) -> list[LabelSpec]:
    labels = tuple(labels)
    last = len(_PRIORITY_GRADIENT) - 1
    return [
        LabelSpec(
            label,
            _PRIORITY_GRADIENT[min(index, last)],
            f"{kind} {index} of {len(labels) - 1} (0 = most urgent)",
        )
        for index, label in enumerate(labels)
    ]


def _dimension_parents(dimensions: dict[str, CustomLabelDimension]) -> list[LabelSpec]:
    return [
        LabelSpec(dim.parent_label, _DIMENSION_COLOR, dim.description or f"{name} ({dim.prefix}*)")
        for name, dim in dimensions.items()
        if dim.parent_label is not None
    ]


def collect_profile_labels(profile: RepoProfile) -> list[LabelSpec]:
    """Every fixed label `profile`'s triage / PR-review taxonomy applies.

    Deduplicated case-insensitively; the first declaration wins. Prefix-only
    custom dimensions contribute only their `parent_label`.
    """
    triage = profile.triage
    candidates: list[LabelSpec] = [
        LabelSpec(name, *_PRIMARY_TYPES.get(name.casefold(), (_fallback_color(name), f"Issue type: {name}")))
        for name in triage.primary_types
    ]
    candidates.extend(_ranked(triage.priority_labels, "Priority"))
    candidates.extend(LabelSpec(name, _AREA_COLOR, f"Area: {name}") for name in triage.area_labels)
    candidates.extend(LabelSpec(name, _PLATFORM_COLOR, f"Platform: {name}") for name in triage.platform_labels)
    candidates.extend(_dimension_parents(triage.custom_dimensions))
    if triage.triaged_label is not None:
        candidates.append(LabelSpec(triage.triaged_label, _TRIAGED_COLOR, "Triaged by the bot"))
    if triage.needs_info_label is not None:
        candidates.append(
            LabelSpec(triage.needs_info_label, _NEEDS_INFO_COLOR, "Waiting for more information from the reporter")
        )
    if triage.duplicate_label is not None:
        candidates.append(LabelSpec(triage.duplicate_label, *_PRIMARY_TYPES["duplicate"]))

    review = profile.pr_review
    if review.enabled:
        candidates.extend(_ranked(review.rank_labels, "Review rank"))
        candidates.extend(LabelSpec(name, _fallback_color(name), f"PR type: {name}") for name in review.type_labels)
        candidates.extend(LabelSpec(name, _AREA_COLOR, f"Area: {name}") for name in profile.effective_pr_review_areas())
        if review.triaged_label is not None:
            candidates.append(LabelSpec(review.triaged_label, _TRIAGED_COLOR, "Triaged by the bot"))
        candidates.extend(_dimension_parents(profile.effective_pr_review_custom_dimensions()))

    unique: dict[str, LabelSpec] = {}
    for spec in candidates:
        unique.setdefault(spec.name.casefold(), spec)
    return list(unique.values())


async def sync_repo_labels(
    github: GitHubBackend, repo: str, profile: RepoProfile, *, dry_run: bool = False
) -> list[dict[str, str]]:
    """Create / update every `collect_profile_labels` label on `repo`.

    Returns one `{"name", "color", "action"}` row per label; `dry_run` reports
    `would_create` / `would_update` / `unchanged` without writing.
    """
    specs = collect_profile_labels(profile)
    rows: list[dict[str, str]] = []
    if dry_run:
        existing = {label.name.casefold(): label for label in await github.list_repo_labels(repo)}
        for spec in specs:
            current = existing.get(spec.name.casefold())
            if current is None:
                action = "would_create"
            elif current.color.lstrip("#").lower() != spec.color or current.description != spec.description:
                action = "would_update"
            else:
                action = "unchanged"
            rows.append({"name": spec.name, "color": spec.color, "action": action})
        return rows
    for spec in specs:
        action = await github.ensure_repo_label(repo, name=spec.name, color=spec.color, description=spec.description)
        rows.append({"name": spec.name, "color": spec.color, "action": action})
    return rows


__all__ = ["LabelSpec", "collect_profile_labels", "sync_repo_labels"]
