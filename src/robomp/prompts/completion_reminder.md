Turn ended unfinished.

Issue: {{repo.full_name}}#{{issue.number}} — {{issue.title}}
Branch: `{{workspace.branch}}`

Issue classified into a PR workflow ({{triage.auto_pr_types}}); NO turn-ending action. Exactly one turn-ending action:
1. `gh_push_branch` + `gh_open_pr` — committed change; pushed branch; opened PR.
2. `mark_unable_to_reproduce` — `bug` / `documentation` only: genuinely cannot reproduce after a real attempt; need reporter-provided reproduction details.
3. `abort_task` — unrecoverable environment failure.

Review TodoList and prior tool calls; continue where stopped. Do NOT re-classify or re-post the same preamble comment. Change drafted in worktree → commit, push, open PR now. No source files edited → make the change; continue to PR.

MUST end this turn: call one of the three listed tools.
