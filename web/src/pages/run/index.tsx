// Run detail: header with state and actions, a metadata grid, and tabs on a
// sticky bar (`?tab=`): live Trace, host Tool audit, webhook Payload, the
// Error traceback (only when there is one) and History (other runs of the
// same issue).

import { useParams, useSearchParams } from "@solidjs/router";
import { createMemo, createSignal, Index, type JSX, Match, Show, Switch } from "solid-js";
import { api, runAction } from "../../api/client";
import {
  elapsedSeconds,
  firstLine,
  fmtClock,
  fmtDuration,
  fmtRelative,
  fmtTimestamp,
  isActive,
  kindLabel,
  runPath,
  runTarget,
  shortId,
} from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { RunDetailResponse, RunSummary, ToolCall, ToolsResponse } from "../../api/types";
import { createConfirm } from "../../app/confirm";
import { PageHeader, RunStateBadge, RunStateLine, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Callout, Card, CodeBlock, CopyButton, EmptyState, Icon, IconButton, Table, Tabs, Td, Th, Tr } from "../../ui";
import { TraceTimeline } from "./Timeline";
import { prettyJson, summarizeArgs } from "./trace";
import "./run.css";

type TabId = "trace" | "tools" | "payload" | "error" | "history";
const TAB_IDS: TabId[] = ["trace", "tools", "payload", "error", "history"];

