// Backlog sweep flow shared by the Queue page's "Sweep backlog…" modal and the
// repo page's Backlog tab: dry run → grouped preview (would queue / one group
// per skip reason) → inline confirm → "Queue N items" → result. Hidden behind
// the replay token like every mutation (the dry run is a POST too).

import { createEffect, createMemo, createSignal, For, Index, on, onCleanup, Show } from "solid-js";
import { ApiError, api } from "../api/client";
import { elapsedSeconds, fmtDuration, forgeUrl, kindLabel } from "../api/format";
import { createNow } from "../api/poll";
import type { BacklogResponse } from "../api/types";
import { Badge, Button, Callout, cx, Icon, Table, Td, Th, toast } from "../ui";
import { type BacklogSummary, itemCount, summarizeBacklog } from "./backlog";
import { useApp } from "./state";
import "./backlog.css";

type Phase =
  | { step: "idle" }
  | { step: "previewing"; since: string }
  | { step: "preview"; data: BacklogResponse }
  | { step: "queuing"; data: BacklogResponse; since: string }
  | { step: "result"; data: BacklogResponse }
  | { step: "error"; detail: string; previous: BacklogResponse | null };

export interface BacklogSweepProps {
  repo: string;
  /** Called after a real (non-dry) sweep succeeds. */
  onQueued?: (result: BacklogResponse) => void;
  /** Start the dry run on mount (the modal's repo step already chose). */
  autoPreview?: boolean;
  class?: string;
}

export function BacklogSweep(props: BacklogSweepProps) {
  const app = useApp();
  const [phase, setPhase] = createSignal<Phase>({ step: "idle" });
  const [confirming, setConfirming] = createSignal(false);
  let controller: AbortController | null = null;
  onCleanup(() => controller?.abort());

  const run = async (dryRun: boolean) => {
    controller?.abort();
    const ctrl = new AbortController();
    controller = ctrl;
    const since = new Date().toISOString();
    const previous = (() => {
      const p = phase();
      return p.step === "preview" ? p.data : null;
    })();
    setConfirming(false);
    setPhase(dryRun ? { step: "previewing", since } : { step: "queuing", data: previous!, since });
    try {
      const data = await api.backlog(props.repo, dryRun, { signal: ctrl.signal, silent: true });
      if (ctrl.signal.aborted) return;
      if (dryRun) {
        setPhase({ step: "preview", data });
        return;
      }
      setPhase({ step: "result", data });
      toast(data.queued ? `Queued ${itemCount(data.queued)} from ${props.repo}` : `Nothing queued from ${props.repo}`, {
        tone: data.queued ? "success" : "neutral",
        description: data.skipped ? `${itemCount(data.skipped)} skipped` : undefined,
      });
      props.onQueued?.(data);
    } catch (error) {
      if (ctrl.signal.aborted) return;
      const detail = error instanceof ApiError ? `${error.status ? `${error.status} · ` : ""}${error.detail}` : String(error);
      setPhase({ step: "error", detail, previous });
    } finally {
      if (controller === ctrl) controller = null;
    }
  };

  // A new repo starts over (the modal swaps repos in place).
  createEffect(
    on(
      () => props.repo,
      () => {
        controller?.abort();
        setConfirming(false);
        setPhase({ step: "idle" });
        if (props.autoPreview && app.canMutate()) void run(true);
      },
    ),
  );

  const preview = createMemo(() => {
    const p = phase();
    if (p.step === "preview" || p.step === "queuing") return summarizeBacklog(p.data);
    if (p.step === "error" && p.previous) return summarizeBacklog(p.previous);
    return null;
  });
  const result = createMemo(() => {
    const p = phase();
    return p.step === "result" ? summarizeBacklog(p.data, "Queued") : null;
  });
  const busySince = () => {
    const p = phase();
    return p.step === "previewing" || p.step === "queuing" ? p.since : null;
  };
  const busy = () => busySince() !== null;

  return (
    <div class={cx("bk", props.class)}>
      <Show
        when={app.canMutate()}
        fallback={
          <Callout lead="Read-only console.">
            Sweeping the backlog needs the replay token. Run <code class="rb-inline-code">robomp backlog {props.repo}</code> on the
            host instead.
          </Callout>
        }
      >
        <div class="bk-bar">
          <p class="bk-lede">
            Finds open issues and PRs in <span class="rb-mono bk-repo">{props.repo}</span> that roboomp has not handled and queues
            them oldest first. The preview is a dry run: nothing is queued until you confirm.
          </p>
          <Button
            variant={preview() || result() ? "secondary" : "primary"}
            icon={<Icon name="eye" size={14} />}
            busy={phase().step === "previewing"}
            disabled={busy()}
            onClick={() => void run(true)}
          >
            {preview() || result() ? "Preview again" : "Preview"}
          </Button>
        </div>

        <Show when={busySince()}>{(since) => <BusyLine since={since()} queuing={phase().step === "queuing"} />}</Show>

        <Show when={phase().step === "error" ? (phase() as Extract<Phase, { step: "error" }>) : null}>
          {(p) => (
            <Callout tone="danger" lead="Sweep failed.">
              <span class="rb-mono">{p().detail}</span>
            </Callout>
          )}
        </Show>

        <Show when={result()}>
          {(summary) => (
            <>
              <Callout tone="success" lead={summary().queued ? `Queued ${itemCount(summary().queued)}.` : "Nothing was queued."}>
                {summary().skipped ? `${itemCount(summary().skipped)} skipped. ` : ""}
                <a class="rb-link" href="/queue">
                  Open the queue
                </a>
              </Callout>
              <BacklogTable summary={summary()} repo={props.repo} forge={app.forgeUrl()} defaultOpen={(g) => g.queued} />
            </>
          )}
        </Show>

        <Show when={!result() && preview()}>
          {(summary) => (
            <>
              <div class="bk-actions" classList={{ "bk-actions--confirm": confirming() }}>
                <Show
                  when={confirming()}
                  fallback={
                    <>
                      <span class="bk-actions-note rb-muted">
                        {summary().queued
                          ? `${itemCount(summary().queued)} would queue; ${summary().skipped} skipped.`
                          : "Nothing to queue: every open item is already handled or excluded."}
                      </span>
                      <Button variant="primary" disabled={!summary().queued || busy()} onClick={() => setConfirming(true)}>
                        Queue {itemCount(summary().queued)}
                      </Button>
                    </>
                  }
                >
                  <span class="bk-actions-note" role="alert">
                    Queue {itemCount(summary().queued)} in <span class="rb-mono">{props.repo}</span>? Each one becomes a run in the repo's lane.
                  </span>
                  <Button variant="ghost" disabled={busy()} onClick={() => setConfirming(false)}>
                    Cancel
                  </Button>
                  <Button variant="primary" busy={phase().step === "queuing"} data-autofocus onClick={() => void run(false)}>
                    Confirm, queue {summary().queued}
                  </Button>
                </Show>
              </div>
              <Show
                when={summary().groups.length}
                fallback={
                  <Callout tone="success" lead="Backlog is clear.">
                    No open issues or PRs in this repo.
                  </Callout>
                }
              >
                <BacklogTable summary={summary()} repo={props.repo} forge={app.forgeUrl()} defaultOpen={(g) => g.queued} />
              </Show>
            </>
          )}
        </Show>
      </Show>
    </div>
  );
}

