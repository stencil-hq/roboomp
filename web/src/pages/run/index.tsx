// Run detail: a masthead with the run's title and keys, a state sign, the
// run's facts in a side column, and tabs on a docked strip (`?tab=`): live
// Trace, host Tool audit, webhook Payload, the Error traceback (only when
// there is one) and History (other runs of the same issue).

import { useParams, useSearchParams } from "@solidjs/router";
import {
  Badge,
  Button,
  CodeBlock,
  CopyButton,
  EmptyState,
  Facts,
  Highlight,
  LinkButton,
  Masthead,
  Pane,
  StatusPage,
  Table,
  Td,
  Th,
  Wall,
} from "@stencil-hq/ui";
import { createMemo, createSignal, Index, type JSX, Match, Show, Switch } from "solid-js";
import { api, runAction } from "../../api/client";
import {
  elapsedSeconds,
  firstLine,
  fmtClock,
  fmtDuration,
  fmtRelative,
  fmtTimestamp,
  forgeUrl,
  isActive,
  kindLabel,
  runPath,
  runTarget,
  runTone,
  shortId,
  shortModel,
  stateLabel,
} from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { RunDetailResponse, RunSummary, ToolsResponse } from "../../api/types";
import { cancelRunRequest, createConfirm } from "../../app/confirm";
import { FoldMark, followRow, Loading, StateMark, TabStrip, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import { TraceTimeline } from "./Timeline";
import { prettyJson, summarizeArgs } from "./trace";
import "./run.css";

type TabId = "trace" | "tools" | "payload" | "error" | "history";
const TAB_IDS: TabId[] = ["trace", "tools", "payload", "error", "history"];

/** Columns of the reading column and of the facts beside it. */
const MAIN = 11;
const SIDE = 5;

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
    const items: { id: TabId; label: string; count?: number }[] = [
      { id: "trace", label: "Trace" },
      { id: "tools", label: "Tool audit" },
      { id: "payload", label: "Payload" },
    ];
    if (d?.last_error) items.push({ id: "error", label: "Error" });
    items.push(d ? { id: "history", label: "History", count: d.related.length } : { id: "history", label: "History" });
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
      title: `Requeue ${runTarget(r)}?`,
      body: `A new attempt joins the back of the ${r.lane ?? "lane"} queue with the same payload. Attempt ${r.attempts + 1}.`,
      confirm: "Requeue",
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
    if (!(await confirm.ask(cancelRunRequest(r)))) return;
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

  // The panes' heads dock under the tab strip.
  const [dock, setDock] = createSignal(0);

  return (
    <Switch>
      <Match when={!data() && detail.error()?.status === 404}>
        <StatusPage
          code="404"
          title="Run not found"
          actions={
            <LinkButton href="/runs" icon="activity">
              All runs
            </LinkButton>
          }
        >
          No run has the delivery id <span class="mono">{id()}</span>. Old runs are pruned with their workspace.
        </StatusPage>
      </Match>
      <Match when={!data()}>
        <Wall>
          <Masthead cols={MAIN} rows={3} eyebrow="Run" title={<span class="console-title mono">{shortId(id())}</span>} />
          <Pane code="RUN" title="State" cols={SIDE} rows={3}>
            <Loading lines={3} />
          </Pane>
          <Pane code="TRC" title="Trace">
            <Show when={detail.error()} fallback={<Loading lines={8} />}>
              {(error) => <Unreachable what="this run" detail={error().detail} onRetry={() => void refresh()} />}
            </Show>
          </Pane>
        </Wall>
      </Match>
      <Match when={data()}>
        {(d) => (
          <div class="console-page" style={{ "--console-dock": `${dock()}px` }}>
            <Wall>
              <Masthead
                cols={MAIN}
                rows={3}
                eyebrow={`Run / ${runTarget(d().run)}`}
                title={
                  <span class="console-title rd-title" title={d().run.title ?? undefined}>
                    {d().run.title ?? runTarget(d().run)}
                  </span>
                }
                actions={
                  <>
                    <Show when={app.canMutate()}>
                      <Show when={isActive(d().run.state)}>
                        <Button variant="danger" busy={busy() === "cancel"} icon="x" onClick={() => void cancel()}>
                          {d().run.state === "running" ? "Cancel run" : "Drop from queue"}
                        </Button>
                      </Show>
                      <Show when={!isActive(d().run.state)}>
                        <Button variant="primary" busy={busy() === "retry"} icon="refresh" onClick={() => void retry()}>
                          Retry
                        </Button>
                      </Show>
                    </Show>
                    <LinkButton href={`/logs?delivery=${encodeURIComponent(d().run.delivery_id)}`} icon="terminal">
                      Logs
                    </LinkButton>
                    <Show when={d().run.html_url}>
                      <LinkButton variant="ghost" href={d().run.html_url!} target="_blank" rel="noreferrer" trailingIcon="external">
                        Forge
                      </LinkButton>
                    </Show>
                  </>
                }
              />
              <StateSign
                run={d().run}
                duration={duration()}
                fault={d().run.state === "failed" ? (d().run.error_summary ?? firstLine(d().last_error)) : undefined}
                onTraceback={d().last_error && tab() !== "error" ? () => setTab("error") : undefined}
              />

              <Pane code="RUN" title="Facts" cols={SIDE} col={MAIN + 1} row={5}>
                <RunFacts detail={d()} now={now()} forge={app.forgeUrl()} />
              </Pane>

              <TabStrip label="Run sections" items={tabs()} value={tab()} onChange={setTab} onHeight={setDock} />

              {/* The trace stays mounted behind the other tabs, so its stream and its place survive a look elsewhere. */}
              <Show when={d().run.delivery_id} keyed>
                <TraceTimeline
                  delivery={d().run.delivery_id}
                  state={d().run.state}
                  available={d().trace_available}
                  visible={tab() === "trace"}
                  cols={MAIN}
                  onStateChange={() => void refresh()}
                />
              </Show>
              <Switch>
                <Match when={tab() === "tools"}>
                  <ToolsPane delivery={d().run.delivery_id} active={isActive(d().run.state)} started={d().run.started_at !== null} />
                </Match>
                <Match when={tab() === "payload"}>
                  <Pane code="PLD" title="Webhook payload" cols={MAIN} col={1} tools={<span class="stencil">{d().run.event_type}{d().run.action ? `.${d().run.action}` : ""}</span>}>
                    <Json value={d().payload} name="payload.json" />
                  </Pane>
                </Match>
                <Match when={tab() === "error" && d().last_error}>
                  {(error) => (
                    <Pane code="ERR" title="Last error" cols={MAIN} col={1}>
                      <CodeBlock class="rd-traceback" filename="last_error" copy={error()}>
                        {error()}
                      </CodeBlock>
                    </Pane>
                  )}
                </Match>
                <Match when={tab() === "history"}>
                  <HistoryPane runs={d().related} issueKey={d().run.issue_key} now={now()} />
                </Match>
              </Switch>
              {confirm.view()}
            </Wall>
          </div>
        )}
      </Match>
    </Switch>
  );
}

