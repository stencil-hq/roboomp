// Repositories: every served repo with its lane, open items, how many of them
// robomp has handled, live work, failures and sync freshness. Data comes from
// the shared overview poll (its `repos` equal GET /api/repos), so this page
// adds no request of its own. Sort and filter live in the URL (?sort=, ?q=).

import { useSearchParams } from "@solidjs/router";
import { createMemo, Index, type JSX, Show } from "solid-js";
import { fmtCount, fmtPercent, fmtRelative, fmtTimestamp, repoPath } from "../../api/format";
import { createNow } from "../../api/poll";
import type { RepoSummary } from "../../api/types";
import { PageHeader, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Card, Chip, EmptyState, Hero, Icon, Input, Stat, StatGroup, StatusDot, Table, Td, Th, Tr } from "../../ui";
import { coverage, filterRepos, formatSort, nextSort, openItems, parseSort, type RepoSort, type RepoSortKey, sortRepos } from "./model";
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
    const sum = (f: (r: RepoSummary) => number) => repos.reduce((n, r) => n + f(r), 0);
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
  const down = () => !all() && app.overview.error() !== undefined;

  return (
    <>
      <Hero>
        <div class="rb-page-hero">
          <PageHeader
            crumb="repos"
            title="Repositories"
            actions={
              <Button href="/setup" icon={<Icon name="settings" size={14} />}>
                Setup checks
              </Button>
            }
          >
            Every repository this instance serves: open items from the issue index, how many roboomp has handled, and what is in flight.
          </PageHeader>
          <StatGroup class="rb-rise rb-stagger-2" aria-label="Totals across repositories">
            <Stat
              label="Open items"
              value={fmtCount(all() ? totals().open : undefined)}
              delta={all() ? `${fmtCount(totals().issues)} issues · ${fmtCount(totals().prs)} PRs` : undefined}
            />
            <Stat
              label="Handled"
              value={all() && totals().open ? fmtPercent(Math.min(1, totals().handled / totals().open)) : "—"}
              unit={all() && totals().open ? "%" : undefined}
              delta={all() ? `${fmtCount(totals().handled)} of ${fmtCount(totals().open)} open` : undefined}
            />
            <Stat
              label={
                <>
                  <StatusDot tone={totals().running > 0 ? "live" : "idle"} />
                  Running
                </>
              }
              value={fmtCount(all() ? totals().running : undefined)}
              delta={all() ? `${fmtCount(totals().queued)} queued` : undefined}
            />
            <Stat
              label="Failed 24h"
              value={<span classList={{ "rp-fail": totals().failed > 0 }}>{fmtCount(all() ? totals().failed : undefined)}</span>}
              delta={all() ? `${fmtCount(totals().done)} done` : undefined}
            />
          </StatGroup>
        </div>
      </Hero>

      <div class="rb-page">
        <div class="rp-toolbar rb-rise rb-stagger-3">
          <Input
            class="rp-search"
            size="sm"
            type="search"
            placeholder="Filter by repo or lane"
            aria-label="Filter repositories"
            prefix={<Icon name="search" size={14} />}
            value={params.q ?? ""}
            onInput={(event) => setParams({ q: event.currentTarget.value || undefined }, { replace: true })}
          />
          <span class="rb-muted rp-count">
            <Show when={all()}>
              {rows().length === all()!.length ? `${rows().length} repositories` : `${rows().length} of ${all()!.length} repositories`}
            </Show>
          </span>
        </div>

        <Show
          when={rows().length}
          fallback={
            <Card class="rb-rise rb-stagger-4">
              <Show when={!down()} fallback={<BackendDown onRetry={() => void app.overview.refresh()} />}>
                <EmptyState icon="repo" title={!all() ? "Loading…" : params.q ? "No repository matches" : "No repositories served"}>
                  <Show when={all() && !params.q}>
                    Add a <code class="rb-mono">[repos."owner/name"]</code> table to a manifest; the Setup page explains how.
                  </Show>
                  <Show when={all() && params.q}>Nothing matches “{params.q}”.</Show>
                </EmptyState>
              </Show>
            </Card>
          }
        >
          <Card flush class="rp-table rb-rise rb-stagger-4">
            <Table>
              <thead>
                <tr>
                  <SortTh sort={sort()} key="repo" onSort={setSort}>
                    Repository
                  </SortTh>
                  <SortTh sort={sort()} key="lane" onSort={setSort}>
                    Lane
                  </SortTh>
                  <SortTh sort={sort()} key="open" onSort={setSort} num>
                    Open issues · PRs
                  </SortTh>
                  <SortTh sort={sort()} key="handled" onSort={setSort} num>
                    Handled
                  </SortTh>
                  <SortTh sort={sort()} key="active" onSort={setSort} num>
                    Running · queued
                  </SortTh>
                  <SortTh sort={sort()} key="failed" onSort={setSort} num>
                    Failed 24h
                  </SortTh>
                  <SortTh sort={sort()} key="activity" onSort={setSort} num>
                    Last activity
                  </SortTh>
                  <Th>Features</Th>
                  <SortTh sort={sort()} key="synced" onSort={setSort} num>
                    Index synced
                  </SortTh>
                </tr>
              </thead>
              <tbody>
                <Index each={rows()}>
                  {(repo, i) => (
                    <Tr linked class="rb-rise" style={{ "--i": Math.min(i, 12) + 5 }}>
                      <Td primary>
                        <a class="rb-mono rp-name" href={repoPath(repo().repo)}>
                          {repo().repo}
                        </a>
                      </Td>
                      <Td mono>{repo().lane ?? "—"}</Td>
                      <Td num>
                        {fmtCount(repo().open_issues)}
                        <span class="rp-sep">·</span>
                        {fmtCount(repo().open_prs)}
                      </Td>
                      <Td num>
                        <Coverage repo={repo()} />
                      </Td>
                      <Td num>
                        <Active repo={repo()} />
                      </Td>
                      <Td num>
                        <span classList={{ "rp-fail": repo().failed_24h > 0 }}>{fmtCount(repo().failed_24h)}</span>
                      </Td>
                      <Td num title={fmtTimestamp(repo().last_activity_at)}>
                        {fmtRelative(repo().last_activity_at, now())}
                      </Td>
                      <Td>
                        <Flags repo={repo()} />
                      </Td>
                      <Td num title={fmtTimestamp(repo().index_synced_at)}>
                        <span classList={{ "rb-muted": !repo().index_synced_at }}>{repo().index_synced_at ? fmtRelative(repo().index_synced_at, now()) : "never"}</span>
                      </Td>
                    </Tr>
                  )}
                </Index>
              </tbody>
            </Table>
          </Card>

          <ul class="rp-cards" aria-label="Repositories">
            <Index each={rows()}>
              {(repo, i) => (
                <li class="rb-rise" style={{ "--i": Math.min(i, 12) + 4 }}>
                  <Card
                    interactive
                    class="rp-card"
                    onClick={(event) => {
                      if (!(event.target as Element).closest("a")) event.currentTarget.querySelector<HTMLAnchorElement>("a")?.click();
                    }}
                  >
                    <div class="rp-card-head">
                      <a class="rb-mono rp-name" href={repoPath(repo().repo)}>
                        {repo().repo}
                      </a>
                      <Show when={repo().lane}>
                        <Chip>{repo().lane}</Chip>
                      </Show>
                    </div>
                    <dl class="rb-kv rp-card-kv">
                      <div>
                        <dt>Open issues · PRs</dt>
                        <dd>
                          {fmtCount(repo().open_issues)} · {fmtCount(repo().open_prs)}
                        </dd>
                      </div>
                      <div>
                        <dt>Running · queued</dt>
                        <dd>
                          <Active repo={repo()} />
                        </dd>
                      </div>
                      <div>
                        <dt>Failed 24h</dt>
                        <dd classList={{ "rp-fail": repo().failed_24h > 0 }}>{fmtCount(repo().failed_24h)}</dd>
                      </div>
                      <div>
                        <dt>Last activity</dt>
                        <dd>{fmtRelative(repo().last_activity_at, now())}</dd>
                      </div>
                      <div>
                        <dt>Index synced</dt>
                        <dd>{repo().index_synced_at ? fmtRelative(repo().index_synced_at, now()) : "never"}</dd>
                      </div>
                    </dl>
                    <div class="rp-card-foot">
                      <Coverage repo={repo()} wide />
                      <Flags repo={repo()} />
                    </div>
                  </Card>
                </li>
              )}
            </Index>
          </ul>
        </Show>
      </div>
    </>
  );
}

