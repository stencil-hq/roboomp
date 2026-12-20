from __future__ import annotations

import json
from typing import Literal

import pytest
from click.testing import CliRunner

from robomp import cli
from robomp.github_client import RepoLabelInfo
from robomp.labels_sync import collect_profile_labels, sync_repo_labels
from robomp.repo_config import CustomLabelDimension, PrReviewConfig, RepoProfile, TriageConfig


class _StubGitHub:
    def __init__(self, existing: list[RepoLabelInfo] | None = None) -> None:
        self.existing = existing or []
        self.list_calls: list[str] = []
        self.ensure_calls: list[tuple[str, str, str, str]] = []

    async def list_repo_labels(self, repo: str) -> list[RepoLabelInfo]:
        self.list_calls.append(repo)
        return list(self.existing)

    async def ensure_repo_label(
        self, repo: str, *, name: str, color: str, description: str = ""
    ) -> Literal["created", "updated", "unchanged"]:
        self.ensure_calls.append((repo, name, color, description))
        current = next((label for label in self.existing if label.name.lower() == name.lower()), None)
        if current is None:
            return "created"
        return "unchanged" if (current.color, current.description) == (color, description) else "updated"


def test_default_profile_labels_are_deduplicated() -> None:
    specs = collect_profile_labels(RepoProfile())
    names = [spec.name for spec in specs]
    assert len({name.casefold() for name in names}) == len(names)
    assert names[0] == "bug"
    # `duplicate` is both a primary type and `duplicate_label`; `triaged` is used by triage and PR review.
    assert names.count("duplicate") == 1
    assert names.count("triaged") == 1
    colors = {spec.name: spec.color for spec in specs}
    assert [colors[f"prio:p{i}"] for i in range(4)] == ["b60205", "d93f0b", "fbca04", "1d76db"]
    assert [colors[f"review:p{i}"] for i in range(4)] == ["b60205", "d93f0b", "fbca04", "1d76db"]
    assert colors["bug"] != colors["enhancement"]
    assert {"needs-info", "feat", "fix"} <= set(names)


def test_custom_taxonomy_labels() -> None:
    profile = RepoProfile(
        triage=TriageConfig(
            primary_types=("Bug", "rfc"),
            priority_labels=("sev:1", "sev:2", "sev:3", "sev:4", "sev:5"),
            area_labels=("area:cli",),
            platform_labels=("os:linux",),
            custom_dimensions={
                "scope": CustomLabelDimension(prefix="scope:", parent_label="scoped", description="Has a scope"),
                "team": CustomLabelDimension(prefix="team:"),
            },
            triaged_label=None,
            needs_info_label="Needs-Info",
            duplicate_label=None,
        ),
        pr_review=PrReviewConfig(rank_labels=(), type_labels=("fix",), area_labels=("AREA:CLI", "area:web")),
    )
    specs = collect_profile_labels(profile)
    by_name = {spec.name: spec for spec in specs}
    assert [spec.name for spec in specs] == [
        "Bug",
        "rfc",
        "sev:1",
        "sev:2",
        "sev:3",
        "sev:4",
        "sev:5",
        "area:cli",
        "os:linux",
        "scoped",
        "Needs-Info",
        "fix",
        "area:web",
        "triaged",
    ]
    assert by_name["Bug"].color == "d73a4a"
    assert by_name["sev:5"].color == by_name["sev:4"].color == "1d76db"
    assert by_name["scoped"].description == "Has a scope"
    # Custom names get a stable color.
    assert collect_profile_labels(profile)[1].color == by_name["rfc"].color

    without_review = profile.model_copy(update={"pr_review": PrReviewConfig(enabled=False)})
    names = [spec.name for spec in collect_profile_labels(without_review)]
    assert "fix" not in names
    assert "area:web" not in names
    assert "triaged" not in names


async def test_sync_dry_run_reports_without_writing() -> None:
    profile = RepoProfile(
        triage=TriageConfig(primary_types=("bug", "enhancement", "question"), priority_labels=()),
        pr_review=PrReviewConfig(enabled=False),
    )
    github = _StubGitHub(
        [
            RepoLabelInfo(name="BUG", color="D73A4A", description="Something isn't working"),
            RepoLabelInfo(name="enhancement", color="ffffff", description="stale"),
        ]
    )
    rows = await sync_repo_labels(github, "octo/widget", profile, dry_run=True)
    actions = {row["name"]: row["action"] for row in rows}
    assert actions["bug"] == "unchanged"
    assert actions["enhancement"] == "would_update"
    assert actions["question"] == "would_create"
    assert actions["needs-info"] == "would_create"
    assert github.list_calls == ["octo/widget"]
    assert github.ensure_calls == []


async def test_sync_live_ensures_every_label() -> None:
    profile = RepoProfile(
        triage=TriageConfig(primary_types=("bug",), priority_labels=(), triaged_label=None, needs_info_label=None),
        pr_review=PrReviewConfig(enabled=False),
    )
    github = _StubGitHub([RepoLabelInfo(name="duplicate", color="000000", description="")])
    rows = await sync_repo_labels(github, "octo/widget", profile)
    assert rows == [
        {"name": "bug", "color": "d73a4a", "action": "created"},
        {"name": "duplicate", "color": "cfd3d7", "action": "updated"},
    ]
    assert [call[:3] for call in github.ensure_calls] == [
        ("octo/widget", "bug", "d73a4a"),
        ("octo/widget", "duplicate", "cfd3d7"),
    ]
    assert github.list_calls == []


def test_cli_labels_sync(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    github = _StubGitHub()
    monkeypatch.setattr(cli, "_build_github", lambda cfg: github)
    runner = CliRunner()

    dry = runner.invoke(cli.main, ["labels", "sync", "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    payload = json.loads(dry.stdout)
    assert payload["dry_run"] is True
    rows = payload["repos"]["octo/widget"]["labels"]
    assert rows and all(row["action"] == "would_create" for row in rows)
    assert github.ensure_calls == []

    live = runner.invoke(cli.main, ["labels", "sync", "Octo/Widget"])
    assert live.exit_code == 0, live.output
    assert live.stdout.startswith("octo/widget: created=")
    assert {call[0] for call in github.ensure_calls} == {"octo/widget"}
    assert len(github.ensure_calls) == len(rows)
