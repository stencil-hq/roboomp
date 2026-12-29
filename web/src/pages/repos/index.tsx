// Repositories: every repo this instance serves, with index coverage, live
// run counts and feature flags. Reads the shared overview poll (no extra
// request). `?q=` filters by name or lane and `?sort=` orders the table.

import { useSearchParams } from "@solidjs/router";
import { Badge, EmptyState, Icon, Input, LinkButton, Masthead, Pane, Progress, Stat, StatGroup, StatusDot, Table, Td, Th, Wall } from "@stencil-hq/ui";
import { createMemo, Index, Show } from "solid-js";
import { fmtCount, fmtPercent, fmtRelative, fmtTimestamp, repoPath } from "../../api/format";
import { createNow } from "../../api/poll";
import type { RepoSummary } from "../../api/types";
import { followRow, Loading, Toolbar, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import { coverage, filterRepos, formatSort, nextSort, openItems, parseSort, type RepoSortKey, sortRepos } from "./model";
import "./repos.css";

export default function ReposPage() {
  const app = useApp();
  const now = createNow(5000);
  const [params, setParams] = useSearchParams<{ q?: string; sort?: string }>();
  useTitle(() => "Repositories");

  const all = () => app.overview.data()?.repos;
  const sort = () => parseSort(params.sort);
  const rows = createMemo(() => sortRepos(filterRepos(all() ?? [], params.q ?? ""), sort()));
  const totals = createMemo(() => {
    const repos = all() ?? [];
    const sum = (pick: (repo: RepoSummary) => number) => repos.reduce((acc, repo) => acc + pick(repo), 0);
    return {
      open: sum(openItems),
      issues: sum((r) => r.open_issues),
      prs: sum((r) => r.open_prs),
      handled: sum((r) => r.handled),
      running: sum((r) => r.running),
      queued: sum((r) => r.queued),
      failed: sum((r) => r.failed_24h),
      done: sum((r) => r.done_24h),
    };
  });
  const setSort = (key: RepoSortKey) => setParams({ sort: formatSort(nextSort(sort(), key)) }, { replace: true });
  /** A column's order for its header: the pointer shows only on the sorted one. */
  const order = (key: RepoSortKey) => (sort().key === key ? (sort().desc ? "desc" : "asc") : "none");

  return (
    <Wall>
      <Masthead
        cols={8}
        rows={4}
        eyebrow="Served repositories"
        title="Repositories"
        lede="Open items from the issue index, how many roboomp has handled, and what is in flight."
        actions={
          <LinkButton href="/setup" icon="settings">
            Setup checks
          </LinkButton>
        }
      />
      <Pane class="rp-vitals" cols={8} rows={4} bleed>
        <StatGroup aria-label="Totals across repositories">
          <Stat
            label="Open items"
            value={fmtCount(all() ? totals().open : undefined)}
            detail={all() ? `${fmtCount(totals().issues)} issues · ${fmtCount(totals().prs)} PRs` : undefined}
          />
          <Stat
            label="Handled"
            value={all() && totals().open ? fmtPercent(Math.min(1, totals().handled / totals().open)) : "—"}
            unit={all() && totals().open ? "%" : undefined}
            detail={all() ? `${fmtCount(totals().handled)} of ${fmtCount(totals().open)} open` : undefined}
          />
          <Stat label="Running" value={fmtCount(all() ? totals().running : undefined)} detail={all() ? `${fmtCount(totals().queued)} queued` : undefined} />
          <Stat
            label="Failed · 24h"
            value={fmtCount(all() ? totals().failed : undefined)}
            delta={totals().failed ? "failing" : undefined}
            tone="red"
            detail={all() ? `${fmtCount(totals().done)} done` : undefined}
          />
        </StatGroup>
      </Pane>

      <Toolbar>
        <Input
          class="is-wide"
          type="search"
          placeholder="Filter by repo or lane"
          aria-label="Filter repositories"
          prefix={<Icon name="search" size={14} aria-hidden="true" />}
          value={params.q ?? ""}
          onInput={(event) => setParams({ q: event.currentTarget.value || undefined }, { replace: true })}
          spellcheck={false}
          autocomplete="off"
        />
        <span class="console-toolbar-gap" />
        <Show when={all()}>
          {(repos) => (
            <span class="console-toolbar-note" role="status">
              {rows().length === repos().length ? `${rows().length} repositories` : `${rows().length} of ${repos().length} repositories`}
            </span>
          )}
        </Show>
      </Toolbar>

      <Pane code="REP-01" title="Repositories" bleed>
        <Show
          when={rows().length}
          fallback={
            <Show when={all()} fallback={<Show when={app.overview.error()} fallback={<Loading lines={6} />}>{(error) => <Unreachable what="repositories" detail={error().detail} onRetry={() => void app.overview.refresh()} />}</Show>}>
              <EmptyState icon="branch" title={params.q ? "No repository matches" : "No repositories served"}>
                <Show when={params.q} fallback={<>Add a <code class="console-code">[repos."owner/name"]</code> table to a manifest; the Setup page explains how.</>}>
                  Nothing matches “{params.q}”.
                </Show>
              </EmptyState>
            </Show>
          }
        >
          <Table aria-label="Repositories">
            <thead>
              <tr>
                <Th sort={order("repo")} onSort={() => setSort("repo")}>
                  Repository
                </Th>
                <Th sort={order("lane")} onSort={() => setSort("lane")}>
                  Lane
                </Th>
                <Th num sort={order("open")} onSort={() => setSort("open")}>
                  Issues · PRs
                </Th>
                <Th sort={order("handled")} onSort={() => setSort("handled")}>
                  Handled
                </Th>
                <Th num sort={order("active")} onSort={() => setSort("active")}>
                  Live · queued
                </Th>
                <Th num sort={order("failed")} onSort={() => setSort("failed")}>
                  Failed 24h
                </Th>
                <Th num sort={order("activity")} onSort={() => setSort("activity")}>
                  Activity
                </Th>
                <Th>Features</Th>
                <Th num sort={order("synced")} onSort={() => setSort("synced")}>
                  Synced
                </Th>
              </tr>
            </thead>
            <tbody>
              <Index each={rows()}>
                {(repo) => (
                  <tr class="console-row-link" onClick={followRow}>
                    <Td primary mono>
                      <a class="console-ref" href={repoPath(repo().repo)}>
                        {repo().repo}
                      </a>
                    </Td>
                    <Td mono>{repo().lane ?? "—"}</Td>
                    <Td num>
                      {fmtCount(repo().open_issues)}
                      <span class="rp-sep">·</span>
                      {fmtCount(repo().open_prs)}
                    </Td>
                    <Td>
                      <Coverage repo={repo()} />
                    </Td>
                    <Td num>
                      <span class="rp-active" classList={{ "is-live": repo().running > 0 }}>
                        <Show when={repo().running > 0}>
                          <StatusDot tone="purple" />
                        </Show>
                        {repo().running}
                      </span>
                      <span class="rp-sep">·</span>
                      <span classList={{ "console-quiet": repo().queued === 0 }}>{repo().queued}</span>
                    </Td>
                    <Td num class={repo().failed_24h > 0 ? "rp-fault" : undefined}>
                      {fmtCount(repo().failed_24h)}
                    </Td>
                    <Td num title={fmtTimestamp(repo().last_activity_at)}>
                      {fmtRelative(repo().last_activity_at, now())}
                    </Td>
                    <Td>
                      <span class="rp-flags">
                        <Show when={repo().pr_review_enabled}>
                          <Badge>PR review</Badge>
                        </Show>
                        <Show when={repo().release_enabled}>
                          <Badge>Releases</Badge>
                        </Show>
                        <Show when={!repo().pr_review_enabled && !repo().release_enabled}>—</Show>
                      </span>
                    </Td>
                    <Td num title={fmtTimestamp(repo().index_synced_at)} class={repo().index_synced_at ? undefined : "console-quiet"}>
                      {repo().index_synced_at ? fmtRelative(repo().index_synced_at, now()) : "never"}
                    </Td>
                  </tr>
                )}
              </Index>
            </tbody>
          </Table>
        </Show>
      </Pane>
    </Wall>
  );
}

/** How much of a repo's open work the bot has handled: the bar, the count and its share. */
function Coverage(props: { repo: RepoSummary }) {
  const ratio = () => coverage(props.repo);
  return (
    <span class="rp-cov" title={ratio() === null ? "Nothing open" : `${fmtPercent(ratio()!)}% of open items handled`}>
      <Progress value={ratio() ?? 0} max={1} label={`${props.repo.handled} of ${openItems(props.repo)} open items handled`} />
      <span class="mono">
        {fmtCount(props.repo.handled)}
        <Show when={ratio() !== null}>
          <span class="console-quiet"> · {fmtPercent(ratio()!)}%</span>
        </Show>
      </span>
    </span>
  );
}
