"""`robomp backlog`: queue open items that predate the webhook, routed like webhook deliveries."""

from __future__ import annotations

from dataclasses import dataclass, field

from robomp.backlog import sweep_backlog
from robomp.config import Settings
from robomp.db import Database, issue_key
from robomp.github_client import IssueIndexEntry, PullRequestInfo, RepoInfo

REPO = "octo/widget"


def _entry(number: int, *, pr: bool = False, labels: tuple[str, ...] = ()) -> IssueIndexEntry:
    return IssueIndexEntry(
        repo=REPO,
        number=number,
        is_pull_request=pr,
        title=f"item {number}",
        body="",
        state="open",
        state_reason="",
        merged_at="",
        author="alice",
        labels=labels,
        comments=0,
        created_at="",
        updated_at="",
        html_url="",
    )


@dataclass
class _FakeGitHub:
    entries: list[IssueIndexEntry]
    pr_authors: dict[int, str] = field(default_factory=dict)
    drafts: set[int] = field(default_factory=set)
    closed_prs: set[int] = field(default_factory=set)
    reactions: list[tuple[str, str, int, str]] = field(default_factory=list)
    pr_listings: int = 0

    async def list_issue_index_entries(
        self, repo: str, *, state: str = "all", since: str | None = None, page: int = 1, per_page: int = 100
    ) -> list[IssueIndexEntry]:
        assert state == "open"
        return self.entries[(page - 1) * per_page : page * per_page]

    async def get_repo(self, repo: str) -> RepoInfo:
        return RepoInfo(full_name=repo, default_branch="main", clone_url=f"https://x/{repo}.git", private=False)

    # No per-item getters on purpose: the sweep must not fetch issues or PRs one by one.
    async def list_open_pull_requests(self, repo: str) -> list[PullRequestInfo]:
        self.pr_listings += 1
        return [
            PullRequestInfo(
                repo=repo,
                number=e.number,
                html_url="",
                head_ref=f"topic-{e.number}",
                base_ref="main",
                state="open",
                author=self.pr_authors.get(e.number, "alice"),
                head_repo=repo,
                draft=e.number in self.drafts,
            )
            for e in self.entries
            if e.is_pull_request and e.number not in self.closed_prs
        ]

    async def add_reaction(self, repo: str, *, subject: str, subject_id: int, content: str) -> None:
        self.reactions.append((repo, subject, subject_id, content))


def _backlog(db: Database) -> _FakeGitHub:
    db.upsert_issue(key=issue_key(REPO, 3), repo=REPO, number=3, state="fixing")
    db.log_tool_call(issue_key=issue_key(REPO, 6), tool="submit_pr_review", args={})
    return _FakeGitHub(
        entries=[
            _entry(5, pr=True),
            _entry(1),
            _entry(2, labels=("Triaged",)),
            _entry(3),
            _entry(4, pr=True),
            _entry(6, pr=True),
            _entry(7, pr=True),
            _entry(8, pr=True),
        ],
        pr_authors={7: "dependabot[bot]"},
        drafts={4},
        closed_prs={8},
    )


async def test_sweep_queues_only_untouched_items_and_reacts_once(settings: Settings, db: Database) -> None:
    github = _backlog(db)

    items = await sweep_backlog(settings=settings, db=db, github=github, repo=REPO)

    assert [(i.number, i.queued, i.reason) for i in items] == [
        (1, True, "triage_issue"),
        (2, False, "already triaged"),
        (3, False, "already handled"),
        (4, False, "draft PR"),
        (5, True, "review_pr"),
        (6, False, "already reviewed"),
        (7, False, "bot-authored PR"),
        (8, False, "PR not open"),
    ]
    assert {db.get_event(f"backlog-octo__widget-{n}").state for n in (1, 5)} == {"queued"}
    assert github.reactions == [(REPO, "issue", 1, "eyes"), (REPO, "issue", 5, "eyes")]
    assert github.pr_listings == 1

    again = await sweep_backlog(settings=settings, db=db, github=github, repo=REPO)

    assert [(i.number, i.reason) for i in again if i.number in (1, 5)] == [(1, "already queued"), (5, "already queued")]
    assert len(github.reactions) == 2


async def test_dry_run_writes_nothing(settings: Settings, db: Database) -> None:
    github = _backlog(db)

    items = await sweep_backlog(settings=settings, db=db, github=github, repo=REPO, dry_run=True)

    assert [i.number for i in items if i.queued] == [1, 5]
    assert db.get_event("backlog-octo__widget-1") is None
    assert github.reactions == []