export default function RunPage() {
  const app = useApp();
  const params = useParams<{ delivery: string }>();
  const [search, setSearch] = useSearchParams();
  const now = createNow(1000);
  const confirm = createConfirm();
  const id = () => params.delivery;

  // Terminal runs don't change: after the first load the poll only refetches
  // when forced (stream state change, mutation) or while the run is active.
  let cache: RunDetailResponse | undefined;
  let force = false;
  const detail = createPoll(
    async (signal) => {
      if (cache && cache.run.delivery_id === id() && !force && !isActive(cache.run.state)) return cache;
      force = false;
      cache = await api.run(id(), { signal, silent: true });
      return cache;
    },
    4000,
    { key: id, name: "Run" },
  );
  const refresh = () => {
    force = true;
    return detail.refresh();
  };
  const data = () => detail.data();
  const run = () => data()?.run;
  useTitle(() => (run() ? `${runTarget(run()!)} · run` : "Run"));

  const tabs = createMemo(() => {
    const d = data();
    const items: { id: TabId; label: string; count?: number | null }[] = [
      { id: "trace", label: "Trace" },
      { id: "tools", label: "Tool audit" },
      { id: "payload", label: "Payload" },
    ];
    if (d?.last_error) items.push({ id: "error", label: "Error" });
    items.push({ id: "history", label: "History", count: d ? d.related.length : null });
    return items;
  });
  const tab = (): TabId => {
    const raw = typeof search.tab === "string" ? (search.tab as TabId) : "trace";
    if (!TAB_IDS.includes(raw)) return "trace";
    if (raw === "error" && data() && !data()!.last_error) return "trace";
    return raw;
  };
  const setTab = (next: TabId) => setSearch({ tab: next === "trace" ? undefined : next }, { replace: true });

  // ─── Actions ───
  const [busy, setBusy] = createSignal<"retry" | "cancel" | null>(null);
  const retry = async () => {
    const r = run();
    if (!r) return;
    const ok = await confirm.ask({
      eyebrow: "Retry",
      title: `Requeue ${runTarget(r)}?`,
      body: <p class="rd-confirm">A new attempt joins the back of the {r.lane ?? "lane"} queue with the same payload. Attempt {r.attempts + 1}.</p>,
      confirm: "Requeue",
      tone: "primary",
    });
    if (!ok) return;
    setBusy("retry");
    const result = await runAction(() => api.retry(r.delivery_id), `Requeued ${runTarget(r)}`);
    setBusy(null);
    if (result) await refresh();
  };
  const cancel = async () => {
    const r = run();
    if (!r) return;
    const running = r.state === "running";
    const ok = await confirm.ask({
      eyebrow: running ? "Running" : "Queued",
      title: running ? `Cancel ${runTarget(r)}?` : `Drop ${runTarget(r)} from the queue?`,
      body: running ? (
        <p class="rd-confirm">The worker stops at its next checkpoint and the run ends as failed (cancelled).</p>
      ) : (
        <p class="rd-confirm">The run is marked skipped ("cancelled by operator") and never claimed.</p>
      ),
      confirm: running ? "Cancel run" : "Drop from queue",
    });
    if (!ok) return;
    setBusy("cancel");
    const result = await runAction(() => api.cancel(r.delivery_id), running ? "Cancel requested" : `Dropped ${runTarget(r)}`);
    setBusy(null);
    if (result) await refresh();
  };

  const duration = () => {
    const r = run();
    if (!r) return null;
    return r.state === "running" ? (elapsedSeconds(r.started_at, now()) ?? r.duration_seconds) : r.duration_seconds;
  };

  return (
    <Switch>
      <Match when={!data() && detail.error()}>
        {(error) => (
          <div class="rb-page">
            <PageHeader crumb="runs" title={error().status === 404 ? "Run not found" : "Can't load this run"} />
            <Card class="rb-rise rb-stagger-1">
              <EmptyState
                icon={error().status === 404 ? "ban" : "alert"}
                title={error().status === 404 ? `No run with delivery ${id()}` : "The roboomp server did not answer"}
                action={
                  <Show
                    when={error().status === 404}
                    fallback={
                      <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => void refresh()}>
                        Retry now
                      </Button>
                    }
                  >
                    <Button size="sm" href="/runs">
                      All runs
                    </Button>
                  </Show>
                }
              >
                <span class="rb-mono">{error().detail}</span>
              </EmptyState>
            </Card>
          </div>
        )}
      </Match>
      <Match when={!data()}>
        <div class="rb-page">
          <PageHeader crumb="runs" title={<span class="rb-mono">{shortId(id())}</span>}>
            Loading run…
          </PageHeader>
        </div>
      </Match>
      <Match when={data()}>
        {(d) => (
          <div class="rd">
            <div class="rb-page-hero rd-head">
              <PageHeader
                crumb="runs"
                title={
                  <>
                    <span class="rd-title">{d().run.title ?? runTarget(d().run)}</span>
                    <RunStateBadge state={d().run.state} />
                  </>
                }
                actions={
                  <>
                    <Button variant="ghost" size="sm" href={`/logs?delivery=${encodeURIComponent(d().run.delivery_id)}`} icon={<Icon name="terminal" size={14} />}>
                      Logs
                    </Button>
                    <Show when={d().run.html_url}>
                      <Button variant="ghost" size="sm" href={d().run.html_url!} target="_blank" rel="noreferrer" icon={<Icon name="external" size={14} />}>
                        Forge
                      </Button>
                    </Show>
                    <Show when={app.canMutate()}>
                      <Show when={isActive(d().run.state)}>
                        <Button variant="danger" busy={busy() === "cancel"} icon={<Icon name="x" size={14} />} onClick={() => void cancel()}>
                          {d().run.state === "running" ? "Cancel run" : "Drop from queue"}
                        </Button>
                      </Show>
                      <Show when={!isActive(d().run.state)}>
                        <Button variant="primary" busy={busy() === "retry"} icon={<Icon name="refresh" size={14} />} onClick={() => void retry()}>
                          Retry
                        </Button>
                      </Show>
                    </Show>
                  </>
                }
              >
                <span class="rd-lede">
                  <Show when={d().run.issue_key} fallback={<span class="rb-mono">{d().run.repo ?? "no repo"}</span>}>
                    <Show when={d().run.html_url} fallback={<span class="rb-mono">{d().run.issue_key}</span>}>
                      <a class="rb-mono rb-link" href={d().run.html_url!} target="_blank" rel="noreferrer">
                        {d().run.issue_key}
                      </a>
                    </Show>
                  </Show>
                  <span class="rb-sep">·</span>
                  {kindLabel(d().run.kind)}
                  <Show when={d().run.author}>
                    <span class="rb-sep">·</span>
                    by <span class="rb-mono">{d().run.author}</span>
                  </Show>
                </span>
              </PageHeader>

              <Show when={d().run.state === "failed" && (d().run.error_summary || d().last_error)}>
                <Callout tone="danger" lead="Failed." class="rd-fail rb-rise rb-stagger-2">
                  <span class="rb-mono rd-fail-text">{d().run.error_summary ?? firstLine(d().last_error)}</span>{" "}
                  <Show when={d().last_error}>
                    <button type="button" class="rb-link rd-fail-link" onClick={() => setTab("error")}>
                      Full traceback
                    </button>
                  </Show>
                </Callout>
              </Show>

              <Card class="rd-meta rb-rise rb-stagger-2">
                <dl class="rb-kv">
                  <Meta label="Delivery">
                    <span class="rd-copyable">
                      <span class="rb-truncate" title={d().run.delivery_id}>
                        {d().run.delivery_id}
                      </span>
                      <CopyButton text={d().run.delivery_id} label="Copy delivery id" />
                    </span>
                  </Meta>
                  <Meta label="Event">{d().run.action ? `${d().run.event_type}.${d().run.action}` : d().run.event_type}</Meta>
                  <Meta label="Lane">{d().run.lane ?? "—"}</Meta>
                  <Meta label="Model" title={d().run.model ?? undefined}>
                    {d().run.model ?? "—"}
                  </Meta>
                  <Meta label="Attempts">{d().run.attempts}</Meta>
                  <Meta label="Received" title={`${fmtTimestamp(d().run.received_at)} UTC`}>
                    {fmtRelative(d().run.received_at, now())}
                  </Meta>
                  <Meta label="Started" title={d().run.started_at ? `${fmtTimestamp(d().run.started_at)} UTC` : undefined}>
                    {d().run.started_at ? fmtTimestamp(d().run.started_at) : "—"}
                  </Meta>
                  <Meta label="Finished" title={d().run.finished_at ? `${fmtTimestamp(d().run.finished_at)} UTC` : undefined}>
                    {d().run.finished_at ? fmtTimestamp(d().run.finished_at) : "—"}
                  </Meta>
                  <Meta label="Duration" live={d().run.state === "running"}>
                    {fmtDuration(duration())}
                  </Meta>
                  <Meta label="Branch" title={d().issue?.branch ?? undefined}>
                    {d().issue?.branch ?? "—"}
                  </Meta>
                  <Meta label="Pull request">
                    <Show when={d().run.pr_number ?? d().issue?.pr_number} fallback="—">
                      {(pr) => (
                        <Show when={d().run.repo} fallback={`#${pr()}`}>
                          <a class="rb-link" href={`${app.forgeUrl().replace(/\/+$/, "")}/${d().run.repo}/pull/${pr()}`} target="_blank" rel="noreferrer">
                            #{pr()}
                          </a>
                        </Show>
                      )}
                    </Show>
                  </Meta>
                  <Meta label="Issue state">
                    {[d().run.issue_state, d().run.classification].filter(Boolean).join(" · ") || "—"}
                  </Meta>
                </dl>
              </Card>
            </div>

            <div class="rb-sticky-bar rd-tabbar">
              <Tabs idPrefix="rd" aria-label="Run sections" items={tabs()} value={tab()} onChange={setTab} />
            </div>

            <div class="rb-page rd-panel">
              <div role="tabpanel" id="rd-panel-trace" aria-labelledby="rd-tab-trace" hidden={tab() !== "trace"}>
                <Show when={d().run.delivery_id} keyed>
                  <TraceTimeline
                    delivery={d().run.delivery_id}
                    state={d().run.state}
                    available={d().trace_available}
                    visible={tab() === "trace"}
                    onStateChange={() => void refresh()}
                  />
                </Show>
              </div>
              <Switch>
                <Match when={tab() === "tools"}>
                  <div role="tabpanel" id="rd-panel-tools" aria-labelledby="rd-tab-tools">
                    <ToolsTab delivery={d().run.delivery_id} active={isActive(d().run.state)} started={d().run.started_at !== null} />
                  </div>
                </Match>
                <Match when={tab() === "payload"}>
                  <div role="tabpanel" id="rd-panel-payload" aria-labelledby="rd-tab-payload" class="rb-rise">
                    <CodeBlock filename={`${d().run.event_type}${d().run.action ? `.${d().run.action}` : ""} payload`} copy>
                      {prettyJson(d().payload)}
                    </CodeBlock>
                  </div>
                </Match>
                <Match when={tab() === "error" && d().last_error}>
                  {(error) => (
                    <div role="tabpanel" id="rd-panel-error" aria-labelledby="rd-tab-error" class="rb-rise">
                      <CodeBlock class="rd-traceback" filename="last_error" copy>
                        {error()}
                      </CodeBlock>
                    </div>
                  )}
                </Match>
                <Match when={tab() === "history"}>
                  <div role="tabpanel" id="rd-panel-history" aria-labelledby="rd-tab-history">
                    <HistoryTab runs={d().related} issueKey={d().run.issue_key} now={now()} />
                  </div>
                </Match>
              </Switch>
            </div>
            {confirm.view()}
          </div>
        )}
      </Match>
    </Switch>
  );
}

