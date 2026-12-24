// Queue: one card per lane with its capacity meter, the running slots (live
// elapsed) and the queued runs in claim order, with Promote (to the front) and
// Cancel. Header actions open the global triage dialog and the backlog sweep.

import { createMemo, createSignal, For, Index, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import { elapsedSeconds, fmtCount, fmtDuration, fmtRelative, fmtTimestamp, runTarget } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { QueueLane, RunSummary } from "../../api/types";
import { BacklogSweep } from "../../app/BacklogSweep";
import { createConfirm } from "../../app/confirm";
import { KindBadge, Page, PageHeader, RunTarget, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Card, CardHeader, EmptyState, Field, Icon, IconButton, Modal, Select, StatusDot } from "../../ui";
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

  // Poll results are fresh objects; key lane cards by name so they persist.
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
      const ok = await confirm.ask({
        eyebrow: running ? "Running" : "Queued",
        title: running ? `Cancel ${runTarget(run)}?` : `Drop ${runTarget(run)} from the queue?`,
        body: running ? (
          <p class="qu-confirm">The worker stops at its next checkpoint and the run ends as failed (cancelled). Retry requeues it.</p>
        ) : (
          <p class="qu-confirm">The run is marked skipped ("cancelled by operator") and never claimed. Retry requeues it later.</p>
        ),
        confirm: running ? "Cancel run" : "Drop from queue",
      });
      if (!ok) return;
      await act(run, () => api.cancel(run.delivery_id), running ? `Cancel requested for ${runTarget(run)}` : `Dropped ${runTarget(run)}`);
    },
  };

  return (
    <Page>
      <PageHeader
        crumb="queue"
        title="Queue"
        actions={
          <Show when={app.canMutate()}>
            <Button icon={<Icon name="sparkle" size={14} />} onClick={() => app.openTriage()}>
              Triage issue…
            </Button>
            <Button variant="primary" icon={<Icon name="inbox" size={14} />} onClick={() => setSweepOpen(true)}>
              Sweep backlog…
            </Button>
          </Show>
        }
      >
        <Show when={queue.data()} fallback="Per-lane capacity, running slots and the queued runs in claim order.">
          {(data) => (
            <>
              {fmtCount(totals().running)} of {fmtCount(totals().capacity)} slots and {fmtCount(data().triage.running)} of{" "}
              {fmtCount(data().triage.capacity)} triage slots busy, {fmtCount(totals().queued)} queued across {laneNames().length}{" "}
              lane{laneNames().length === 1 ? "" : "s"}.
            </>
          )}
        </Show>
      </PageHeader>

      <Show
        when={queue.data()}
        fallback={
          <Card class="rb-rise rb-stagger-2">
            <Show
              when={queue.error()}
              fallback={<EmptyState compact icon="queue" title="Loading the queue…" />}
            >
              {(error) => (
                <EmptyState
                  icon="alert"
                  title="Can't reach roboomp"
                  action={
                    <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => void queue.refresh()}>
                      Retry now
                    </Button>
                  }
                >
                  <span class="rb-mono">{error().detail}</span>. Retrying every 3s.
                </EmptyState>
              )}
            </Show>
          </Card>
        }
      >
        <Show when={laneNames().length} fallback={<Card class="rb-rise rb-stagger-2"><EmptyState icon="layers" title="No lanes configured" /></Card>}>
          <div class="qu-lanes">
            <For each={laneNames()}>
              {(name, i) => (
                <Show when={laneByName().get(name)}>
                  {(lane) => <LaneCard lane={lane()} now={now()} index={i()} actions={actions} canMutate={app.canMutate()} />}
                </Show>
              )}
            </For>
          </div>
        </Show>
      </Show>

      <SweepModal open={sweepOpen()} onClose={() => setSweepOpen(false)} onQueued={() => void queue.refresh()} />
      {confirm.view()}
    </Page>
  );
}

interface LaneActions {
  pending: (id: string) => boolean;
  promote: (run: RunSummary) => Promise<void>;
  cancel: (run: RunSummary) => Promise<void>;
}

