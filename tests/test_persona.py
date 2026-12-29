"""Coverage for the directive prompt assembly."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from robomp import persona
from robomp.github_client import IssueIndexEntry
from robomp.repo_config import (
    CustomLabelDimension,
    GateSpec,
    PrReviewConfig,
    PrTemplateConfig,
    RepoProfile,
    TriageConfig,
)
from robomp.worker import DirectiveInfo, ReleaseTaskContext, ThreadMessage


@dataclass(slots=True, frozen=True)
class _Repo:
    full_name: str = "octo/widget"
    default_branch: str = "main"
    clone_url: str = ""
    private: bool = False


@dataclass(slots=True, frozen=True)
class _Issue:
    repo: str = "octo/widget"
    number: int = 1080
    title: str = "broken thing"
    body: str = "the body text"
    state: str = "open"
    author: str = "alice"
    labels: tuple[str, ...] = ()
    is_pull_request: bool = False


@dataclass(slots=True, frozen=True)
class _Workspace:
    branch: str = "farm/abc/test"
    session_dir: str = "/tmp/session"
    context_dir: str = "/tmp/ctx"
    repo_dir: str = "/tmp/repo"


@dataclass(slots=True, frozen=True)
class _Pr:
    number: int = 99
    author: str = "alice"
    head_ref: str = "fix-crash"
    base_ref: str = "main"
    head_repo: str = "alice/widget"
    html_url: str = "https://github.com/octo/widget/pull/99"


@dataclass(slots=True, frozen=True)
class _Comment:
    id: int = 1
    author: str = "can1357"
    body: str = "@roboomp please fix"
    created_at: str = "2026-05-14T20:00:00Z"


def test_render_thread_empty_yields_placeholder() -> None:
    assert persona._render_thread(()).startswith("(no prior")


def test_render_thread_orders_kinds_with_appropriate_headers() -> None:
    thread = (
        ThreadMessage(kind="issue_body", author="alice", body="orig report", created_at=""),
        ThreadMessage(kind="comment", author="bob", body="me too", created_at="2026-05-01T10:00:00Z"),
        ThreadMessage(
            kind="review_comment",
            author="codex",
            body="leak here",
            created_at="2026-05-02T10:00:00Z",
            path="src/foo.py",
            line=42,
        ),
        ThreadMessage(
            kind="review",
            author="codex",
            body="two issues",
            created_at="2026-05-02T10:01:00Z",
            state="CHANGES_REQUESTED",
        ),
    )
    out = persona._render_thread(thread)
    # Issue body header (no timestamp).
    assert "### @alice — issue body" in out
    assert "orig report" in out
    # Comment header with timestamp.
    assert "### @bob — comment *(2026-05-01T10:00:00Z)*" in out
    assert "me too" in out
    # Review comment with file:line anchor.
    assert "### @codex — review comment on `src/foo.py`:L42" in out
    assert "leak here" in out
    # Review with state badge.
    assert "### @codex — review (CHANGES_REQUESTED)" in out
    assert "two issues" in out


def test_review_feedback_retains_all_findings_with_an_operator_prompt_override(tmp_path: Path) -> None:
    _write(tmp_path / "followup_review.md", "Review {{comment.body}} on {{default_branch}}.\n")
    _write(tmp_path / "followup_review.append.md", "Check the changed file.\n")
    profile = RepoProfile(prompts_dirs=(tmp_path,))
    huge_review = ThreadMessage(
        "review_comment", "reviewer", "new finding " + "x" * 50_000 + " final detail", "", "src/file.py", 41
    )
    feedback = (ThreadMessage("comment", "reviewer", "old finding", ""), huge_review)

    prompt = persona.followup_review(
        repo=_Repo(),
        workspace=_Workspace(),
        pr_number=99,
        comment_author="reviewer",
        comment_body="current finding",
        comment_path="src/sample.py",
        comment_line_range=":L7",
        coalesced_feedback=feedback,
        profile=profile,
    )

    assert prompt.startswith("Review current finding on main.")
    assert "Check the changed file." in prompt
    assert "new finding" in prompt and "`src/file.py`:L41" in prompt
    assert "old finding" in prompt and "final detail" in prompt


def test_long_thread_keeps_unresolved_review_with_recent_context() -> None:
    thread = (
        ThreadMessage("review", "reviewer", "Unresolved review " + "x" * 90_000, "", state="CHANGES_REQUESTED"),
        ThreadMessage("review", "someone", "Dismissed review " + "x" * 90_000, "", state="DISMISSED"),
        ThreadMessage("comment", "another", "Most recent follow-up", ""),
    )
    rendered = persona._render_thread(thread)
    assert len(rendered) <= 150_000
    assert "Unresolved review" in rendered
    assert "Most recent follow-up" in rendered
    assert "Dismissed review" not in rendered


def test_directive_prompt_embeds_thread_and_directive_body() -> None:
    thread = (
        ThreadMessage(kind="comment", author="alice", body="follow up please", created_at="2026-05-01T10:00:00Z"),
    )
    out = persona.directive(
        repo=_Repo(),
        issue=_Issue(),
        comment=_Comment(),
        workspace=_Workspace(),
        directive=DirectiveInfo(body="apply fix Y", author="can1357", thread=thread),
        pr_status="PR #1080 is open",
    )
    assert "octo/widget#1080" in out
    assert "@can1357" in out
    assert "apply fix Y" in out
    assert "follow up please" in out
    assert "PR #1080 is open" in out


def test_followup_comment_prompt_embeds_thread_context() -> None:
    thread = (
        ThreadMessage(kind="pr_body", author="roboomp", body="PR body", created_at=""),
        ThreadMessage(kind="comment", author="can1357", body="prior request", created_at="2026-05-01T10:00:00Z"),
    )
    out = persona.followup_comment(
        repo=_Repo(),
        issue=_Issue(),
        comment=_Comment(body="current request"),
        workspace=_Workspace(),
        pr_status="PR #1080 is open",
        pr_number=1080,
        thread=thread,
    )

    assert "Prior conversation" in out
    assert "PR body" in out
    assert "prior request" in out
    assert "current request" in out


def test_kickoff_directive_prompt_embeds_thread_and_classify_instruction() -> None:
    thread = (ThreadMessage(kind="issue_body", author="alice", body="failing on macos", created_at=""),)
    out = persona.kickoff_directive(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        directive=DirectiveInfo(body="reproduce + fix", author="can1357", thread=thread),
    )
    assert "octo/widget#1080" in out
    assert "failing on macos" in out
    assert "reproduce + fix" in out
    # The kickoff variant must still tell the agent to classify first.
    assert "Classify first" in out


def test_resume_triage_renders_branch_and_issue() -> None:
    out = persona.resume_triage(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
    )
    # Working branch surfaces literally so the agent sees what it's on.
    assert "farm/abc/test" in out
    # Issue identity surfaces with the title.
    assert "octo/widget#1080" in out
    assert "broken thing" in out
    # The prompt instructs the agent to reconcile drift via fetch_issue_thread.
    assert "fetch_issue_thread" in out


def test_kickoff_pr_review_formats_head_repo_and_origin_base() -> None:
    out = persona.kickoff_pr_review(
        repo=_Repo(),
        pr=_Pr(),
        workspace=_Workspace(),
    )
    assert "`fix-crash` from `alice/widget`" in out
    assert "git diff origin/main...HEAD" in out


def test_review_completion_reminder_mentions_submit_only() -> None:
    out = persona.review_completion_reminder(
        repo=_Repo(),
        issue=_Issue(number=99, title="Fix parser"),
        workspace=_Workspace(branch="review/pr-99"),
    )
    assert "submit_pr_review" in out
    assert "gh_open_pr" not in out


def test_completion_reminder_limits_mark_unable_to_reporter_details() -> None:
    out = persona.completion_reminder(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
    )
    assert "reporter-provided reproduction details" in out
    assert "maintainer input" not in out


def test_system_append_renders_configured_bot_login() -> None:
    out = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    # The hardcoded persona name MUST be replaced by the configured login so
    # the agent self-mentions the account that actually receives webhooks.
    assert "You are **@Svitter**" in out
    assert "**robomp**" not in out


def test_system_append_routes_push_refusal_to_maintainer_comment_only() -> None:
    out = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    assert "Unresolvable push refusal" in out
    assert "`gh_post_comment` maintainer" in out
    assert "or use `mark_unable_to_reproduce`" not in out


def test_system_append_pr_review_renders_configured_bot_login() -> None:
    out = persona.system_append_pr_review(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    assert "@Svitter" in out
    assert "**robomp**" not in out


def _release_context() -> ReleaseTaskContext:
    return ReleaseTaskContext(
        tag="v17.2.8",
        version="17.2.8",
        round=2,
        max_rounds=5,
        head_sha="a" * 40,
        default_branch="main",
        failures_text="## CI / check (failure)\n`bun check` failed",
        run_urls=("https://example.invalid/runs/10",),
    )


def test_release_prompts_preserve_retag_contract() -> None:
    release = _release_context()
    system = persona.system_append_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
        release_commit_prefix="chore: bump version to ",
    )
    kickoff = persona.kickoff_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
    )
    followup = persona.followup_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
    )

    assert "`chore: bump version to 17.2.8`" in system
    assert "NEVER bump versions or changelogs" in system
    assert "After `release_retag` succeeds, END YOUR TURN" in system
    assert "`bun check` failed" in kickoff
    assert "2/5" in kickoff
    assert "still failing" in followup
    assert "crash-resumed round" in followup


def test_release_todo_phases_end_in_retag() -> None:
    phases = persona.seed_phases("handle_release_ci")
    assert [phase["name"] for phase in phases] == ["Diagnose", "Fix", "Retag"]
    assert phases[-1]["tasks"][-1] == "Call release_retag and end the turn"


def test_kickoff_lists_duplicate_candidates_with_state() -> None:
    original = IssueIndexEntry(
        repo="octo/widget",
        number=10,
        is_pull_request=False,
        title="Ctrl+C kills subagents",
        body="",
        state="closed",
        state_reason="not_planned",
        merged_at="",
        author="bob",
        labels=(),
        comments=0,
        created_at="",
        updated_at="",
        html_url="",
    )
    out = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), candidates=[original])
    assert "- #10 (issue, closed (not_planned)) Ctrl+C kills subagents" in out
    # Unknown (index not built) must not read as "no duplicates exist".
    unknown = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), candidates=None)
    assert "gh_search_issues" in unknown.split("Closest matches", 1)[1].split("---", 1)[0]


# ---------------------------------------------------------------------------
# Template engine
# ---------------------------------------------------------------------------


def test_render_if_else_and_nested_blocks() -> None:
    template = "{{#if a}}A{{#if b}}+B{{else}}-B{{/if}}{{else}}no A{{/if}}"
    assert persona.render(template, {"a": True, "b": "yes"}) == "A+B"
    assert persona.render(template, {"a": True, "b": "  "}) == "A-B"
    assert persona.render(template, {"b": True}) == "no A"
    assert persona.render("{{#if x.y}}{{x.y}}{{/if}}", {"x": {"y": ("p", "q")}}) == "p, q"


def test_render_standalone_empty_block_leaves_no_extra_blank_lines() -> None:
    template = "intro\n\n{{#if a}}\nA para\n{{/if}}\n\n{{#if b}}\nB para\n{{/if}}\n\noutro\n"
    assert persona.render(template, {}) == "intro\n\noutro\n"
    assert persona.render(template, {"a": 1}) == "intro\n\nA para\n\noutro\n"
    assert persona.render("- one\n{{#if a}}\n- two\n{{else}}\n- other\n{{/if}}\n- three", {}) == (
        "- one\n- other\n- three"
    )


@pytest.mark.parametrize(
    "template",
    [
        "{{#if a}}never closed",
        "closed {{/if}} without opening",
        "stray {{else}}",
        "{{#if a}}x{{else}}y{{else}}z{{/if}}",
        "{{#if}}missing path{{/if}}",
        "{{#each items}}{{/each}}",
    ],
)
def test_render_rejects_malformed_blocks(template: str) -> None:
    with pytest.raises(ValueError):
        persona.render(template, {"a": True})


def test_extract_placeholders_includes_conditions() -> None:
    assert persona.extract_placeholders("{{#if gates.has_push}}{{gates.push}}{{else}}{{ repo.full_name }}{{/if}}") == {
        "gates.has_push",
        "gates.push",
        "repo.full_name",
    }


# ---------------------------------------------------------------------------
# Layered resolution
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _layer_dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo_dir, profile_dir, global_dir = (tmp_path / name for name in ("repo", "profile", "global"))
    for directory in (repo_dir, profile_dir, global_dir):
        directory.mkdir()
    return repo_dir, profile_dir, global_dir


def test_prompts_dirs_precedence_repo_over_profile_over_global_over_bundled(tmp_path: Path) -> None:
    repo_dir, profile_dir, global_dir = _layer_dirs(tmp_path)
    bundled = persona.finalized_issue_comment()
    dirs = (repo_dir, profile_dir, global_dir)
    assert persona.finalized_issue_comment(profile=RepoProfile(prompts_dirs=dirs)) == bundled

    _write(global_dir / "finalized_issue_comment.md", "global text\n")
    assert persona.finalized_issue_comment(profile=RepoProfile(prompts_dirs=dirs)) == "global text"
    _write(profile_dir / "finalized_issue_comment.md", "profile text\n")
    assert persona.finalized_issue_comment(profile=RepoProfile(prompts_dirs=dirs)) == "profile text"
    _write(repo_dir / "finalized_issue_comment.md", "repo text on {{default_branch}}\n")
    assert persona.finalized_issue_comment(profile=RepoProfile(prompts_dirs=dirs)) == "repo text on main"
    # Other templates keep resolving to the bundled copy.
    assert persona.finalized_pr_comment(profile=RepoProfile(prompts_dirs=dirs)) == persona.finalized_pr_comment()


def test_append_fragments_stack_lowest_to_highest_precedence(tmp_path: Path) -> None:
    repo_dir, _, global_dir = _layer_dirs(tmp_path)
    _write(global_dir / "finalized_issue_comment.append.md", "global extra\n")
    _write(repo_dir / "finalized_issue_comment.append.md", "repo extra for {{default_branch}}\n")
    out = persona.finalized_issue_comment(profile=RepoProfile(prompts_dirs=(repo_dir, global_dir)))
    assert out == f"{persona.finalized_issue_comment()}\n\nglobal extra\n\nrepo extra for main"


def test_fragments_load_from_dirs_and_inline_overrides_win(tmp_path: Path) -> None:
    repo_dir, _, global_dir = _layer_dirs(tmp_path)
    _write(global_dir / "fragments" / "triage_rules.md", "global rules\n")
    _write(global_dir / "fragments" / "merit_gate.md", "global merit on {{default_branch}}\n")
    _write(repo_dir / "fragments" / "triage_rules.md", "repo rules\n")
    profile = RepoProfile(
        prompts_dirs=(repo_dir, global_dir),
        prompt_fragments={"release_notes": "inline notes", "extra": "{{#if gates.has_any}}gated{{else}}ungated{{/if}}"},
    )
    custom = persona._profile_scope(profile, default_branch="trunk")["custom"]
    assert custom["triage_rules"] == "repo rules"
    assert custom["merit_gate"] == "global merit on trunk"
    assert custom["release_notes"] == "inline notes"
    assert custom["pr_review_rubric"] == ""
    assert custom["extra"] == "ungated"

    overridden = RepoProfile(prompts_dirs=(repo_dir, global_dir), prompt_fragments={"triage_rules": "inline rules"})
    assert persona._profile_scope(overridden)["custom"]["triage_rules"] == "inline rules"


def test_fragments_render_into_prompts_with_call_scope(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(
        repo_dir / "completion_reminder.md",
        "Reminder for #{{issue.number}}.\n\n{{#if custom.triage_rules}}\n{{custom.triage_rules}}\n{{/if}}\n\nEnd.\n",
    )
    with_rules = RepoProfile(prompts_dirs=(repo_dir,), prompt_fragments={"triage_rules": "Rule for #{{issue.number}}"})
    out = persona.completion_reminder(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), profile=with_rules)
    assert out == "Reminder for #1080.\n\nRule for #1080\n\nEnd.\n"
    without = persona.completion_reminder(
        repo=_Repo(), issue=_Issue(), workspace=_Workspace(), profile=RepoProfile(prompts_dirs=(repo_dir,))
    )
    assert without == "Reminder for #1080.\n\nEnd.\n"


def test_host_tools_toml_overlay_deep_merges_one_tool(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(repo_dir / "host_tools.toml", '[gh_open_pr]\ndescription = "Custom PR opener for {{default_branch}}."\n')
    profile = RepoProfile(prompts_dirs=(repo_dir,))
    assert persona.host_tool_description("gh_open_pr", profile=profile, default_branch="dev") == (
        "Custom PR opener for dev."
    )
    # Parameters of the overridden tool and every other tool stay bundled.
    bundled = persona._load_toml("host_tools.toml")
    merged = persona._load_toml("host_tools.toml", profile=profile)
    assert merged["gh_open_pr"]["parameters"] == bundled["gh_open_pr"]["parameters"]
    assert {name: entry for name, entry in merged.items() if name != "gh_open_pr"} == {
        name: entry for name, entry in bundled.items() if name != "gh_open_pr"
    }
    for tool_name in bundled:
        if tool_name != "gh_open_pr":
            assert persona.host_tool_description(tool_name, profile=profile) == persona.host_tool_description(tool_name)


def test_host_tools_toml_layers_merge_global_then_repo(tmp_path: Path) -> None:
    repo_dir, _, global_dir = _layer_dirs(tmp_path)
    _write(
        global_dir / "host_tools.toml",
        '[gh_open_pr]\ndescription = "global"\n[gh_open_pr.parameters]\nbase = "global base"\n',
    )
    _write(repo_dir / "host_tools.toml", '[gh_open_pr.parameters]\nbase = "repo base"\n')
    profile = RepoProfile(prompts_dirs=(repo_dir, global_dir))
    assert persona.host_tool_description("gh_open_pr", profile=profile) == "global"
    assert persona.host_tool_parameter_description("gh_open_pr", "base", profile=profile) == "repo base"
    assert persona.host_tool_parameter_description(
        "gh_open_pr", "body", profile=profile
    ) == persona.host_tool_parameter_description("gh_open_pr", "body")


def test_todo_phases_overlay_replaces_one_task_kind(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(repo_dir / "todo_phases.toml", '[[review_pr]]\nname = "Only"\ntasks = ["Do the one thing"]\n')
    profile = RepoProfile(prompts_dirs=(repo_dir,))
    assert persona.seed_phases("review_pr", profile=profile) == [{"name": "Only", "tasks": ["Do the one thing"]}]
    assert persona.seed_phases("triage_issue", profile=profile) == persona.seed_phases("triage_issue")
    assert persona.seed_phases("handle_release_ci", profile=profile) == persona.seed_phases("handle_release_ci")


# ---------------------------------------------------------------------------
# Profile scope
# ---------------------------------------------------------------------------


def _custom_profile(**overrides: object) -> RepoProfile:
    fields: dict[str, object] = {
        "gates": (
            GateSpec(name="fmt", command=("ruff", "format", "."), mutates=True),
            GateSpec(name="lint", command=("ruff", "check", "."), on=("push", "open_pr")),
            GateSpec(name="test", command=("pytest", "-q"), on=("open_pr",)),
        ),
        "triage": TriageConfig(
            primary_types=("bug", "question"),
            auto_pr_types=("bug",),
            priority_labels=("p1", "p2"),
            area_labels=("area:cli", "area:core"),
            custom_dimensions={
                "component": CustomLabelDimension(prefix="comp:", description="Affected component."),
            },
        ),
        "pr_review": PrReviewConfig(rank_labels=(), type_labels=("fix", "feat")),
        "pr_template": PrTemplateConfig(required_sections=("## Summary", "## Fix"), require_closing_keyword=True),
    }
    fields.update(overrides)
    return RepoProfile(**fields)


def test_profile_scope_formats_gates_and_label_taxonomy() -> None:
    scope = persona._profile_scope(_custom_profile(), default_branch="trunk", issue_number=42)
    gates = scope["gates"]
    assert gates["push"] == "`fmt`: `ruff format .` (auto-amended into HEAD) → `lint`: `ruff check .`"
    assert (
        gates["open_pr"]
        == "`fmt`: `ruff format .` (auto-amended into HEAD) → `lint`: `ruff check .` → `test`: `pytest -q`"
    )
    assert gates["retag"] == "`fmt`: `ruff format .` (auto-amended into HEAD)"
    assert gates["mutating_commands"] == "`ruff format .`"
    assert gates["has_push"] and gates["has_any"] and gates["has_mutating"]

    triage = scope["triage"]
    assert triage["primary_types"] == "`bug`, `question`"
    assert triage["auto_pr_types"] == "`bug`"
    assert triage["has_labels_doc"]
    doc = triage["labels_doc"]
    assert "`priority`" in doc and "`p1`, `p2`" in doc
    assert "`area`" in doc and "`area:cli`" in doc
    assert "`platform`" not in doc
    assert "`component`: Affected component." in doc and "`comp:`" in doc

    review = scope["pr_review"]
    assert not review["has_ranks"] and review["has_types"] and review["has_areas"]
    assert review["area_labels"] == "`area:cli`, `area:core`"
    categories = review["categories_doc"]
    assert "`rank`" not in categories
    assert "`type`" in categories and "`fix`, `feat`" in categories
    assert "`component`" in categories
    assert "`rationale`" in categories

    template = scope["pr_template"]
    assert template["required_sections"] == "`## Summary`, `## Fix`"
    assert template["body_template"].startswith("## Summary\n<details>\n\n## Fix\n<")
    assert template["body_template"].endswith("\n\nFixes #42")
    assert scope["default_branch"] == "trunk"


def test_profile_scope_neutral_profile_has_empty_optional_docs() -> None:
    profile = RepoProfile(
        triage=TriageConfig(priority_labels=()),
        pr_template=PrTemplateConfig(required_sections=(), require_closing_keyword=False),
    )
    scope = persona._profile_scope(profile)
    assert scope["gates"]["push"] == ""
    assert not scope["gates"]["has_any"]
    assert scope["triage"]["labels_doc"] == ""
    assert not scope["triage"]["has_labels_doc"]
    assert scope["pr_template"]["body_template"] == ""
    assert persona._profile_scope(None)["pr_template"]["body_template"].endswith("Fixes #<N>")


def test_profile_scope_renders_into_host_tool_descriptions(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(
        repo_dir / "host_tools.toml",
        "[gh_push_branch]\n"
        'description = "Push to {{default_branch}}.{{#if gates.has_push}} Gates: {{gates.push}}.'
        '{{else}} No gates.{{/if}}"\n'
        "[gh_open_pr.parameters]\n"
        'body = "Body skeleton:\\n{{pr_template.body_template}}"\n',
    )
    gated = _custom_profile(prompts_dirs=(repo_dir,))
    assert persona.host_tool_description("gh_push_branch", profile=gated, default_branch="trunk") == (
        "Push to trunk. Gates: `fmt`: `ruff format .` (auto-amended into HEAD) → `lint`: `ruff check .`."
    )
    ungated = RepoProfile(prompts_dirs=(repo_dir,))
    assert persona.host_tool_description("gh_push_branch", profile=ungated) == "Push to main. No gates."
    body = persona.host_tool_parameter_description("gh_open_pr", "body", profile=gated)
    assert body.startswith("Body skeleton:\n## Summary\n<details>")
    assert body.endswith("Fixes #<N>")


def test_profile_scope_renders_into_prompts(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(
        repo_dir / "system_append.md",
        "Types: {{triage.primary_types}}\n{{triage.labels_doc}}\n---\n{{pr_template.body_template}}\n",
    )
    _write(repo_dir / "kickoff_pr_review.md", "{{pr_review.categories_doc}}\n")
    profile = _custom_profile(prompts_dirs=(repo_dir,))
    out = persona.system_append(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="bot", profile=profile)
    assert out.startswith("Types: `bug`, `question`\n- `priority`")
    assert out.endswith("Fixes #1080\n")
    review = persona.kickoff_pr_review(repo=_Repo(), pr=_Pr(), workspace=_Workspace(), profile=profile)
    assert "- `type`: exactly one of `fix`, `feat`" in review


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_validate_prompts_accepts_default_and_custom_profiles(tmp_path: Path) -> None:
    assert persona.validate_prompts(RepoProfile()) == []
    repo_dir, _, global_dir = _layer_dirs(tmp_path)
    _write(repo_dir / "completion_reminder.append.md", "{{#if gates.has_push}}Run {{gates.push}}.{{/if}}\n")
    _write(
        global_dir / "fragments" / "triage_rules.md", "{{#if triage.has_labels_doc}}\n{{triage.labels_doc}}\n{{/if}}\n"
    )
    _write(repo_dir / "host_tools.toml", '[gh_open_pr]\ndescription = "Open against {{default_branch}}."\n')
    profile = _custom_profile(
        prompts_dirs=(repo_dir, global_dir),
        prompt_fragments={"merit_gate": "{{#if custom}}never{{/if}}Merit for #{{issue.number}}"},
    )
    assert persona.validate_prompts(profile, default_branch="trunk") == []


def test_validate_prompts_reports_malformed_templates_and_fragments(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(repo_dir / "kickoff_issue.md", "{{#if gates.has_push}}unclosed\n")
    _write(repo_dir / "fragments" / "triage_rules.md", "{{/if}}\n")
    _write(repo_dir / "host_tools.toml", '[gh_open_pr]\ndescription = "{{#if x}}a{{else}}b{{else}}c{{/if}}"\n')
    _write(repo_dir / "resume_triage.md", "{{issue.nubmer}}\n")
    profile = RepoProfile(prompts_dirs=(repo_dir,), prompt_fragments={"merit_gate": "{{#if a}}"})
    errors = persona.validate_prompts(profile)
    assert any(error.startswith("kickoff_issue.md:") and "unclosed" in error for error in errors)
    assert any("triage_rules.md" in error and "stray" in error for error in errors)
    assert any("host_tools.toml['gh_open_pr'].description" in error for error in errors)
    assert any("prompt fragment 'merit_gate'" in error for error in errors)
    assert any("resume_triage.md" in error and "{{issue.nubmer}}" in error for error in errors)


def test_validate_prompts_reports_primary_type_without_next_step() -> None:
    profile = RepoProfile(triage=TriageConfig(primary_types=("bug", "security")))
    errors = persona.validate_prompts(profile)
    assert any("next_steps" in error and "'security'" in error for error in errors)


def test_validate_prompts_reports_invalid_toml(tmp_path: Path) -> None:
    repo_dir, _, _ = _layer_dirs(tmp_path)
    _write(repo_dir / "todo_phases.toml", "[[review_pr]\n")
    _write(repo_dir / "host_tools.toml", '[gh_open_pr]\ndescription = ""\n')
    errors = persona.validate_prompts(RepoProfile(prompts_dirs=(repo_dir,)))
    assert any(error.startswith("todo_phases.toml:") and "invalid TOML" in error for error in errors)
    assert any("host_tools.toml['gh_open_pr'].description must be a non-empty string" in error for error in errors)


def test_philosophy_fragment_renders_into_issue_and_pr_review_prompts(tmp_path: Path) -> None:
    heading = "# Repository philosophy & things to avoid"
    kwargs = {"repo": _Repo(), "issue": _Issue(), "workspace": _Workspace(), "bot_login": "robomp"}
    for render in (persona.system_append, persona.system_append_pr_review):
        assert heading not in render(**kwargs)
        assert heading not in render(**kwargs, profile=RepoProfile())

    _write(tmp_path / "fragments" / "philosophy.md", "Prefer deletion over {{default_branch}} shims.\n")
    from_file = RepoProfile(prompts_dirs=(tmp_path,))
    inline = RepoProfile(prompt_fragments={"philosophy": "No speculative abstractions."})
    for render in (persona.system_append, persona.system_append_pr_review):
        out = render(**kwargs, profile=from_file)
        assert heading in out
        assert "Prefer deletion over main shims." in out
        out = render(**kwargs, profile=inline)
        assert f"{heading}\nNo speculative abstractions." in out
