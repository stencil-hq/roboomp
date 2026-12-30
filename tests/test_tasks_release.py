"""`handle_release_ci`: what CI verdicts make of a release's state."""

from __future__ import annotations

import httpx
import pytest

from robomp import tasks
from robomp.config import Settings
from robomp.db import Database, ReleaseRow
from robomp.github_client import GitHubClient

_REPO = "octo/widget"
_TAG = "v17.2.8"
_SHA = "a" * 40
_FIX = "b" * 40


@pytest.fixture(autouse=True)
def _sentinel_on(settings: Settings) -> None:
    settings.release_sentinel_enabled = True


def _run(
    run_id: int = 1,
    conclusion: str | None = "success",
    *,
    sha: str = _SHA,
    name: str = "CI",
    attempt: int = 1,
) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "event": "push",
        "status": "in_progress" if conclusion is None else "completed",
        "conclusion": conclusion,
        "head_branch": "main",
        "head_sha": sha,
        "html_url": f"https://example/runs/{run_id}",
        "run_attempt": attempt,
        "created_at": "2026-01-01T00:00:00Z",
    }


class _Forge:
    """The tag, the workflow runs and the published release a forge would report."""

    def __init__(self, *runs: dict[str, object], tag: str = _TAG, tag_sha: str | None = _SHA) -> None:
        self.runs = list(runs)
        self.tag = tag
        self.tag_sha = tag_sha
        self.published = True

    def client(self) -> GitHubClient:
        return GitHubClient("token", transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/git/ref/tags/{self.tag}"):
            if self.tag_sha is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"type": "commit", "sha": self.tag_sha}})
        if path.endswith("/actions/runs"):
            sha = request.url.params["head_sha"]
            return httpx.Response(200, json={"workflow_runs": [run for run in self.runs if run["head_sha"] == sha]})
        if path.endswith(f"/releases/tags/{self.tag}"):
            return httpx.Response(200, json={"tag_name": self.tag, "draft": not self.published})
        raise AssertionError(f"unexpected GitHub request: {request.url}")


async def _deliver(
    settings: Settings, db: Database, forge: _Forge, run: dict[str, object], *, tag: str = _TAG
) -> ReleaseRow | None:
    """Handle the delivery of a finished run; returns the row of its release."""
    payload = {
        "action": "completed",
        "repository": {"full_name": _REPO, "default_branch": "main"},
        "workflow_run": run | {"head_commit": {"message": f"chore: bump version to {tag.removeprefix('v')}\n\nNotes"}},
    }
    await tasks.handle_release_ci(settings=settings, db=db, github=forge.client(), payload=payload)
    return next((row for row in db.list_releases() if row.tag == tag), None)


@pytest.mark.parametrize("tag_sha", [None, _FIX])
async def test_verdict_on_a_commit_without_the_tag_is_ignored(
    settings: Settings, db: Database, tag_sha: str | None
) -> None:
    run = _run(conclusion="failure")
    assert await _deliver(settings, db, _Forge(run, tag_sha=tag_sha), run) is None


async def test_an_event_queued_before_the_sentinel_was_switched_off_does_nothing(
    settings: Settings, db: Database
) -> None:
    settings.release_sentinel_enabled = False
    run = _run(conclusion="failure")
    assert await _deliver(settings, db, _Forge(run), run) is None


async def test_release_is_green_once_every_run_is_and_it_is_published(settings: Settings, db: Database) -> None:
    ci = _run(1)
    forge = _Forge(ci, _run(2, None, name="Nix"))
    row = await _deliver(settings, db, forge, ci)
    assert row is not None and (row.state, row.version, row.current_sha) == ("awaiting_ci", "17.2.8", _SHA)

    nix = _run(2, "cancelled", name="Nix")
    forge.runs = [ci, nix]
    row = await _deliver(settings, db, forge, nix)
    assert row is not None and (row.state, row.last_error) == ("green", None)


async def test_green_ci_without_a_published_release_is_a_failure(settings: Settings, db: Database) -> None:
    run = _run()
    forge = _Forge(run)
    forge.published = False
    row = await _deliver(settings, db, forge, run)
    assert row is not None
    assert (row.state, row.last_error) == ("failed", "CI green but GitHub Release missing/draft")


async def test_runs_that_were_only_cancelled_prove_nothing(settings: Settings, db: Database) -> None:
    run = _run(conclusion="cancelled")
    row = await _deliver(settings, db, _Forge(run), run)
    assert row is not None and row.state == "awaiting_ci"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure", "action_required"])
async def test_failing_run_fails_the_release_and_is_named(settings: Settings, db: Database, conclusion: str) -> None:
    # The forge's list still shows the run as it was before the delivery.
    forge = _Forge(_run(1), _run(2, None, name="Deploy"))
    row = await _deliver(settings, db, forge, _run(2, conclusion, name="Deploy"))
    assert row is not None
    assert (row.state, row.last_error) == ("failed", f"Deploy ended as {conclusion}: https://example/runs/2")


async def test_rerun_on_the_same_commit_updates_a_finished_release(settings: Settings, db: Database) -> None:
    red = _run(conclusion="failure")
    forge = _Forge(red)
    row = await _deliver(settings, db, forge, red)
    assert row is not None and row.state == "failed"

    rerun = _run(attempt=2)
    forge.runs = [rerun]
    row = await _deliver(settings, db, forge, rerun)
    assert row is not None and (row.state, row.last_error) == ("green", None)

    # The first attempt's delivery was delayed: the rerun has the last word.
    row = await _deliver(settings, db, forge, red)
    assert row is not None and row.state == "green"

    red_again = _run(conclusion="failure", attempt=3)
    forge.runs = [red_again]
    row = await _deliver(settings, db, forge, red_again)
    assert row is not None and row.state == "failed"


async def test_fix_on_a_moved_tag_updates_a_failed_release(settings: Settings, db: Database) -> None:
    red, fixed = _run(conclusion="failure"), _run(2, sha=_FIX)
    forge = _Forge(red, fixed)
    row = await _deliver(settings, db, forge, red)
    assert row is not None and row.state == "failed"

    forge.tag_sha = _FIX
    row = await _deliver(settings, db, forge, fixed)
    assert row is not None and (row.state, row.current_sha, row.last_error) == ("green", _FIX, None)

    # The old commit has no say any more.
    row = await _deliver(settings, db, forge, red)
    assert row is not None and (row.state, row.current_sha) == ("green", _FIX)


async def test_rerun_of_an_older_release_leaves_the_current_one_alone(settings: Settings, db: Database) -> None:
    old = _run(conclusion="failure")
    old_forge = _Forge(old)
    await _deliver(settings, db, old_forge, old)
    current = _run(2, conclusion="failure", sha=_FIX) | {"created_at": "2026-01-02T00:00:00Z"}
    await _deliver(settings, db, _Forge(current, tag="v17.2.9", tag_sha=_FIX), current, tag="v17.2.9")
    states = {row.tag: row.state for row in db.list_releases()}
    assert states == {_TAG: "superseded", "v17.2.9": "failed"}

    rerun = _run(attempt=2)
    old_forge.runs = [rerun]
    await _deliver(settings, db, old_forge, rerun)
    assert {row.tag: row.state for row in db.list_releases()} == states