// ─── State sign ───

/** The run's state as one word at signage scale, with how long it has taken and, for a failure, why. */
function StateSign(props: { run: RunSummary; duration: number | null; fault?: string | undefined; onTraceback?: (() => void) | undefined }) {
  const note = () => {
    const r = props.run;
    if (r.state === "queued") return `waiting in ${r.lane ?? "its lane"}`;
    if (r.state === "skipped") return "never claimed";
    return r.state === "running" ? "elapsed" : "taken";
  };
  return (
    <Pane
      code="RUN"
      title="State"
      cols={SIDE}
      rows={3}
      tools={
        <>
          <Show when={props.onTraceback}>
            {(open) => (
              <Button size="sm" variant="ghost" trailingIcon="arrow-right" onClick={() => open()()}>
                Traceback
              </Button>
            )}
          </Show>
          <Badge mono title="Attempts so far">
            attempt {Math.max(1, props.run.attempts)}
          </Badge>
        </>
      }
    >
      <p class={`rd-sign tone-${runTone(props.run.state)}`} role="status">
        {stateLabel(props.run.state)}.
      </p>
      <p class="rd-sign-note">
        <Show when={props.run.state === "running" || props.run.state === "done" || props.run.state === "failed"}>
          <b class="mono">{fmtDuration(props.duration)}</b>
        </Show>
        <span>{note()}</span>
      </p>
      <Show when={props.fault}>
        <p class="rd-sign-fault" title={props.fault}>
          {props.fault}
        </p>
      </Show>
    </Pane>
  );
}

