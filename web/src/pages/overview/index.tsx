// Overview: what robomp is doing right now. Stats, running runs with a live
// one-line trace tail, 24h throughput, lane occupancy, recent failures (with
// retry) and a per-repo summary. Everything comes from the shared overview poll.

import { createMemo, createSignal, For, Index, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import {
  elapsedSeconds,
  fmtCount,
  fmtDuration,
  fmtHour,
  fmtPercent,
  fmtRelative,
  firstLine,
  repoPath,
  runPath,
} from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { LaneInfo, RepoSummary, RunSummary, TraceEntry } from "../../api/types";
import { KindBadge, PageHeader, RunTarget, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Hero,
  Icon,
  type IconName,
  Sparkline,
  StackedBarChart,
  Stat,
  StatGroup,
  StatusDot,
  Table,
  Td,
  Th,
  Tr,
} from "../../ui";
import "./overview.css";

export default function OverviewPage() {
  const app = useApp();
  const now = createNow(1000);
  const data = () => app.overview.data();
  useTitle(() => "Overview");

  const capacity = createMemo(() => (data()?.lanes ?? []).reduce((sum, lane) => sum + lane.capacity, 0));
  const busy = createMemo(() => (data()?.lanes ?? []).reduce((sum, lane) => sum + lane.running, 0));
  const doneSeries = createMemo(() => (data()?.throughput ?? []).map((b) => b.done));
  const failedSeries = createMemo(() => (data()?.throughput ?? []).map((b) => b.failed));

  return (
    <>
      <Hero>
        <div class="rb-page-hero">
          <PageHeader
            crumb="overview"
            title="Overview"
            actions={
              <>
                <Button href="/queue" icon={<Icon name="queue" size={14} />}>
                  Open queue
                </Button>
                <Show when={app.canMutate()}>
                  <Button variant="primary" icon={<Icon name="sparkle" size={14} />} onClick={() => app.openTriage()}>
                    Triage issue
                  </Button>
                </Show>
              </>
            }
          >
            Live view of the dispatcher: what is running, what is waiting and how the last day went.
          </PageHeader>
          <StatGroup class="rb-rise rb-stagger-2" aria-label="Dispatcher totals">
            <Stat
              label={
                <>
                  <StatusDot tone={(data()?.counts.running ?? 0) > 0 ? "live" : "idle"} />
                  Running
                </>
              }
              value={fmtCount(data()?.counts.running)}
              unit={capacity() ? `/ ${capacity()}` : undefined}
              delta={data() ? `${busy()} of ${capacity()} slots busy` : undefined}
            />
            <Stat label="Queued" value={fmtCount(data()?.counts.queued)} delta={data() ? queuedDelta(data()!.lanes) : undefined} />
            <Stat
              label="Done 24h"
              value={fmtCount(data()?.counts.done_24h)}
              delta={data() ? `${fmtCount(data()!.counts.skipped_24h)} skipped` : undefined}
              trend={
                <Show when={doneSeries().length}>
                  <Sparkline data={doneSeries()} label="Done per hour, last 24 hours" />
                </Show>
              }
            />
            <Stat
              label="Failed 24h"
              value={fmtCount(data()?.counts.failed_24h)}
              delta={data() ? failureRate(data()!.counts.done_24h, data()!.counts.failed_24h) : undefined}
              trend={
                <Show when={failedSeries().length}>
                  <Sparkline data={failedSeries()} tone="danger" label="Failed per hour, last 24 hours" />
                </Show>
              }
            />
            <Stat
              label="Lane utilization"
              value={capacity() ? fmtPercent(busy() / capacity()) : "—"}
              unit={capacity() ? "%" : undefined}
              delta={data() ? `${data()!.lanes.length} lane${data()!.lanes.length === 1 ? "" : "s"}` : undefined}
            />
          </StatGroup>
        </div>
      </Hero>

      <div class="rb-page">
        <div class="rb-grid-main">
          <RunningNow runs={data()?.running ?? []} loaded={data() !== undefined} now={now()} />
          <div class="rb-stack">
            <Card flush class="rb-rise rb-stagger-4">
              <CardHeader title="Throughput" sub="Finished runs per hour, last 24h (UTC)" />
              <div class="ov-chart">
              <Show when={data()?.throughput.length} fallback={<div class="ov-chart-empty rb-muted">{data() ? "No finished runs in the last 24h" : "Loading…"}</div>}>
                <StackedBarChart
                  label="Done and failed runs per hour over the last 24 hours"
                  legend
                  height={150}
                  labelEvery={6}
                  series={[
                    { name: "Done", tone: "cyan" },
                    { name: "Failed", tone: "danger" },
                  ]}
                  data={(data()?.throughput ?? []).map((b) => ({ label: fmtHour(b.hour), values: [b.done, b.failed] }))}
                  tip={(d) => `${d.label} UTC\ndone   ${d.values[0]}\nfailed ${d.values[1]}`}
                />
              </Show>
              </div>
            </Card>
            <LanesCard lanes={data()?.lanes ?? []} loaded={data() !== undefined} />
          </div>
        </div>

        <RecentFailures runs={data()?.recent_failures ?? []} loaded={data() !== undefined} now={now()} />

        <ReposCard repos={data()?.repos ?? []} loaded={data() !== undefined} now={now()} />
      </div>
    </>
  );
}

function queuedDelta(lanes: LaneInfo[]): string {
  const busy = lanes.filter((lane) => lane.queued > 0);
  if (busy.length === 0) return "nothing waiting";
  return busy.map((lane) => `${lane.name} ${lane.queued}`).join(" · ");
}

function failureRate(done: number, failed: number): string {
  const total = done + failed;
  return total ? `${fmtPercent(failed / total)}% of finished` : "no finished runs";
}

// ─── Running now ───

function RunningNow(props: { runs: RunSummary[]; loaded: boolean; now: number }) {
  // Poll results are fresh objects every 3s; key rows by delivery id so each
  // row (and its trace-tail poll) survives refreshes.
  const ids = () => props.runs.map((run) => run.delivery_id);
  const byId = createMemo(() => new Map(props.runs.map((run) => [run.delivery_id, run])));
  return (
    <Card flush class="rb-rise rb-stagger-3">
      <CardHeader
        title={
          <>
            Running now
            <Show when={props.runs.length}>
              <Badge tone="live">{props.runs.length} live</Badge>
            </Show>
          </>
        }
        actions={
          <Button href="/runs?state=running" variant="ghost" size="sm">
            All runs
          </Button>
        }
      />
      <Show
        when={props.runs.length}
        fallback={
          <EmptyState compact icon="cpu" title={props.loaded ? "All lanes idle" : "Loading…"}>
            <Show when={props.loaded}>New webhooks are claimed within a second of arriving.</Show>
          </EmptyState>
        }
      >
        <ul class="ov-running" aria-label="Running runs">
          <For each={ids()}>{(id, i) => <RunningItem run={byId().get(id)!} now={props.now} index={i()} />}</For>
        </ul>
      </Show>
    </Card>
  );
}

const TAIL_ICON: Record<TraceEntry["kind"], IconName> = {
  prompt: "message",
  assistant: "sparkle",
  thinking: "brain",
  tool_call: "wrench",
  tool_result: "check",
  model_change: "cpu",
  note: "info",
  error: "alert",
};

function tailText(entry: TraceEntry): string {
  if (entry.kind === "tool_call" && entry.tool) {
    const args = typeof entry.tool.args === "object" && entry.tool.args !== null ? JSON.stringify(entry.tool.args) : String(entry.tool.args ?? "");
    return `${entry.tool.name} ${firstLine(args, 120)}`;
  }
  if (entry.kind === "model_change") return `model → ${entry.model ?? "?"}`;
  const text = firstLine(entry.text, 200);
  if (entry.kind === "thinking") return text ? `thinking · ${text}` : "thinking…";
  if (entry.kind === "tool_result") return `${entry.result?.is_error ? "error" : "result"} · ${text}`;
  return text || entry.kind;
}

function RunningItem(props: { run: RunSummary; now: number; index: number }) {
  // One-line live tail: last entry first (tail=1), then only newer entries.
  let cursor: string | null = null;
  const [last, setLast] = createSignal<TraceEntry | null>(null);
  createPoll(
    async (signal) => {
      const res = await api.trace(props.run.delivery_id, cursor ? { cursor, limit: 200 } : { tail: 1 }, { signal, silent: true });
      const newest = res.entries[res.entries.length - 1];
      if (newest) setLast(newest);
      cursor = res.next_cursor ?? cursor;
      return res;
    },
    3000,
    { background: true, name: "Trace tail" },
  );
  const elapsed = () => elapsedSeconds(props.run.started_at, props.now) ?? props.run.duration_seconds;
  return (
    <li class="ov-run rb-rise" style={{ "--i": props.index + 4 }}>
      <StatusDot tone="live" class="ov-run-dot" />
      <div class="ov-run-main">
        <div class="ov-run-head">
          <RunTarget run={props.run} />
        </div>
        <a class="ov-run-tail" href={runPath(props.run.delivery_id)} aria-label={`Open live trace of ${props.run.issue_key ?? props.run.delivery_id}`}>
          <Show when={last()} fallback={<span class="rb-muted">waiting for the first trace entry…</span>}>
            {(entry) => (
              <>
                <Icon name={entry().result?.is_error ? "alert" : TAIL_ICON[entry().kind]} size={12} />
                <span class="rb-truncate" classList={{ "ov-run-tail--error": entry().kind === "error" || entry().result?.is_error === true }}>
                  {tailText(entry())}
                </span>
              </>
            )}
          </Show>
        </a>
      </div>
      <div class="ov-run-meta">
        <KindBadge kind={props.run.kind} />
        <Show when={props.run.model}>
          <span class="ov-run-model rb-mono" title={props.run.model ?? undefined}>
            {props.run.model}
          </span>
        </Show>
        <span class="ov-run-elapsed rb-mono" title="Elapsed">
          {fmtDuration(elapsed())}
        </span>
      </div>
    </li>
  );
}

// ─── Lanes ───

function LanesCard(props: { lanes: LaneInfo[]; loaded: boolean }) {
  return (
    <Card flush class="rb-rise rb-stagger-5">
      <CardHeader title="Lanes" sub="One lane per manifest; capacity = max concurrency" />
      <Show when={props.lanes.length} fallback={<EmptyState compact title={props.loaded ? "No lanes configured" : "Loading…"} />}>
        <ul class="ov-lanes">
          <For each={props.lanes}>
            {(lane) => (
              <li class="ov-lane">
                <div class="ov-lane-head">
                  <span class="rb-mono ov-lane-name">{lane.name}</span>
                  <span class="rb-muted rb-mono">
                    {lane.running}/{lane.capacity} running · {lane.queued} queued
                  </span>
                </div>
                <div class="ov-slots" role="img" aria-label={`${lane.running} of ${lane.capacity} slots busy`}>
                  <Index each={Array.from({ length: lane.capacity })}>
                    {(_, i) => <i class="ov-slot" classList={{ "ov-slot--busy": i < lane.running }} />}
                  </Index>
                  <Show when={lane.running > lane.capacity}>
                    <span class="rb-muted rb-mono">+{lane.running - lane.capacity}</span>
                  </Show>
                </div>
                <div class="ov-lane-repos rb-muted">{lane.repos.join(", ") || "no repos"}</div>
              </li>
            )}
          </For>
        </ul>
      </Show>
    </Card>
  );
}

// ─── Recent failures ───

function RecentFailures(props: { runs: RunSummary[]; loaded: boolean; now: number }) {
  const app = useApp();
  const [retrying, setRetrying] = createSignal<string | null>(null);
  const retry = async (run: RunSummary) => {
    setRetrying(run.delivery_id);
    const result = await runAction(() => api.retry(run.delivery_id), `Requeued ${run.issue_key ?? run.delivery_id}`);
    setRetrying(null);
    if (result) void app.overview.refresh();
  };
  return (
    <Card flush class="rb-rise rb-stagger-6">
      <CardHeader
        title="Recent failures"
        sub="Failed in the last 24h on issues that are still open"
        actions={
          <Button href="/runs?state=failed" variant="ghost" size="sm">
            All failures
          </Button>
        }
      />
      <Show
        when={props.runs.length}
        fallback={
          <EmptyState compact icon="check-circle" title={props.loaded ? "No recent failures" : "Loading…"}>
            <Show when={props.loaded}>Nothing failed in the last 24 hours.</Show>
          </EmptyState>
        }
      >
        <Table>
          <thead>
            <tr>
              <Th>Target</Th>
              <Th>Kind</Th>
              <Th>Error</Th>
              <Th num>Attempts</Th>
              <Th num>Failed</Th>
              <Th>
                <span class="rb-sr-only">Actions</span>
              </Th>
            </tr>
          </thead>
          <tbody>
            <Index each={props.runs}>
              {(run) => (
                <Tr linked>
                  <Td class="ov-cell-target">
                    <RunTarget run={run()} />
                  </Td>
                  <Td>
                    <KindBadge kind={run().kind} />
                  </Td>
                  <Td class="ov-cell-error">
                    <span class="ov-error rb-mono" title={run().error_summary ?? undefined}>
                      {run().error_summary ?? "—"}
                    </span>
                  </Td>
                  <Td num>{run().attempts}</Td>
                  <Td num>{fmtRelative(run().finished_at ?? run().received_at, props.now)}</Td>
                  <Td class="rb-num">
                    <Show when={app.canMutate()}>
                      <Button size="sm" busy={retrying() === run().delivery_id} icon={<Icon name="refresh" size={14} />} onClick={() => void retry(run())}>
                        Retry
                      </Button>
                    </Show>
                  </Td>
                </Tr>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Card>
  );
}

// ─── Repositories ───

function ReposCard(props: { repos: RepoSummary[]; loaded: boolean; now: number }) {
  return (
    <Card flush class="rb-rise rb-stagger-7">
      <CardHeader
        title="Repositories"
        actions={
          <Button href="/repos" variant="ghost" size="sm">
            Details
          </Button>
        }
      />
      <Show when={props.repos.length} fallback={<EmptyState compact icon="repo" title={props.loaded ? "No repositories served" : "Loading…"} />}>
        <Table>
          <thead>
            <tr>
              <Th>Repository</Th>
              <Th>Lane</Th>
              <Th num>Open issues</Th>
              <Th num>Open PRs</Th>
              <Th num>Handled</Th>
              <Th num>Running</Th>
              <Th num>Queued</Th>
              <Th num>Done 24h</Th>
              <Th num>Failed 24h</Th>
              <Th num>Last activity</Th>
              <Th>Features</Th>
            </tr>
          </thead>
          <tbody>
            <Index each={props.repos}>
              {(repo) => (
                <Tr linked>
                  <Td primary>
                    <a class="rb-mono" href={repoPath(repo().repo)}>
                      {repo().repo}
                    </a>
                  </Td>
                  <Td mono>{repo().lane ?? "—"}</Td>
                  <Td num>{fmtCount(repo().open_issues)}</Td>
                  <Td num>{fmtCount(repo().open_prs)}</Td>
                  <Td num>
                    <span class="ov-handled">
                      {fmtCount(repo().handled)}
                      <i class="rb-bar-cell" style={{ "--rb-bar": share(repo().handled, repo().open_issues + repo().open_prs) }} />
                    </span>
                  </Td>
                  <Td num>
                    <span classList={{ "ov-live-num": repo().running > 0 }}>{repo().running}</span>
                  </Td>
                  <Td num>{repo().queued}</Td>
                  <Td num>{fmtCount(repo().done_24h)}</Td>
                  <Td num>
                    <span classList={{ "ov-fail-num": repo().failed_24h > 0 }}>{fmtCount(repo().failed_24h)}</span>
                  </Td>
                  <Td num>{fmtRelative(repo().last_activity_at, props.now)}</Td>
                  <Td>
                    <span class="rb-row">
                      <Show when={repo().pr_review_enabled}>
                        <Badge>PR review</Badge>
                      </Show>
                      <Show when={repo().release_enabled}>
                        <Badge>Releases</Badge>
                      </Show>
                      <Show when={!repo().pr_review_enabled && !repo().release_enabled}>
                        <span class="rb-muted">—</span>
                      </Show>
                    </span>
                  </Td>
                </Tr>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Card>
  );
}

function share(part: number, total: number): number {
  return total > 0 ? Math.min(1, part / total) : 0;
}