function SortTh(props: { sort: RepoSort; key: RepoSortKey; onSort: (key: RepoSortKey) => void; num?: boolean; children: JSX.Element }) {
  const active = () => props.sort.key === props.key;
  return (
    <Th num={props.num} aria-sort={active() ? (props.sort.desc ? "descending" : "ascending") : "none"}>
      <button type="button" class="rp-sort" classList={{ "rp-sort--active": active() }} onClick={() => props.onSort(props.key)}>
        {props.children}
        <Icon name={active() && !props.sort.desc ? "chevron-up" : "chevron-down"} size={12} />
      </button>
    </Th>
  );
}

/** Handled count over a square cyan bar of handled/open. */
export function Coverage(props: { repo: RepoSummary; wide?: boolean }) {
  const ratio = () => coverage(props.repo);
  return (
    <span class="rp-cov" classList={{ "rp-cov--wide": props.wide }} title={ratio() === null ? "Nothing open" : `${fmtPercent(ratio()!)}% of open items handled`}>
      <span class="rp-cov-num">
        {fmtCount(props.repo.handled)}
        <Show when={ratio() !== null}>
          <span class="rb-muted"> · {fmtPercent(ratio()!)}%</span>
        </Show>
      </span>
      <span class="rp-cov-track" aria-hidden="true">
        <i class="rb-bar-cell" style={{ "--rb-bar": ratio() ?? 0 }} />
      </span>
    </span>
  );
}

function Active(props: { repo: RepoSummary }) {
  return (
    <span class="rp-active">
      <span classList={{ "rp-live": props.repo.running > 0 }}>
        <Show when={props.repo.running > 0}>
          <StatusDot tone="live" />
        </Show>
        {props.repo.running}
      </span>
      <span class="rp-sep">·</span>
      <span classList={{ "rb-muted": props.repo.queued === 0 }}>{props.repo.queued}</span>
    </span>
  );
}

function Flags(props: { repo: RepoSummary }) {
  return (
    <span class="rb-row rp-flags">
      <Show when={props.repo.pr_review_enabled}>
        <Badge>PR review</Badge>
      </Show>
      <Show when={props.repo.release_enabled}>
        <Badge>Releases</Badge>
      </Show>
      <Show when={!props.repo.pr_review_enabled && !props.repo.release_enabled}>
        <span class="rb-muted">—</span>
      </Show>
    </span>
  );
}

function BackendDown(props: { onRetry: () => void }) {
  return (
    <EmptyState
      icon="alert"
      title="The roboomp server is unreachable"
      action={
        <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => props.onRetry()}>
          Retry now
        </Button>
      }
    >
      Repository data appears as soon as it answers again; the page retries every few seconds.
    </EmptyState>
  );
}
