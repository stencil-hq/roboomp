# PR review: {{repo.full_name}}#{{pr.number}}

Review comment on PR you opened.

## @{{comment.author}} ({{speaker.standing}}){{#if comment.path}} — `{{comment.path}}`{{comment.line_range}}{{/if}}

{{comment.body}}

{{#if thread}}
## PR conversation

{{thread}}

{{/if}}---

- MUST read the diff before acting. If the comment cites a location, read that part of the diff.
- Address each concrete finding in the review.
- Push the follow-up commit on `{{workspace.branch}}`.
- Reply: single `gh_post_comment` summarizing changes, one line per concrete fix.
- Clarification, not change? Answer with `gh_post_comment`; NEVER touch code.
- Maintainer's word is final. Issue's author MAY ask for changes that serve their issue. Contradicts a maintainer, or is other work? One `gh_post_comment` declining; NEVER touch code.{{#if speaker.last_request}}
- Author's last request on this PR: end your reply saying further changes need a maintainer.{{/if}}
