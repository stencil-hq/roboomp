Investigate and optimize the performance bottleneck captured in the following profile for `{{repo.full_name}}`.

# Diagnostic Facts
- Target: `{{diagnostic.target}}`
- Version: `{{diagnostic.version}}`
- Commit: `{{diagnostic.commit}}`
- Process: `{{diagnostic.process}}`
- Capture duration: {{diagnostic.trace_ms}} ms

## Environment
{{diagnostic.system}}

## Profile Summary
{{diagnostic.profile_summary}}

## Profile Data
- Chrome trace JSON (outside the git worktree): `{{diagnostic.trace_path}}`
- Summary Markdown: `{{diagnostic.summary_path}}`
{{#if diagnostic.log_path}}
- Log tail: `{{diagnostic.log_path}}`
{{/if}}

{{#if repo_notes}}
# Relevant Repository Notes
{{repo_notes}}
{{/if}}

# Task
1. Inspect the top spans, worst stalls, and full trace in `{{diagnostic.trace_path}}` to pinpoint the exact hot path in `{{repo.full_name}}`.
2. Check `git log` and open PRs (`gh_search_issues`) to confirm the bottleneck still exists on `{{default_branch}}` and is not already fixed or covered by an open PR.
3. If already fixed, duplicated, or the trace shows no actionable bottleneck in this repository's code (e.g. idle time or external OS/driver wait), call `dismiss_diagnostic` with the appropriate resolution and stop.
4. Otherwise: construct a focused local benchmark or measurement reproducing the bottleneck (`repro_record`), implement a clean optimization without sacrificing correctness, verify tests and before/after measurements, commit on `{{workspace.branch}}`, and open a self-contained PR with `gh_open_pr`.
