// Repo detail: masthead (repo, lane, flags, forge link, actions), live summary
// readouts, and tabs on a docked strip, deep-linked as `?tab=items|queue|backlog|
// notes|releases|config` (Items and Notes filters are `?state=&kind=&q=` on top).

import { useParams, useSearchParams } from "@solidjs/router";
import { Badge, Button, LinkButton, Masthead, Pane, Stat, StatGroup, StatusPage, Wall } from "@stencil-hq/ui";
import { createSignal, Match, Show, Switch } from "solid-js";
import { api } from "../../api/client";
import { fmtCount, fmtPercent, fmtRelative, fmtTimestamp } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import { BacklogSweep } from "../../app/BacklogSweep";
import { TabStrip, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import { ConfigTab } from "./config";
import { ItemsTab } from "./items";
import { asProfile, parseTab, type RepoTab } from "./model";
import { NotesTab } from "./notes";
import { QueueTab, ReleasesTab } from "./panels";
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

  const tabs = (): { id: RepoTab; label: string; count?: number }[] => [
    { id: "items", label: "Items", count: summary() ? open() : undefined },
    { id: "queue", label: "Queue", count: summary() ? summary()!.running + summary()!.queued : undefined },
    { id: "backlog", label: "Backlog" },
    { id: "notes", label: "Notes" },
    { id: "releases", label: "Releases" },
    { id: "config", label: "Config" },
  ];

  // Table heads dock under the tab strip.
  const [dock, setDock] = createSignal(0);

  return (
    <Switch>
      <Match when={detail.error()?.status === 404}>
        <StatusPage
          code="404"
          title="This repository is not served"
          actions={
            <LinkButton href="/repos" icon="arrow-left">
              All repositories
            </LinkButton>
          }
        >
          No manifest lists <code class="console-code">{repo()}</code>. Repositories are added by the operator in <code class="console-code">robomp.toml</code>; see Setup.
        </StatusPage>
      </Match>
      <Match when={true}>
        <div class="console-page" style={{ "--console-dock": `${dock()}px` }}>
          <Wall>
            <Masthead
              cols={8}
              rows={4}
              eyebrow="Repository"
              title={<span class="console-title mono">{repo()}</span>}
              lede={
                <Show when={detail.data()} fallback={detail.error() ? "The roboomp server is unreachable; retrying." : "Reading the repository…"}>
                  {(d) => (
                    <>
                      <span class="re-flags">
                        <Show when={summary()?.lane}>
                          <Badge mono title="Dispatch lane">
                            lane {summary()!.lane}
                          </Badge>
                        </Show>
                        <Show when={summary()?.pr_review_enabled}>
                          <Badge tone="blue">PR review</Badge>
                        </Show>
                        <Show when={summary()?.release_enabled}>
                          <Badge tone="blue">Releases</Badge>
                        </Show>
                      </span>
                      <span class="console-lede">
                        <span>
                          Manifest <span class="mono">{d().manifest_path ?? "env-only (no manifest)"}</span>
                        </span>
                        <span title={fmtTimestamp(summary()?.last_activity_at)}>
                          Last activity <span class="mono">{fmtRelative(summary()?.last_activity_at, now())}</span>
                        </span>
                        <span title={fmtTimestamp(summary()?.index_synced_at)}>
                          Index synced <span class="mono">{summary()?.index_synced_at ? fmtRelative(summary()!.index_synced_at, now()) : "never"}</span>
                        </span>
                      </span>
                    </>
                  )}
                </Show>
              }
              actions={
                <>
                  <Show when={app.canMutate()}>
                    <Button variant="primary" icon="sparkle" onClick={() => app.openTriage(`${repo()}#`)}>
                      Triage issue
                    </Button>
                    <Button icon="layers" onClick={() => setTab("backlog")}>
                      Sweep backlog
                    </Button>
                  </Show>
                  <LinkButton href={forgeRepoUrl()} target="_blank" rel="noreferrer" variant="ghost" trailingIcon="external">
                    Open on forge
                  </LinkButton>
                </>
              }
            />
            <Pane class="re-vitals" cols={8} rows={4} bleed>
              <StatGroup aria-label={`${repo()} totals`}>
                <Stat
                  label="Open"
                  value={fmtCount(summary() ? open() : undefined)}
                  detail={summary() ? `${fmtCount(summary()!.open_issues)} issues · ${fmtCount(summary()!.open_prs)} PRs` : undefined}
                />
                <Stat
                  label="Handled"
                  value={summary() && open() ? fmtPercent(Math.min(1, summary()!.handled / open())) : "—"}
                  unit={summary() && open() ? "%" : undefined}
                  detail={summary() ? `${fmtCount(summary()!.handled)} of ${fmtCount(open())} open` : undefined}
                />
                <Stat label="Running" value={fmtCount(summary()?.running)} detail={summary() ? `${fmtCount(summary()!.queued)} queued` : undefined} />
                <Stat
                  label="Failed · 24h"
                  value={fmtCount(summary()?.failed_24h)}
                  delta={summary()?.failed_24h ? "failing" : undefined}
                  tone="red"
                  detail={summary() ? `${fmtCount(summary()!.done_24h)} done` : undefined}
                />
              </StatGroup>
            </Pane>

            <TabStrip label="Repository views" items={tabs()} value={tab()} onChange={setTab} onHeight={setDock} />

            <Switch>
              <Match when={tab() === "items"}>
                <ItemsTab repo={repo()} now={now()} />
              </Match>
              <Match when={tab() === "queue"}>
                <QueueTab repo={repo()} />
              </Match>
              <Match when={tab() === "backlog"}>
                <Pane code="BKL" title="Backlog sweep">
                  <BacklogSweep repo={repo()} onQueued={() => void detail.refresh()} />
                </Pane>
              </Match>
              <Match when={tab() === "notes"}>
                <NotesTab
                  repo={repo()}
                  config={detail.data() ? asProfile(detail.data()!.profile)?.notes : undefined}
                  manifest={detail.data()?.manifest_path ?? null}
                  now={now()}
                />
              </Match>
              <Match when={tab() === "releases"}>
                <ReleasesTab repo={repo()} enabled={summary()?.release_enabled} manifest={detail.data()?.manifest_path ?? null} now={now()} />
              </Match>
              <Match when={tab() === "config"}>
                <ConfigTab detail={detail.data()} error={detail.error()?.detail} onRetry={() => void detail.refresh()} />
              </Match>
            </Switch>
          </Wall>
        </div>
      </Match>
    </Switch>
  );
}