// ─── Facts ───

function RunFacts(props: { detail: RunDetailResponse; now: number; forge: string }) {
  const run = () => props.detail.run;
  const pr = () => run().pr_number ?? props.detail.issue?.pr_number ?? null;
  const stamp = (iso: string | null) => (iso ? `${fmtTimestamp(iso)} UTC` : "—");
  // Built once: every value is its own live expression, so a tick redraws a reading, not the sheet.
  const items: { label: string; value: JSX.Element; mono?: boolean }[] = [
    {
      label: "Delivery",
      mono: true,
      value: (
        <span class="rd-copyable">
          <span title={run().delivery_id}>{run().delivery_id}</span>
          <CopyButton text={run().delivery_id} label="Copy delivery id" size="sm" />
        </span>
      ),
    },
    {
      label: "Target",
      mono: true,
      value: (
        <Show when={run().issue_key} fallback={run().repo ?? "no repo"}>
          <Show when={run().html_url} fallback={run().issue_key}>
            <a class="link" href={run().html_url!} target="_blank" rel="noreferrer">
              {run().issue_key}
            </a>
          </Show>
        </Show>
      ),
    },
    { label: "Kind", value: <>{kindLabel(run().kind)}</> },
    { label: "Event", mono: true, value: <>{run().action ? `${run().event_type}.${run().action}` : run().event_type}</> },
    { label: "Author", mono: true, value: <>{run().author ?? "—"}</> },
    { label: "Lane", mono: true, value: <>{run().lane ?? "—"}</> },
    { label: "Model", mono: true, value: <span title={run().model ?? undefined}>{shortModel(run().model)}</span> },
    { label: "Received", mono: true, value: <span title={stamp(run().received_at)}>{fmtRelative(run().received_at, props.now)}</span> },
    { label: "Started", mono: true, value: <>{stamp(run().started_at)}</> },
    { label: "Finished", mono: true, value: <>{stamp(run().finished_at)}</> },
    { label: "Branch", mono: true, value: <>{props.detail.issue?.branch ?? "—"}</> },
    {
      label: "Pull request",
      mono: true,
      value: (
        <Show when={pr()} fallback="—">
          {(number) => (
            <Show when={run().repo} fallback={`#${number()}`}>
              {(repo) => (
                <a class="link" href={forgeUrl(props.forge, repo(), number(), true)} target="_blank" rel="noreferrer">
                  #{number()}
                </a>
              )}
            </Show>
          )}
        </Show>
      ),
    },
    { label: "Issue state", value: <>{[run().issue_state, run().classification].filter(Boolean).join(" · ") || "—"}</> },
  ];
  return <Facts items={items} />;
}

/** Pretty JSON in a code plate, coloured and copyable. */
function Json(props: { value: unknown; name: string }) {
  const text = createMemo(() => prettyJson(props.value));
  return (
    <CodeBlock class="console-code-scroll" filename={props.name} copy={text()}>
      <Highlight code={text()} />
    </CodeBlock>
  );
}

// ─── Tool audit ───