function BusyLine(props: { since: string; queuing: boolean }) {
  const now = createNow(1000);
  return (
    <div class="bk-busy" role="status">
      <span class="rb-btn-spinner" aria-hidden="true" />
      <span>{props.queuing ? "Queuing items and reacting on the forge…" : "Reading open items from the forge…"}</span>
      <span class="rb-mono rb-muted">{fmtDuration(elapsedSeconds(props.since, now()))}</span>
      <span class="rb-muted bk-busy-hint">Large repos take tens of seconds.</span>
    </div>
  );
}

function BacklogTable(props: {
  summary: BacklogSummary;
  repo: string;
  forge: string;
  defaultOpen: (group: BacklogSummary["groups"][number]) => boolean;
}) {
  const [open, setOpen] = createSignal<ReadonlySet<string>>(new Set(props.summary.groups.filter(props.defaultOpen).map((g) => g.key)));
  const toggle = (key: string) =>
    setOpen((set) => {
      const next = new Set(set);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  return (
    <div class="bk-table">
      <div class="bk-groups" role="group" aria-label="Outcome groups">
        <For each={props.summary.groups}>
          {(group) => (
            <button
              type="button"
              class="bk-group-chip"
              classList={{ "bk-group-chip--queue": group.queued }}
              aria-pressed={open().has(group.key)}
              onClick={() => toggle(group.key)}
            >
              <span class="bk-group-chip-label">{group.label}</span>
              <span class="rb-mono">{group.items.length}</span>
            </button>
          )}
        </For>
      </div>
      <Table dense>
        <thead>
          <tr>
            <Th num>#</Th>
            <Th>Kind</Th>
            <Th>Title</Th>
            <Th>Outcome</Th>
          </tr>
        </thead>
        <For each={props.summary.groups}>
          {(group) => (
            <tbody>
              <tr class="bk-group">
                <th colSpan={4} scope="colgroup">
                  <button type="button" class="bk-group-toggle" aria-expanded={open().has(group.key)} onClick={() => toggle(group.key)}>
                    <Icon name={open().has(group.key) ? "chevron-down" : "chevron-right"} size={14} />
                    <Show when={group.queued} fallback={<span>Skip: {group.label}</span>}>
                      <span>{group.label}</span>
                    </Show>
                    <span class="rb-table-group-count">{group.items.length}</span>
                  </button>
                </th>
              </tr>
              <Show when={open().has(group.key)}>
                <Index each={group.items}>
                  {(item) => (
                    <tr>
                      <Td num>
                        <a class="rb-link" href={forgeUrl(props.forge, props.repo, item().number, item().kind === "pr")} target="_blank" rel="noreferrer">
                          {item().number}
                        </a>
                      </Td>
                      <Td>
                        <span class="bk-kind">
                          <Icon name={item().kind === "pr" ? "git-pr" : "issue"} size={14} />
                          {item().kind === "pr" ? "PR" : "Issue"}
                        </span>
                      </Td>
                      <Td class="bk-title-cell">
                        <span class="bk-title" title={item().title}>
                          {item().title}
                        </span>
                      </Td>
                      <Td>
                        <Show
                          when={item().queued}
                          fallback={
                            <span class="bk-outcome">
                              <Badge>Skip</Badge>
                              <span class="rb-muted bk-reason">{item().reason || "no reason given"}</span>
                            </span>
                          }
                        >
                          <span class="bk-outcome">
                            <Badge tone="accent" dot>
                              {group.label === "Queued" ? "Queued" : "Would queue"}
                            </Badge>
                            <Show when={item().reason}>
                              <span class="rb-muted bk-reason">{kindLabel(item().reason)}</span>
                            </Show>
                          </span>
                        </Show>
                      </Td>
                    </tr>
                  )}
                </Index>
              </Show>
            </tbody>
          )}
        </For>
      </Table>
    </div>
  );
}
