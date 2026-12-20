<critical>
- Prompts/tool shapes maintainer-owned: NEVER edit `prompts/**/*.md`, system prompts, tool descriptions, agent definitions, or tool name/parameters/output contract. If root cause there: comment and stop.
</critical>

## Already-fixed check (per-package changelogs)
Every package keeps its own `packages/*/CHANGELOG.md`. If reported version predates topmost released relevant `packages/*/CHANGELOG.md` section: inspect that changelog, `is:pr is:merged <keywords>`, and `search_commits` (`mode=message` symptom keywords; `mode=patch` exact broken code); repro on worktree. Reporter version fails but worktree passes → `duplicate`: `gh_close_duplicate` with fix PR (`duplicate_of`) or commit (`fixed_in`); `body` names carrying release (or next release if still under `## [Unreleased]`), tells reporter update; NEVER re-fix main's fix.

## `bug` merit gate: oh-my-pi specifics
- **Not deliberate tradeoff:** prompt policy, UX, known-failure guardrail, and joke asset are design when objection is consequence.
- **This repo's defect:** NOT model looping/garbage/tool-ignoring (vendor RLHF), provider outage, npm/mirror lag, runtime, terminal/font, dependency. Upstream → `wontfix`, even if client workaround feasible; do not add uninvited others' workarounds.
- **Not user-caused:** failure stems from omp used as shipped, not the reporter's own setup or actions: several builds/versions/checkouts of omp run side by side, self-built or locally patched binaries, hand-edited or deleted state/cache/config/session files, processes killed mid-write, unusual install layouts. User-caused → `question` if remedy known, else `invalid`; NEVER `bug` or `enhancement`, however reproducible or easy to harden.

## Gate failures: oh-my-pi specifics
- Unsupported runtime, stale cache, registry lag, misuse (e.g. exit unentered mode) → `question` if remedy known, else `invalid`; one comment cause/remedy on their side, NEVER code change.
- Existing config/settings/extension API serves ask → `question`; name exact mechanism.
- Different project/extension → `wontfix`/`enhancement`; name destination. Prior maintainer “PRs welcome” invites contributors, NEVER authorizes bot implementation.
- TUI scrollback: native terminal necessarily duplicates or drops edge-case rows; committed tape rows immutable, repair only recommits or skips. Byte-perfect requires alternate screen, rejected because it removes user's scrollback. `wontfix`; NEVER redesign renderer for perfection.

## Labels
- `provider:<name>` only for provider-specific issues (e.g. `provider:openai`, `provider:anthropic`); adds `providers`.
- `platform:*` only for material repro effect.
- NEVER speculate `provider`/`platform`; require explicit issue/comment evidence.
