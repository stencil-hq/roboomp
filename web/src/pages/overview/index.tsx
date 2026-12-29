// Overview: what roboomp is doing right now. A sign with the running count,
// the day's vitals, the running runs with a live one-line trace tail, recent
// failures (with retry), lane occupancy, 24h throughput and a per-repo
// summary. Everything comes from the shared overview poll.

import {
  Badge,
  Button,
  EmptyState,
  Icon,
  type IconName,
  LinkButton,
  Masthead,
  Pane,
  Placard,
  Progress,
  Sparkline,
  StackedAreaChart,
  Stat,
  StatGroup,
  StatusDot,
  Table,
  Td,
  Th,
  Wall,
} from "@stencil-hq/ui";
import { createMemo, createSignal, For, Index, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import {
  elapsedSeconds,
  fmtCount,
  fmtDuration,
  fmtHour,
  fmtPercent,
  fmtRelative,
  fmtTimestamp,
  firstLine,
  repoPath,
  runPath,
  shortModel,
  wholeAxisTop,
} from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { LaneInfo, OverviewResponse, RepoSummary, RunSummary, TraceEntry } from "../../api/types";
import { followRow, KindBadge, Loading, RunKey, RunTitleCell, tile, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import "./overview.css";

export default function OverviewPage() {
  const app = useApp();
  const now = createNow(1000);
  const data = app.overview.data;
  useTitle(() => "Overview");

  return (
    <Wall>
      <Masthead
        cols={5}
        rows={4}
        eyebrow="Dispatcher"
        title="Overview"
        lede="What the dispatcher is running, what is waiting, and how the last day went."
        actions={
          <>
            <Show when={app.canMutate()}>
              <Button variant="primary" icon="sparkle" onClick={() => app.openTriage()}>
                Triage issue
              </Button>
            </Show>
            <LinkButton href="/queue" icon="layers">
              Open queue
            </LinkButton>
          </>
        }
      />
      <RunningSign data={data()} />
      <Vitals data={data()} />
      <Show
        when={data() || !app.overview.error()}
        fallback={
          <Pane code="ERR" title="Dispatcher">
            <Unreachable what="the overview" detail={app.overview.error()?.detail} onRetry={() => void app.overview.refresh()} />
          </Pane>
        }
      >
        <RunningNow runs={data()?.running ?? []} loaded={data() !== undefined} now={now()} />
        <RecentFailures runs={data()?.recent_failures ?? []} loaded={data() !== undefined} now={now()} />
        <Lanes lanes={data()?.lanes ?? []} loaded={data() !== undefined} />
        <Throughput data={data()} />
        <Repositories repos={data()?.repos ?? []} loaded={data() !== undefined} now={now()} />
      </Show>
    </Wall>
  );
}

// ─── The sign: how many runs are live, and how full the lanes are ───

function RunningSign(props: { data: OverviewResponse | undefined }) {
  const capacity = () => (props.data?.lanes ?? []).reduce((sum, lane) => sum + lane.capacity, 0);
  const busy = () => (props.data?.lanes ?? []).reduce((sum, lane) => sum + lane.running, 0);
  const running = () => props.data?.counts.running ?? 0;
  // Triage and PR reviews run in light slots, which take no lane capacity.
  const light = () => Math.max(0, running() - busy());
  return (
    <div style={tile({ cols: 3, rows: 4 })}>
      <Placard
        label="Running"
        numeral={props.data ? String(running()).padStart(2, "0") : "--"}
        index={capacity() ? { at: busy(), of: capacity() } : undefined}
        foot={
          <span class="stencil">
            {!props.data
              ? "Reading the dispatcher"
              : capacity()
                ? `Lane slots busy${light() ? ` · ${light()} light` : ""}`
                : "No lanes configured"}
          </span>
        }
      />
    </div>
  );
}

// ─── Vitals: what waits, and how the last 24 hours went ───

function Vitals(props: { data: OverviewResponse | undefined }) {
  const counts = () => props.data?.counts;
  const waiting = () => {
    const lanes = (props.data?.lanes ?? []).filter((lane) => lane.queued > 0);
    return lanes.length ? lanes.map((lane) => `${lane.name} ${lane.queued}`).join(" · ") : "nothing waiting";
  };
  const finished = () => (counts()?.done_24h ?? 0) + (counts()?.failed_24h ?? 0);
  const deliveries = () => finished() + (counts()?.skipped_24h ?? 0);
  const done = createMemo(() => (props.data?.throughput ?? []).map((bucket) => bucket.done));
  const failed = createMemo(() => (props.data?.throughput ?? []).map((bucket) => bucket.failed));
  return (
    <Pane class="ov-vitals" cols={8} rows={4} bleed>
      <StatGroup aria-label="Dispatcher totals">
        <Stat label="Queued" value={fmtCount(counts()?.queued)} detail={props.data ? waiting() : undefined} />
        <Stat
          label="Skipped · 24h"
          value={fmtCount(counts()?.skipped_24h)}
          detail={props.data ? (deliveries() ? `${fmtPercent((counts()?.skipped_24h ?? 0) / deliveries())}% of ${fmtCount(deliveries())} deliveries` : "no deliveries") : undefined}
        />
        <Stat
          label="Done · 24h"
          value={fmtCount(counts()?.done_24h)}
          trend={
            <Show when={done().length}>
              <Sparkline data={done()} label="Done per hour, last 24 hours" />
            </Show>
          }
        />
        <Stat
          label="Failed · 24h"
          value={fmtCount(counts()?.failed_24h)}
          delta={finished() ? `${fmtPercent((counts()?.failed_24h ?? 0) / finished())}% of finished` : undefined}
          tone={counts()?.failed_24h ? "red" : "neutral"}
          trend={
            <Show when={failed().length}>
              <Sparkline data={failed()} tone="red" label="Failed per hour, last 24 hours" />
            </Show>
          }
        />
      </StatGroup>
    </Pane>
  );
}

// ─── Running now ───

function RunningNow(props: { runs: RunSummary[]; loaded: boolean; now: number }) {
  // Poll results are fresh objects every 3s; key rows by delivery id so each
  // row (and its trace-tail poll) survives refreshes.
  const ids = () => props.runs.map((run) => run.delivery_id);
  const byId = createMemo(() => new Map(props.runs.map((run) => [run.delivery_id, run])));
  return (
    <Pane
      code="RUN-01"
      title="Running now"
      bleed
      tools={
        <>
          <Show when={props.runs.length}>
            <Badge tone="purple" dot>
              {props.runs.length} live
            </Badge>
          </Show>
          <LinkButton href="/runs?state=running" variant="ghost" size="sm" trailingIcon="arrow-right">
            All runs
          </LinkButton>
        </>
      }
    >
      <Show
        when={props.runs.length}
        fallback={
          <Show when={props.loaded} fallback={<Loading />}>
            <EmptyState icon="cpu" title="All lanes idle">
              New webhooks are claimed within a second of arriving.
            </EmptyState>
          </Show>
        }
      >
        <Table class="ov-runs" aria-label="Running runs">
          <thead>
            <tr>
              <Th class="console-col-key">Target</Th>
              <Th>Title · last trace entry</Th>
              <Th class="console-narrow">Kind</Th>
              <Th class="console-wide">Model</Th>
              <Th num>Elapsed</Th>
            </tr>
          </thead>
          <tbody>
            <For each={ids()}>{(id) => <RunningRow run={byId().get(id)!} now={props.now} />}</For>
          </tbody>
        </Table>
      </Show>
    </Pane>
  );
}

const TAIL_ICON: Record<TraceEntry["kind"], IconName> = {
  prompt: "message",
  assistant: "sparkle",
  thinking: "more",
  tool_call: "wrench",
  tool_result: "check",
  model_change: "cpu",
  note: "info",
  error: "alert",
};

function tailText(entry: TraceEntry): string {
  if (entry.kind === "tool_call" && entry.tool) {
    const args = typeof entry.tool.args === "object" && entry.tool.args !== null ? JSON.stringify(entry.tool.args) : String(entry.tool.args ?? "");
    return `${entry.tool.name} ${firstLine(args, 160)}`;
  }
  if (entry.kind === "model_change") return `model → ${entry.model ?? "?"}`;
  const text = firstLine(entry.text, 200);
  if (entry.kind === "thinking") return text ? `thinking · ${text}` : "thinking…";
  if (entry.kind === "tool_result") return `${entry.result?.is_error ? "error" : "result"} · ${text}`;
  return text || entry.kind;
}

function RunningRow(props: { run: RunSummary; now: number }) {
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
  const faulted = () => last()?.kind === "error" || last()?.result?.is_error === true;
  return (
    <tr class="console-row-link" onClick={followRow}>
      <Td class="ov-key console-col-key">
        <StatusDot tone="purple" />
        <RunKey run={props.run} />
      </Td>
      <RunTitleCell run={props.run}>
        <a
          class="ov-tail mono"
          classList={{ "is-fault": faulted() }}
          href={runPath(props.run.delivery_id)}
          aria-label={`Open live trace of ${props.run.issue_key ?? props.run.delivery_id}`}
        >
          <Show when={last()} fallback="waiting for the first trace entry…">
            {(entry) => (
              <>
                <Icon name={entry().result?.is_error ? "alert" : TAIL_ICON[entry().kind]} size={12} aria-hidden="true" />
                <span>{tailText(entry())}</span>
              </>
            )}
          </Show>
        </a>
      </RunTitleCell>
      <Td class="console-narrow">
        <KindBadge kind={props.run.kind} />
      </Td>
      <Td mono class="console-wide console-clip console-quiet" title={props.run.model ?? undefined}>
        {shortModel(props.run.model)}
      </Td>
      <Td num title={`Started ${fmtTimestamp(props.run.started_at)} UTC`}>
        {fmtDuration(elapsedSeconds(props.run.started_at, props.now) ?? props.run.duration_seconds)}
      </Td>
    </tr>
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
    <Pane
      code="ERR-01"
      title="Recent failures"
      bleed
      tools={
        <>
          <Show when={props.runs.length}>
            <Badge tone="red" dot>
              {props.runs.length} open
            </Badge>
          </Show>
          <LinkButton href="/runs?state=failed" variant="ghost" size="sm" trailingIcon="arrow-right">
            All failures
          </LinkButton>
        </>
      }
      foot="Failed in the last 24h on issues that are still open"
    >
      <Show
        when={props.runs.length}
        fallback={
          <Show when={props.loaded} fallback={<Loading />}>
            <EmptyState icon="check-circle" title="No recent failures">
              Nothing failed in the last 24 hours.
            </EmptyState>
          </Show>
        }
      >
        <Table class="ov-runs" aria-label="Recent failures">
          <thead>
            <tr>
              <Th class="console-col-key">Target</Th>
              <Th>Title · error</Th>
              <Th class="console-narrow">Kind</Th>
              <Th num class="console-narrow">
                Tries
              </Th>
              <Th num>Failed</Th>
              <Show when={app.canMutate()}>
                <Th>
                  <span class="sr-only">Actions</span>
                </Th>
              </Show>
            </tr>
          </thead>
          <tbody>
            <Index each={props.runs}>
              {(run) => (
                <tr class="console-row-link" onClick={followRow}>
                  <Td class="ov-key console-col-key">
                    <StatusDot tone="red" />
                    <RunKey run={run()} />
                  </Td>
                  <RunTitleCell run={run()}>
                    <span class="console-fault" title={run().error_summary ?? undefined}>
                      {run().error_summary ?? "no error recorded"}
                    </span>
                  </RunTitleCell>
                  <Td class="console-narrow">
                    <KindBadge kind={run().kind} />
                  </Td>
                  <Td num class="console-narrow">
                    {run().attempts}
                  </Td>
                  <Td num title={`${fmtTimestamp(run().finished_at ?? run().received_at)} UTC`}>
                    {fmtRelative(run().finished_at ?? run().received_at, props.now)}
                  </Td>
                  <Show when={app.canMutate()}>
                    <Td class="console-cell-keys">
                      <Button size="sm" icon="refresh" busy={retrying() === run().delivery_id} onClick={() => void retry(run())}>
                        Retry
                      </Button>
                    </Td>
                  </Show>
                </tr>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Pane>
  );
}

// ─── Lanes ───

function Lanes(props: { lanes: LaneInfo[]; loaded: boolean }) {
  return (
    <Pane
      code="LNE-01"
      title="Lanes"
      cols={6}
      bleed
      tools={
        <LinkButton href="/queue" variant="ghost" size="sm" trailingIcon="arrow-right">
          Queue
        </LinkButton>
      }
      foot="One lane per manifest · capacity = max concurrency"
    >
      <Show
        when={props.lanes.length}
        fallback={
          <Show when={props.loaded} fallback={<Loading lines={3} />}>
            <EmptyState title="No lanes configured" />
          </Show>
        }
      >
        <ul class="ov-lanes">
          <For each={props.lanes}>
            {(lane) => (
              <li class="ov-lane">
                <div class="ov-lane-head">
                  <span class="ov-lane-name mono">{lane.name}</span>
                  <span class="ov-lane-count mono">
                    <b>{lane.running}</b>/{lane.capacity} running
                  </span>
                  <Badge tone={lane.queued ? "blue" : "neutral"} mono>
                    {lane.queued} queued
                  </Badge>
                </div>
                <Progress
                  value={lane.running}
                  max={lane.capacity}
                  ticks={lane.capacity}
                  tone="purple"
                  label={`Lane ${lane.name}: ${lane.running} of ${lane.capacity} slots busy`}
                />
                <div class="ov-lane-repos">{lane.repos.join(", ") || "no repos"}</div>
              </li>
            )}
          </For>
        </ul>
      </Show>
    </Pane>
  );
}

// ─── Throughput ───

function Throughput(props: { data: OverviewResponse | undefined }) {
  const buckets = () => props.data?.throughput ?? [];
  const total = (key: "done" | "failed") => buckets().reduce((sum, bucket) => sum + bucket[key], 0);
  // Runs come whole: the axis top is chosen so that every rule is a whole count.
  const top = () => wholeAxisTop(Math.max(0, ...buckets().map((bucket) => bucket.done + bucket.failed)));
  return (
    <Pane
      code="THR-01"
      title="Throughput"
      cols={10}
      tools={<span class="stencil">Finished per hour · 24h · UTC</span>}
      foot={props.data ? `${fmtCount(total("done"))} done · ${fmtCount(total("failed"))} failed` : undefined}
    >
      <Show
        when={buckets().length}
        fallback={
          <Show when={props.data} fallback={<Loading lines={5} />}>
            <EmptyState icon="chart" title="No finished runs in the last 24h" />
          </Show>
        }
      >
        <StackedAreaChart
          label="Done and failed runs per hour over the last 24 hours"
          height={200}
          legend
          yMax={top()}
          series={[
            { name: "Done", tone: "blue", data: buckets().map((bucket) => bucket.done) },
            { name: "Failed", tone: "red", data: buckets().map((bucket) => bucket.failed) },
          ]}
          xLabels={buckets().map((bucket) => fmtHour(bucket.hour))}
        />
      </Show>
    </Pane>
  );
}

// ─── Repositories ───

function Repositories(props: { repos: RepoSummary[]; loaded: boolean; now: number }) {
  return (
    <Pane
      code="REP-01"
      title="Repositories"
      bleed
      tools={
        <LinkButton href="/repos" variant="ghost" size="sm" trailingIcon="arrow-right">
          Details
        </LinkButton>
      }
    >
      <Show
        when={props.repos.length}
        fallback={
          <Show when={props.loaded} fallback={<Loading lines={3} />}>
            <EmptyState icon="branch" title="No repositories served" />
          </Show>
        }
      >
        <Table aria-label="Repositories">
          <thead>
            <tr>
              <Th>Repository</Th>
              <Th>Lane</Th>
              <Th num>Open issues</Th>
              <Th num>Open PRs</Th>
              <Th>Handled</Th>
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
                <tr class="console-row-link" onClick={followRow}>
                  <Td primary mono>
                    <a class="console-ref" href={repoPath(repo().repo)}>
                      {repo().repo}
                    </a>
                  </Td>
                  <Td mono>{repo().lane ?? "—"}</Td>
                  <Td num>{fmtCount(repo().open_issues)}</Td>
                  <Td num>{fmtCount(repo().open_prs)}</Td>
                  <Td class="ov-handled">
                    <Progress
                      value={repo().handled}
                      max={Math.max(1, repo().open_issues + repo().open_prs)}
                      label={`${repo().handled} of ${repo().open_issues + repo().open_prs} open items handled`}
                    />
                    <span class="mono">{fmtCount(repo().handled)}</span>
                  </Td>
                  <Td num class={repo().running > 0 ? "ov-num-live" : undefined}>
                    {repo().running}
                  </Td>
                  <Td num>{repo().queued}</Td>
                  <Td num>{fmtCount(repo().done_24h)}</Td>
                  <Td num class={repo().failed_24h > 0 ? "ov-num-fault" : undefined}>
                    {fmtCount(repo().failed_24h)}
                  </Td>
                  <Td num>{fmtRelative(repo().last_activity_at, props.now)}</Td>
                  <Td>
                    <span class="ov-features">
                      <Show when={repo().pr_review_enabled}>
                        <Badge>PR review</Badge>
                      </Show>
                      <Show when={repo().release_enabled}>
                        <Badge>Releases</Badge>
                      </Show>
                      <Show when={!repo().pr_review_enabled && !repo().release_enabled}>—</Show>
                    </span>
                  </Td>
                </tr>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Pane>
  );
}