function Meta(props: { label: string; title?: string; live?: boolean; children: JSX.Element }) {
  return (
    <div>
      <dt>{props.label}</dt>
      <dd title={props.title} classList={{ "rd-live": props.live }}>
        {props.children}
      </dd>
    </div>
  );
}

// ─── Tool audit ───

function ToolsTab(props: { delivery: string; active: boolean; started: boolean }) {
  let cache: ToolsResponse | undefined;
  const poll = createPoll(
    async (signal) => {
      if (cache && !props.active) return cache;
      cache = await api.runTools(props.delivery, { signal, silent: true });
      return cache;
    },
    5000,
    { name: "Tool audit", background: true },
  );
  const [open, setOpen] = createSignal<ReadonlySet<string | number>>(new Set());
  const toggle = (callId: string | number) =>
    setOpen((set) => {
      const next = new Set(set);
      if (next.has(callId)) next.delete(callId);
      else next.add(callId);
      return next;
    });
  const calls = () => poll.data()?.calls ?? [];
  return (
    <Card flush class="rb-rise">
      <Show
        when={calls().length}
        fallback={
          <Show when={!poll.loading()} fallback={<EmptyState compact icon="wrench" title="Loading tool calls…" />}>
            <Show
              when={!poll.error()}
              fallback={
                <EmptyState compact icon="alert" title="Can't load the tool audit">
                  <span class="rb-mono">{poll.error()?.detail}</span>
                </EmptyState>
              }
            >
              <EmptyState compact icon="wrench" title="No host tool calls">
                {props.started
                  ? "Host tools (forge, gates, labels) the agent called during this run are audited here."
                  : "The run has not started yet."}
              </EmptyState>
            </Show>
          </Show>
        }
      >
        <Table dense class="rd-tools" aria-label="Host tool calls">
          <thead>
            <tr>
              <Th class="rd-tools-toggle">
                <span class="rb-sr-only">Details</span>
              </Th>
              <Th>Tool</Th>
              <Th>Time</Th>
              <Th>Arguments</Th>
              <Th>Outcome</Th>
            </tr>
          </thead>
          <tbody>
            <Index each={calls()}>
              {(call) => (
                <>
                  <Tr class="rd-tools-row" onClick={() => toggle(call().id)}>
                    <Td class="rd-tools-toggle">
                      <IconButton
                        size="sm"
                        label={open().has(call().id) ? "Hide details" : "Show details"}
                        aria-expanded={open().has(call().id)}
                        onClick={(event) => {
                          event.stopPropagation();
                          toggle(call().id);
                        }}
                      >
                        <Icon name={open().has(call().id) ? "chevron-down" : "chevron-right"} size={14} />
                      </IconButton>
                    </Td>
                    <Td mono class="rd-tools-name">
                      {call().tool}
                    </Td>
                    <Td mono>
                      <span title={`${fmtTimestamp(call().ts)} UTC`}>{fmtClock(call().ts)}</span>
                    </Td>
                    <Td class="rd-tools-args">
                      <span class="rb-mono" title={summarizeArgs(call().args, 400)}>
                        {summarizeArgs(call().args) || "—"}
                      </span>
                    </Td>
                    <Td class="rd-tools-outcome">
                      <ToolOutcome call={call()} />
                    </Td>
                  </Tr>
                  <Show when={open().has(call().id)}>
                    <tr class="rd-tools-detail">
                      <td colSpan={5}>
                        <div class="rd-tools-blocks">
                          <CodeBlock filename="arguments" copy scroll>
                            {prettyJson(call().args)}
                          </CodeBlock>
                          <Show
                            when={call().error}
                            fallback={
                              <CodeBlock filename="result" copy scroll>
                                {call().result == null ? "null" : prettyJson(call().result)}
                              </CodeBlock>
                            }
                          >
                            <CodeBlock class="rd-code--error" filename="error" copy scroll>
                              {call().error}
                            </CodeBlock>
                          </Show>
                        </div>
                      </td>
                    </tr>
                  </Show>
                </>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Card>
  );
}

function ToolOutcome(props: { call: ToolCall }) {
  return (
    <Show when={props.call.error} fallback={<Badge tone="success">ok</Badge>}>
      <span class="rd-tools-error">
        <Badge tone="danger">error</Badge>
        <span class="rb-mono rb-truncate" title={props.call.error ?? undefined}>
          {firstLine(props.call.error, 120)}
        </span>
      </span>
    </Show>
  );
}

// ─── History ───

function HistoryTab(props: { runs: RunSummary[]; issueKey: string | null; now: number }) {
  return (
    <Card flush class="rb-rise">
      <Show
        when={props.runs.length}
        fallback={
          <EmptyState compact icon="history" title="No other runs">
            {props.issueKey ? `This is the only run for ${props.issueKey}.` : "This run is not tied to an issue."}
          </EmptyState>
        }
      >
        <Table dense aria-label={`Other runs of ${props.issueKey ?? "this issue"}`}>
          <thead>
            <tr>
              <Th>State</Th>
              <Th>Run</Th>
              <Th>Kind</Th>
              <Th class="rd-hist-model">Model</Th>
              <Th num>Attempts</Th>
              <Th>Received</Th>
              <Th num>Duration</Th>
            </tr>
          </thead>
          <tbody>
            <Index each={props.runs}>
              {(run) => (
                <Tr linked>
                  <Td>
                    <RunStateLine state={run().state} />
                  </Td>
                  <Td mono>
                    <a class="rd-hist-link" href={runPath(run().delivery_id)} title={run().delivery_id}>
                      {shortId(run().delivery_id)}
                    </a>
                  </Td>
                  <Td>{kindLabel(run().kind)}</Td>
                  <Td mono class="rd-hist-model">
                    <span class="rd-hist-model-text" title={run().model ?? undefined}>
                      {run().model ?? "—"}
                    </span>
                  </Td>
                  <Td num>{run().attempts}</Td>
                  <Td mono>
                    <span title={`${fmtTimestamp(run().received_at)} UTC`}>{fmtRelative(run().received_at, props.now)}</span>
                  </Td>
                  <Td num>
                    {fmtDuration(run().state === "running" ? (elapsedSeconds(run().started_at, props.now) ?? run().duration_seconds) : run().duration_seconds)}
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
