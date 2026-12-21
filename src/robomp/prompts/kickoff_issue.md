# New issue: {{repo.full_name}}#{{issue.number}}

Title: {{issue.title}}
Author: @{{issue.author}}
Labels (current): {{issue.labels}}
Default branch: `{{repo.default_branch}}`
Working branch: `{{workspace.branch}}` — checked out at cwd.

---

{{issue.body}}

---

Closest matches in the local issue index (text similarity; expect false hits):

{{candidates}}

---

Worktree: cwd; working branch ready for commits if classification calls for code. MUST complete:

1. **Triage first.** Read body and comments via `read` / `fetch_issue_thread`. Open every plausible match above with `fetch_issue_thread(number=N)` and compare symptoms and cause, NEVER titles alone; then `gh_search_issues` for further duplicates and already-merged fixes — reporter may use an older release than worktree; then call `classify_issue(primary=..., rationale=..., ...)` with any applicable optional labels its schema exposes (e.g. `priority`, `area`).

   Before `bug`, system-prompt merit gate: ALL pass — broken contract, demonstrated impact, deliberate-tradeoff check, upstream vs this-repo cause, premise verification, not user-caused.{{#if triage.feature_pr_types}} Before {{triage.feature_pr_types}}, system-prompt feature PR gate: wanted here, concrete, bounded.{{/if}} NEVER comment, push, or open a PR before classification.

2. Follow classification workflow; system prompt defines full per-type behavior:
   - `bug` / `documentation` → ack comment → reproduce → fix → PR.
   - `question` → one comment, then stop.
   - `enhancement` → {{#if triage.opens_pr.enhancement}}ack comment → implement → PR.{{else}}one thoughtful comment, then stop.{{/if}}
   - `proposal` → {{#if triage.opens_pr.proposal}}ack comment → implement → PR.{{else}}one thoughtful comment, then stop.{{/if}}
   - `wontfix` → one comment explaining design rationale, then stop.
   - `invalid` → one brief comment, then stop.
   - `duplicate` → `gh_close_duplicate` (comments and closes the issue), then stop.

3. If `bug` remains unreproduced after a real attempt, call `mark_unable_to_reproduce` with exact needed reporter details. NEVER guess fixes.
