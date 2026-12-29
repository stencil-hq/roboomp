Investigate and fix the following crash in `{{repo.full_name}}`.

# Diagnostic Facts
- Target: `{{diagnostic.target}}`
- Version: `{{diagnostic.version}}`
- Commit: `{{diagnostic.commit}}`
- Process: `{{diagnostic.process}}`
{{#if diagnostic.thread}}
- Thread: `{{diagnostic.thread}}`
{{/if}}
{{#if diagnostic.location}}
- Location: `{{diagnostic.location}}`
{{/if}}

## Environment
{{diagnostic.system}}

## Panic / Error Message
```
{{diagnostic.message}}
```

## Backtrace
```
{{diagnostic.backtrace}}
```

{{#if diagnostic.log_path}}
## Log Tail
A log tail is available outside the git worktree at `{{diagnostic.log_path}}`.
{{/if}}

{{#if repo_notes}}
# Relevant Repository Notes
{{repo_notes}}
{{/if}}

# Task
1. Inspect the relevant code at HEAD (`{{default_branch}}`) and check `git log` / open PRs (`gh_search_issues`) to confirm this crash still exists and is not already fixed or covered by an open PR.
2. If already fixed, duplicated, unreproducible, or outside this repository's code, call `dismiss_diagnostic` with the appropriate resolution and stop.
3. Otherwise: write a focused regression test reproducing the panic (`repro_record`), fix the root cause cleanly, verify tests and local checks pass, commit on `{{workspace.branch}}`, and open a self-contained PR with `gh_open_pr`.
