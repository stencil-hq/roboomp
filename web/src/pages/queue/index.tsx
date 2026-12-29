// Queue: one plate per lane with its capacity meter, the running slots (live
// elapsed) and the queued runs in claim order, with Promote (to the front) and
// Cancel. The masthead's keys open the global triage dialog and the backlog sweep.

import { Badge, Button, Chip, EmptyState, IconButton, Masthead, Pane, Placard, Progress, Stat, StatGroup, StatusDot, Table, TableGroup, Td, Th, Wall } from "@stencil-hq/ui";
import { createMemo, createSignal, For, Index, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import { elapsedSeconds, fmtCount, fmtDuration, fmtRelative, fmtTimestamp, runTarget, shortModel } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { QueueLane, RunSummary } from "../../api/types";
import { SweepDialog } from "../../app/BacklogSweep";
import { cancelRunRequest, createConfirm } from "../../app/confirm";
import { followRow, KindBadge, Loading, RunKey, RunTitleCell, tile, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import "./queue.css";

/** Mirrors `QUEUE_LIST_CAP` on the server: queued lists stop at 200 per lane. */
const LIST_CAP = 200;

export default function QueuePage() {
  const app = useApp();
  useTitle(() => "Queue");
  const now = createNow(1000);
  const queue = createPoll((signal) => api.queue({ signal, silent: true }), 3000, { name: "Queue" });
  const confirm = createConfirm();
  const [pending, setPending] = createSignal<ReadonlySet<string>>(new Set());
  const [sweepOpen, setSweepOpen] = createSignal(false);

  // Poll results are fresh objects; key lane plates by name so they persist.
  const laneNames = createMemo(() => (queue.data()?.lanes ?? []).map((l) => l.lane.name), undefined, {
    equals: (a, b) => a.length === b.length && a.every((name, i) => name === b[i]),
  });
  const laneByName = createMemo(() => new Map((queue.data()?.lanes ?? []).map((l) => [l.lane.name, l])));
  const totals = createMemo(() =>
    (queue.data()?.lanes ?? []).reduce(
      (acc, l) => ({ running: acc.running + l.lane.running, queued: acc.queued + l.lane.queued, capacity: acc.capacity + l.lane.capacity }),
      { running: 0, queued: 0, capacity: 0 },
    ),
  );

  const act = async (run: RunSummary, fn: () => Promise<unknown>, success: string) => {
    setPending((set) => new Set(set).add(run.delivery_id));
    const result = await runAction(fn, success);
    setPending((set) => {
      const next = new Set(set);
      next.delete(run.delivery_id);
      return next;
    });
    if (result !== undefined) await queue.refresh();
  };

  const actions: LaneActions = {
    pending: (id) => pending().has(id),
    promote: (run) => act(run, () => api.promote(run.delivery_id), `Moved ${runTarget(run)} to the front`),
    cancel: async (run) => {
      const running = run.state === "running";
      if (!(await confirm.ask(cancelRunRequest(run)))) return;
      await act(run, () => api.cancel(run.delivery_id), running ? `Cancel requested for ${runTarget(run)}` : `Dropped ${runTarget(run)}`);
    },
  };

  return (
    <Wall>
      <Masthead
        cols={5}
        rows={3}
        eyebrow="Lanes and claim order"
        title="Queue"
        actions={
          <Show when={app.canMutate()}>
            <Button variant="primary" icon="layers" onClick={() => setSweepOpen(true)}>
              Sweep backlog…
            </Button>
            <Button icon="sparkle" onClick={() => app.openTriage()}>
              Triage issue…
            </Button>
          </Show>
        }
      />
      <div style={tile({ cols: 3, rows: 3 })}>
        <Placard
          label="Queued"
          numeral={queue.data() ? String(totals().queued).padStart(2, "0") : "--"}
          foot={<span class="stencil">{queue.data() ? `across ${laneNames().length} lane${laneNames().length === 1 ? "" : "s"}` : "Reading the queue"}</span>}
        />
      </div>
      <Pane class="qu-vitals" cols={8} rows={3} bleed>
        <StatGroup aria-label="Capacity">
          <Stat
            label="Lane slots busy"
            value={fmtCount(queue.data() ? totals().running : undefined)}
            unit={queue.data() ? `/ ${fmtCount(totals().capacity)}` : undefined}
            detail="Each lane caps its own runs in flight"
            trend={
              <Show when={totals().capacity}>
                <Progress value={totals().running} max={totals().capacity} ticks={totals().capacity} tone="purple" label={`${totals().running} of ${totals().capacity} lane slots busy`} />
              </Show>
            }
          />
          <Stat
            label="Light slots busy"
            value={fmtCount(queue.data()?.light.running)}
            unit={queue.data() ? `/ ${fmtCount(queue.data()!.light.capacity)}` : undefined}
            detail="Triage and PR reviews; they take no lane capacity"
            trend={
              <Show when={queue.data()?.light.capacity}>
                {(capacity) => (
                  <Progress value={queue.data()!.light.running} max={capacity()} ticks={capacity()} tone="purple" label={`${queue.data()!.light.running} of ${capacity()} light slots busy`} />
                )}
              </Show>
            }
          />
        </StatGroup>
      </Pane>

      <Show
        when={queue.data()}
        fallback={
          <Pane code="LNE" title="Lanes">
            <Show when={queue.error()} fallback={<Loading lines={6} />}>
              {(error) => <Unreachable what="the queue" detail={error().detail} onRetry={() => void queue.refresh()} />}
            </Show>
          </Pane>
        }
      >
        <Show
          when={laneNames().length}
          fallback={
            <Pane code="LNE" title="Lanes">
              <EmptyState icon="layers" title="No lanes configured">
                A lane is a manifest: add one and restart roboomp.
              </EmptyState>
            </Pane>
          }
        >
          <For each={laneNames()}>
            {(name, i) => (
              <Show when={laneByName().get(name)}>{(lane) => <LanePlate lane={lane()} now={now()} index={i()} actions={actions} canMutate={app.canMutate()} />}</Show>
            )}
          </For>
        </Show>
      </Show>

      <SweepDialog open={sweepOpen()} onClose={() => setSweepOpen(false)} onQueued={() => void queue.refresh()} />
      {confirm.view()}
    </Wall>
  );
}

interface LaneActions {
  pending: (id: string) => boolean;
  promote: (run: RunSummary) => Promise<void>;
  cancel: (run: RunSummary) => Promise<void>;
}

function LanePlate(props: { lane: QueueLane; now: number; index: number; actions: LaneActions; canMutate: boolean }) {
  const info = () => props.lane.lane;
  const hidden = () => Math.max(0, info().queued - props.lane.queued.length);
  const columns = () => (props.canMutate ? 7 : 6);
  return (
    <Pane
      code={`LNE-${String(props.index + 1).padStart(2, "0")}`}
      title={info().name}
      bleed
      tools={
        <>
          <span class="qu-repos" title={info().repos.join(", ")}>
            {info().repos.length ? info().repos.join(", ") : "no repos"}
          </span>
          <Badge tone={info().running ? "purple" : "neutral"} dot={info().running > 0} mono>
            {info().running}/{info().capacity} busy
          </Badge>
          <Badge tone={info().queued ? "blue" : "neutral"} mono>
            {fmtCount(info().queued)} queued
          </Badge>
        </>
      }
      foot={hidden() ? `Showing the first ${LIST_CAP} of ${fmtCount(info().queued)} queued` : undefined}
    >
      <div class="qu-meter">
        <Progress
          value={info().running}
          max={Math.max(info().capacity, 1)}
          ticks={Math.max(info().capacity, 1)}
          tone="purple"
          label={`${info().running} of ${info().capacity} slots busy, ${info().queued} queued`}
        />
      </div>
      <Table dense class="qu-table" aria-label={`Lane ${info().name}`}>
        <thead>
          <tr>
            <Th num>#</Th>
            <Th class="console-col-key">Target</Th>
            <Th class="console-cell-title">Title</Th>
            <Th class="console-narrow">Kind</Th>
            <Th class="console-wide">Model</Th>
            <Th num title="How long a running run has taken; when a queued run was received">
              Time
            </Th>
            <Show when={props.canMutate}>
              <Th>
                <span class="sr-only">Actions</span>
              </Th>
            </Show>
          </tr>
        </thead>
        <tbody>
          <TableGroup label="Running" count={props.lane.running.length} />
          <Show
            when={props.lane.running.length}
            fallback={
              <tr>
                <td class="qu-none" colSpan={columns()}>
                  No run in progress. Free slots claim the next queued run.
                </td>
              </tr>
            }
          >
            <Index each={props.lane.running}>
              {(run) => (
                <tr class="console-row-link" onClick={followRow}>
                  <Td num>
                    <StatusDot tone="purple" />
                    <span class="sr-only">Running</span>
                  </Td>
                  <Td class="console-col-key">
                    <RunKey run={run()} />
                  </Td>
                  <RunTitleCell run={run()} />
                  <Td class="console-narrow">
                    <KindBadge kind={run().kind} />
                  </Td>
                  <Td mono class="console-wide console-clip console-quiet" title={run().model ?? undefined}>
                    {shortModel(run().model)}
                  </Td>
                  <Td num class="qu-live" title={`Started ${fmtTimestamp(run().started_at)} UTC`}>
                    {fmtDuration(elapsedSeconds(run().started_at, props.now) ?? run().duration_seconds)}
                  </Td>
                  <Show when={props.canMutate}>
                    <Td class="console-cell-keys">
                      <IconButton size="sm" icon="x" label={`Cancel ${runTarget(run())}`} disabled={props.actions.pending(run().delivery_id)} onClick={() => void props.actions.cancel(run())} />
                    </Td>
                  </Show>
                </tr>
              )}
            </Index>
          </Show>
        </tbody>
        <tbody>
          <TableGroup label="Queued, in claim order" count={info().queued} />
          <Show
            when={props.lane.queued.length}
            fallback={
              <tr>
                <td class="qu-none" colSpan={columns()}>
                  Nothing waiting.
                </td>
              </tr>
            }
          >
            <Index each={props.lane.queued}>
              {(run, i) => (
                <tr class="console-row-link" onClick={followRow}>
                  <Td idx aria-label={`Position ${i + 1}`}>
                    {i + 1}
                  </Td>
                  <Td class="console-col-key">
                    <RunKey run={run()} />
                  </Td>
                  <RunTitleCell run={run()} />
                  <Td class="console-narrow">
                    <span class="qu-kind">
                      <KindBadge kind={run().kind} />
                      <Show when={run().priority > 0}>
                        <Chip title={`Priority ${run().priority}`}>promoted</Chip>
                      </Show>
                      <Show when={run().attempts > 0}>
                        <Chip title="Previous attempts">retry {run().attempts}</Chip>
                      </Show>
                    </span>
                  </Td>
                  <Td class="console-wide console-quiet">—</Td>
                  <Td num title={`Received ${fmtTimestamp(run().received_at)} UTC`}>
                    {fmtRelative(run().received_at, props.now)}
                  </Td>
                  <Show when={props.canMutate}>
                    <Td class="console-cell-keys">
                      <IconButton
                        size="sm"
                        icon="arrow-up"
                        label={i === 0 ? "Already first" : `Promote ${runTarget(run())} to the front`}
                        disabled={i === 0 || props.actions.pending(run().delivery_id)}
                        onClick={() => void props.actions.promote(run())}
                      />
                      <IconButton
                        size="sm"
                        icon="x"
                        label={`Drop ${runTarget(run())} from the queue`}
                        disabled={props.actions.pending(run().delivery_id)}
                        onClick={() => void props.actions.cancel(run())}
                      />
                    </Td>
                  </Show>
                </tr>
              )}
            </Index>
          </Show>
        </tbody>
      </Table>
    </Pane>
  );
}
