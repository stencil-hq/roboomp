// Repo detail: header (repo, lane, flags, forge link, actions), live summary
// stats, and tabs on a sticky bar, deep-linked as `?tab=items|queue|backlog|
// releases|config` (Items filters are `?state=&kind=&q=` on top).

import { useParams, useSearchParams } from "@solidjs/router";
import { Match, Show, Switch } from "solid-js";
import { api } from "../../api/client";
import { fmtCount, fmtPercent, fmtRelative, fmtTimestamp } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import { PageHeader, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { BacklogSweep } from "../../app/BacklogSweep";
import { Badge, Button, Card, Chip, EmptyState, Hero, Icon, Stat, StatGroup, StatusDot, Tabs } from "../../ui";
import { ConfigTab } from "./config";
import { ItemsTab } from "./items";
import { parseTab, type RepoTab } from "./model";
import { Panel, QueueTab, ReleasesTab } from "./panels";
import "./repo.css";

export default function RepoPage() {
  const app = useApp();
  const params = useParams<{ owner: string; name: string }>();
  const [search, setSearch] = useSearchParams<{ tab?: string }>();
  const repo = () => `${params.owner}/${params.name}`;
  const tab = () => parseTab(search.tab);
  const now = createNow(5000);
  useTitle(() => repo());

  const detail = createPoll((signal) => api.repo(repo(), { signal, silent: true }), 5000, { key: repo, name: "Repository" });
  const summary = () => detail.data()?.summary;
  const open = () => (summary() ? summary()!.open_issues + summary()!.open_prs : 0);
  const forgeRepoUrl = () => `${app.forgeUrl().replace(/\/+$/, "")}/${repo()}`;
  // Plain tab switches push history (Back returns to the previous tab); the tab's own filters are dropped.
  const setTab = (next: RepoTab) => setSearch({ tab: next === "items" ? undefined : next, state: undefined, kind: undefined, q: undefined });

  const tabs = () => [
    { id: "items" as const, label: "Items", count: summary() ? open() : null },
    { id: "queue" as const, label: "Queue", count: summary() ? summary()!.running + summary()!.queued : null },
    { id: "backlog" as const, label: "Backlog" },
    { id: "releases" as const, label: "Releases" },
    { id: "config" as const, label: "Config" },
  ];

  return (
    <Switch>
      <Match when={detail.error()?.status === 404}>
        <div class="rb-page">
          <PageHeader crumb="repos" title={<span class="rb-mono">{repo()}</span>} />
          <Card class="rb-rise rb-stagger-1">
            <EmptyState
              icon="repo"
              title="This repository is not served"
              action={
                <Button href="/repos" size="sm" icon={<Icon name="arrow-left" size={14} />}>
                  All repositories
                </Button>
              }
            >
              No manifest lists <code class="rb-mono">{repo()}</code>. Repositories are added by the operator in <code class="rb-mono">robomp.toml</code>; see Setup.
            </EmptyState>
          </Card>
        </div>
      </Match>
      <Match when={true}>
        <Hero>
          <div class="rb-page-hero">
            <PageHeader
              crumb="repos"
              title={
                <>
                  <span class="rb-mono rd-title">{repo()}</span>
                  <Show when={summary()?.lane}>
                    <Chip title="Dispatch lane">{summary()!.lane}</Chip>
                  </Show>
                  <Show when={summary()?.pr_review_enabled}>
                    <Badge>PR review</Badge>
                  </Show>
                  <Show when={summary()?.release_enabled}>
                    <Badge>Releases</Badge>
                  </Show>
                </>
              }
              actions={
                <>
                  <Button href={forgeRepoUrl()} target="_blank" rel="noreferrer" variant="ghost" icon={<Icon name="external" size={14} />}>
                    Open on forge
                  </Button>
                  <Show when={app.canMutate()}>
                    <Button icon={<Icon name="inbox" size={14} />} onClick={() => setTab("backlog")}>
                      Sweep backlog
                    </Button>
                    <Button variant="primary" icon={<Icon name="sparkle" size={14} />} onClick={() => app.openTriage(`${repo()}#`)}>
                      Triage issue
                    </Button>
                  </Show>
                </>
              }
            >
              <Show when={detail.data()} fallback={detail.error() ? "The roboomp server is unreachable; retrying." : "Loading…"}>
                <span class="rd-lede">
                  <span>
                    Manifest <span class="rb-mono">{detail.data()!.manifest_path ?? "env-only (no manifest)"}</span>
                  </span>
                  <span title={fmtTimestamp(summary()?.last_activity_at)}>
                    Last activity <span class="rb-mono">{fmtRelative(summary()?.last_activity_at, now())}</span>
                  </span>
                  <span title={fmtTimestamp(summary()?.index_synced_at)}>
                    Index synced <span class="rb-mono">{summary()?.index_synced_at ? fmtRelative(summary()!.index_synced_at, now()) : "never"}</span>
                  </span>
                </span>
              </Show>
            </PageHeader>
            <StatGroup class="rb-rise rb-stagger-2" aria-label={`${repo()} totals`}>
              <Stat
                label="Open"
                value={fmtCount(summary() ? open() : undefined)}
                delta={summary() ? `${fmtCount(summary()!.open_issues)} issues · ${fmtCount(summary()!.open_prs)} PRs` : undefined}
              />
              <Stat
                label="Handled"
                value={summary() && open() ? fmtPercent(Math.min(1, summary()!.handled / open())) : "—"}
                unit={summary() && open() ? "%" : undefined}
                delta={summary() ? `${fmtCount(summary()!.handled)} of ${fmtCount(open())} open` : undefined}
              />
              <Stat
                label={
                  <>
                    <StatusDot tone={(summary()?.running ?? 0) > 0 ? "live" : "idle"} />
                    Running
                  </>
                }
                value={fmtCount(summary()?.running)}
                delta={summary() ? `${fmtCount(summary()!.queued)} queued` : undefined}
              />
              <Stat
                label="Failed 24h"
                value={<span classList={{ "rd-fail": (summary()?.failed_24h ?? 0) > 0 }}>{fmtCount(summary()?.failed_24h)}</span>}
                delta={summary() ? `${fmtCount(summary()!.done_24h)} done` : undefined}
              />
            </StatGroup>
          </div>
        </Hero>

        <div class="rb-sticky-bar rd-bar">
          <Tabs aria-label="Repository views" idPrefix="rd" items={tabs()} value={tab()} onChange={setTab} />
        </div>

        <div class="rb-page" role="tabpanel" id={`rd-panel-${tab()}`} aria-labelledby={`rd-tab-${tab()}`}>
          <Switch>
            <Match when={tab() === "items"}>
              <ItemsTab repo={repo()} now={now()} />
            </Match>
            <Match when={tab() === "queue"}>
              <QueueTab repo={repo()} />
            </Match>
            <Match when={tab() === "backlog"}>
              <Panel title="Backlog sweep">
                <BacklogSweep repo={repo()} onQueued={() => void detail.refresh()} />
              </Panel>
            </Match>
            <Match when={tab() === "releases"}>
              <ReleasesTab repo={repo()} enabled={summary()?.release_enabled} manifest={detail.data()?.manifest_path ?? null} now={now()} />
            </Match>
            <Match when={tab() === "config"}>
              <ConfigTab detail={detail.data()} error={detail.error() !== undefined} />
            </Match>
          </Switch>
        </div>
      </Match>
    </Switch>
  );
}