function ToolsPane(props: { delivery: string; active: boolean; started: boolean }) {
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
    <Pane
      code="AUD"
      title="Tool audit"
      cols={MAIN}
      col={1}
      bleed
      tools={
        <Show when={calls().length}>
          <span class="stencil">{calls().length} host calls</span>
        </Show>
      }
      foot="Host tools (forge, gates, labels) the agent called during this run"
    >
      <Show
        when={calls().length}
        fallback={
          <Show when={!poll.loading()} fallback={<Loading />}>
            <Show when={!poll.error()} fallback={<Unreachable what="the tool audit" detail={poll.error()?.detail} onRetry={() => void poll.refresh()} />}>
              <EmptyState icon="wrench" title="No host tool calls">
                {props.started ? "The agent has not called a host tool in this run." : "The run has not started yet."}
              </EmptyState>
            </Show>
          </Show>
        }
      >
        <Table dense aria-label="Host tool calls">
          <thead>
            <tr>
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
                  <tr class="console-row-link" classList={{ "tone-red": Boolean(call().error) }} onClick={() => toggle(call().id)}>
                    <Td mono primary>
                      <button
                        type="button"
                        class="rd-tools-toggle"
                        aria-expanded={open().has(call().id)}
                        onClick={(event) => {
                          event.stopPropagation();
                          toggle(call().id);
                        }}
                      >
                        <FoldMark open={open().has(call().id)} />
                        {call().tool}
                      </button>
                    </Td>
                    <Td mono title={`${fmtTimestamp(call().ts)} UTC`}>
                      {fmtClock(call().ts)}
                    </Td>
                    <Td mono class="console-cell-title console-quiet">
                      <span class="rd-tools-args" title={summarizeArgs(call().args, 400)}>
                        {summarizeArgs(call().args) || "—"}
                      </span>
                      <Show when={call().error}>
                        {(error) => (
                          <span class="console-fault" title={error()}>
                            {firstLine(error(), 200)}
                          </span>
                        )}
                      </Show>
                    </Td>
                    <Td>
                      <Badge tone={call().error ? "red" : "blue"}>{call().error ? "error" : "ok"}</Badge>
                    </Td>
                  </tr>
                  <Show when={open().has(call().id)}>
                    <tr class="rd-tools-detail">
                      <td colSpan={4}>
                        <div class="rd-tools-blocks">
                          <Json value={call().args} name="arguments" />
                          <Show when={call().error} fallback={<Json value={call().result ?? null} name="result" />}>
                            {(error) => (
                              <CodeBlock class="console-code-scroll rd-code-fault" filename="error" copy={error()}>
                                {error()}
                              </CodeBlock>
                            )}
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
    </Pane>
  );
}

// ─── History ───

function HistoryPane(props: { runs: RunSummary[]; issueKey: string | null; now: number }) {
  return (
    <Pane code="HST" title={`Other runs of ${props.issueKey ?? "this issue"}`} cols={MAIN} col={1} bleed>
      <Show
        when={props.runs.length}
        fallback={
          <EmptyState icon="history" title="No other runs">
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
              <Th>Model</Th>
              <Th num>Tries</Th>
              <Th num>Received</Th>
              <Th num>Duration</Th>
            </tr>
          </thead>
          <tbody>
            <Index each={props.runs}>
              {(run) => (
                <tr class="console-row-link" classList={{ "tone-red": run().state === "failed" }} onClick={followRow}>
                  <Td>
                    <StateMark state={run().state} />
                  </Td>
                  <Td mono>
                    <a class="console-ref" href={runPath(run().delivery_id)} title={run().delivery_id}>
                      {shortId(run().delivery_id)}
                    </a>
                  </Td>
                  <Td>{kindLabel(run().kind)}</Td>
                  <Td mono class="console-clip console-quiet" title={run().model ?? undefined}>
                    {shortModel(run().model)}
                  </Td>
                  <Td num>{run().attempts}</Td>
                  <Td num title={`${fmtTimestamp(run().received_at)} UTC`}>
                    {fmtRelative(run().received_at, props.now)}
                  </Td>
                  <Td num>
                    {fmtDuration(run().state === "running" ? (elapsedSeconds(run().started_at, props.now) ?? run().duration_seconds) : run().duration_seconds)}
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