function LaneCard(props: { lane: QueueLane; now: number; index: number; actions: LaneActions; canMutate: boolean }) {
  const info = () => props.lane.lane;
  const hidden = () => Math.max(0, info().queued - props.lane.queued.length);
  return (
    <Card flush class="qu-lane rb-rise" style={{ "--i": props.index + 2 }}>
      <CardHeader
        title={
          <>
            <span class="rb-mono">{info().name}</span>
            <Show when={info().running > 0}>
              <Badge tone="live">{info().running} running</Badge>
            </Show>
          </>
        }
        sub={<span class="qu-repos">{info().repos.length ? info().repos.join(", ") : "no repos"}</span>}
      />
      <div class="qu-meter" role="img" aria-label={`${info().running} of ${info().capacity} slots busy, ${info().queued} queued`}>
        <div class="qu-slots">
          <Index each={Array.from({ length: Math.max(info().capacity, info().running) })}>
            {(_, i) => <i class="qu-slot" classList={{ "qu-slot--busy": i < info().running, "qu-slot--over": i >= info().capacity }} />}
          </Index>
        </div>
        <span class="qu-meter-text rb-mono">
          {info().running}/{info().capacity} busy
          <span class="rb-sep">·</span>
          {fmtCount(info().queued)} queued
        </span>
      </div>

      <section class="qu-section" aria-label={`Running in ${info().name}`}>
        <h3 class="qu-section-title">Running</h3>
        <Show when={props.lane.running.length} fallback={<p class="qu-none">No run in progress. Free slots claim the next queued run.</p>}>
          <ul class="qu-list">
            <Index each={props.lane.running}>
              {(run) => (
                <li class="qu-row qu-row--running">
                  <StatusDot tone="live" class="qu-row-lead" label="Running" />
                  <div class="qu-row-main">
                    <RunTarget run={run()} />
                    <div class="qu-row-meta">
                      <KindBadge kind={run().kind} />
                      <Show when={run().model}>
                        <span class="qu-model rb-mono" title={run().model ?? undefined}>
                          {run().model}
                        </span>
                      </Show>
                    </div>
                  </div>
                  <span class="qu-elapsed rb-mono" title={`Started ${fmtTimestamp(run().started_at)} UTC`}>
                    {fmtDuration(elapsedSeconds(run().started_at, props.now) ?? run().duration_seconds)}
                  </span>
                  <Show when={props.canMutate}>
                    <div class="qu-row-actions">
                      <IconButton
                        size="sm"
                        label={`Cancel ${runTarget(run())}`}
                        disabled={props.actions.pending(run().delivery_id)}
                        onClick={() => void props.actions.cancel(run())}
                      >
                        <Icon name="x" size={14} />
                      </IconButton>
                    </div>
                  </Show>
                </li>
              )}
            </Index>
          </ul>
        </Show>
      </section>

      <section class="qu-section" aria-label={`Queued in ${info().name}`}>
        <h3 class="qu-section-title">
          Queued <span class="rb-muted">in claim order</span>
          <Show when={hidden()}>
            <span class="qu-cap rb-muted">
              showing first {LIST_CAP} of {fmtCount(info().queued)}
            </span>
          </Show>
        </h3>
        <Show when={props.lane.queued.length} fallback={<p class="qu-none">Nothing waiting.</p>}>
          <ol class="qu-list">
            <Index each={props.lane.queued}>
              {(run, i) => (
                <li class="qu-row">
                  <span class="qu-pos rb-mono" aria-label={`Position ${i + 1}`}>
                    {i + 1}
                  </span>
                  <div class="qu-row-main">
                    <RunTarget run={run()} />
                    <div class="qu-row-meta">
                      <KindBadge kind={run().kind} />
                      <Show when={run().priority > 0}>
                        <span class="rb-chip" title={`Priority ${run().priority}`}>
                          promoted
                        </span>
                      </Show>
                      <Show when={run().attempts > 0}>
                        <span class="rb-chip" title="Previous attempts">
                          retry {run().attempts}
                        </span>
                      </Show>
                    </div>
                  </div>
                  <span class="qu-age rb-mono" title={`Received ${fmtTimestamp(run().received_at)} UTC`}>
                    {fmtRelative(run().received_at, props.now)}
                  </span>
                  <Show when={props.canMutate}>
                    <div class="qu-row-actions">
                      <IconButton
                        size="sm"
                        label={i === 0 ? "Already first" : `Promote ${runTarget(run())} to the front`}
                        disabled={i === 0 || props.actions.pending(run().delivery_id)}
                        onClick={() => void props.actions.promote(run())}
                      >
                        <Icon name="arrow-up" size={14} />
                      </IconButton>
                      <IconButton
                        size="sm"
                        label={`Drop ${runTarget(run())} from the queue`}
                        disabled={props.actions.pending(run().delivery_id)}
                        onClick={() => void props.actions.cancel(run())}
                      >
                        <Icon name="x" size={14} />
                      </IconButton>
                    </div>
                  </Show>
                </li>
              )}
            </Index>
          </ol>
        </Show>
      </section>
    </Card>
  );
}

function SweepModal(props: { open: boolean; onClose: () => void; onQueued: () => void }) {
  const app = useApp();
  const repos = () => app.config()?.repos ?? [];
  const [repo, setRepo] = createSignal("");
  const [started, setStarted] = createSignal("");
  const options = () => [{ value: "", label: "Choose a repository…" }, ...repos().map((r) => ({ value: r, label: r }))];
  const close = () => {
    setRepo("");
    setStarted("");
    props.onClose();
  };
  return (
    <Modal
      open={props.open}
      onClose={close}
      eyebrow="Queue"
      title="Sweep backlog"
      size="lg"
      actions={
        <Button variant="ghost" onClick={close}>
          Close
        </Button>
      }
    >
      <div class="qu-sweep">
        <Field label="Repository" for="qu-sweep-repo" helper="Only repos this instance serves.">
          <Select
            id="qu-sweep-repo"
            data-autofocus
            options={options()}
            value={repo()}
            onChange={(value) => {
              setRepo(value);
              setStarted(value);
            }}
          />
        </Field>
        <Show when={started()} keyed>
          {(chosen) => (
            <BacklogSweep
              repo={chosen}
              autoPreview
              onQueued={() => {
                props.onQueued();
                close();
              }}
            />
          )}
        </Show>
      </div>
    </Modal>
  );
}
