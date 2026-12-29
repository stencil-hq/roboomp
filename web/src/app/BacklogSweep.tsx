// Backlog sweep flow shared by the "Sweep backlog" dialog and the repo page's
// Backlog tab: dry run → grouped preview (would queue / one group per skip
// reason) → inline confirm → "Queue N items" → result. Hidden behind the
// replay token like every mutation (the dry run is a POST too).

import { Badge, Button, Callout, Chip, Field, Modal, Select, Spinner, Table, TableGroup, Td, Th, toast } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, Index, on, onCleanup, Show } from "solid-js";
import { ApiError, api } from "../api/client";
import { elapsedSeconds, fmtDuration, forgeUrl, kindLabel } from "../api/format";
import { createNow } from "../api/poll";
import type { BacklogResponse } from "../api/types";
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
  /** Start the dry run on mount (the dialog's repo step already chose). */
  autoPreview?: boolean;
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
        tone: data.queued ? "blue" : "neutral",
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

  // A new repo starts over (the dialog swaps repos in place).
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
    <div class="bk">
      <Show
        when={app.canMutate()}
        fallback={
          <Callout lead="Read-only console.">
            Sweeping the backlog needs the replay token. Run <code class="console-code">robomp backlog {props.repo}</code> on the host instead.
          </Callout>
        }
      >
        <div class="bk-bar">
          <p class="bk-lede">
            Finds open issues and PRs in <b class="mono">{props.repo}</b> that roboomp has not handled and queues them oldest first. The preview is a dry
            run: nothing is queued until you confirm.
          </p>
          <Button variant={preview() || result() ? "secondary" : "primary"} icon="eye" busy={phase().step === "previewing"} disabled={busy()} onClick={() => void run(true)}>
            {preview() || result() ? "Preview again" : "Preview"}
          </Button>
        </div>

        <Show when={busySince()}>{(since) => <BusyLine since={since()} queuing={phase().step === "queuing"} />}</Show>

        <Show when={phase().step === "error" ? (phase() as Extract<Phase, { step: "error" }>) : null}>
          {(p) => (
            <Callout tone="red" lead="Sweep failed.">
              <span class="mono">{p().detail}</span>
            </Callout>
          )}
        </Show>

        <Show when={result()}>
          {(summary) => (
            <>
              <Callout tone="blue" lead={summary().queued ? `Queued ${itemCount(summary().queued)}.` : "Nothing was queued."}>
                {summary().skipped ? `${itemCount(summary().skipped)} skipped. ` : ""}
                <a class="link" href="/queue">
                  Open the queue
                </a>
              </Callout>
              <BacklogTable summary={summary()} repo={props.repo} forge={app.forgeUrl()} />
            </>
          )}
        </Show>

        <Show when={!result() && preview()}>
          {(summary) => (
            <>
              <Show
                when={confirming()}
                fallback={
                  <div class="bk-actions">
                    <span class="bk-actions-note">
                      {summary().queued
                        ? `${itemCount(summary().queued)} would queue; ${summary().skipped} skipped.`
                        : "Nothing to queue: every open item is already handled or excluded."}
                    </span>
                    <Button variant="primary" disabled={!summary().queued || busy()} onClick={() => setConfirming(true)}>
                      Queue {itemCount(summary().queued)}
                    </Button>
                  </div>
                }
              >
                <Callout
                  tone="purple"
                  role="alert"
                  lead={`Queue ${itemCount(summary().queued)} in ${props.repo}?`}
                  actions={
                    <>
                      <Button variant="ghost" disabled={busy()} onClick={() => setConfirming(false)}>
                        Cancel
                      </Button>
                      <Button variant="primary" busy={phase().step === "queuing"} data-autofocus="" onClick={() => void run(false)}>
                        Confirm, queue {summary().queued}
                      </Button>
                    </>
                  }
                >
                  Each one becomes a run in the repo's lane.
                </Callout>
              </Show>
              <Show
                when={summary().groups.length}
                fallback={
                  <Callout tone="blue" lead="Backlog is clear.">
                    No open issues or PRs in this repo.
                  </Callout>
                }
              >
                <BacklogTable summary={summary()} repo={props.repo} forge={app.forgeUrl()} />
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
  const label = () => (props.queuing ? "Queuing items and reacting on the forge…" : "Reading open items from the forge…");
  return (
    <div class="bk-busy">
      <Spinner size="sm" label={label()} />
      <span aria-hidden="true">{label()}</span>
      <span class="mono bk-quiet">{fmtDuration(elapsedSeconds(props.since, now()))}</span>
      <span class="bk-quiet bk-busy-hint">Large repos take tens of seconds.</span>
    </div>
  );
}

/** The sweep's items by outcome. The chips fold each group; the group that queues starts open. */
function BacklogTable(props: { summary: BacklogSummary; repo: string; forge: string }) {
  const [open, setOpen] = createSignal<ReadonlySet<string>>(new Set(props.summary.groups.filter((group) => group.queued).map((group) => group.key)));
  const toggle = (key: string) =>
    setOpen((set) => {
      const next = new Set(set);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  return (
    <div class="bk-table">
      <div class="bk-groups" role="group" aria-label="Outcome groups shown">
        <For each={props.summary.groups}>
          {(group) => (
            <Chip selected={open().has(group.key)} count={group.items.length} onClick={() => toggle(group.key)}>
              {group.queued ? group.label : `Skip: ${group.label}`}
            </Chip>
          )}
        </For>
      </div>
      <Show when={open().size} fallback={<p class="bk-folded">Every group is folded. Pick one above to list its items.</p>}>
        <Table dense>
          <thead>
            <tr>
              <Th num>#</Th>
              <Th>Kind</Th>
              <Th>Title</Th>
              <Th>Outcome</Th>
            </tr>
          </thead>
          <For each={props.summary.groups.filter((group) => open().has(group.key))}>
            {(group) => (
              <tbody>
                <TableGroup label={group.queued ? group.label : `Skip: ${group.label}`} count={group.items.length} />
                <Index each={group.items}>
                  {(item) => (
                    <tr>
                      <Td num>
                        <a class="link" href={forgeUrl(props.forge, props.repo, item().number, item().kind === "pr")} target="_blank" rel="noreferrer">
                          {item().number}
                        </a>
                      </Td>
                      <Td mono>{item().kind === "pr" ? "PR" : "Issue"}</Td>
                      <Td primary class="bk-title-cell" title={item().title}>
                        {item().title}
                      </Td>
                      <Td>
                        <Show
                          when={item().queued}
                          fallback={
                            <span class="bk-outcome">
                              <Badge>Skip</Badge>
                              <span class="bk-quiet">{item().reason || "no reason given"}</span>
                            </span>
                          }
                        >
                          <span class="bk-outcome">
                            <Badge tone="blue" dot>
                              {group.label === "Queued" ? "Queued" : "Would queue"}
                            </Badge>
                            <Show when={item().reason}>
                              <span class="bk-quiet">{kindLabel(item().reason)}</span>
                            </Show>
                          </span>
                        </Show>
                      </Td>
                    </tr>
                  )}
                </Index>
              </tbody>
            )}
          </For>
        </Table>
      </Show>
    </div>
  );
}

/** "Sweep backlog" dialog: pick a served repository, then run the sweep flow for it. */
export function SweepDialog(props: { open: boolean; onClose: () => void; onQueued: () => void }) {
  const app = useApp();
  const [repo, setRepo] = createSignal("");
  const close = () => {
    setRepo("");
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
      <div class="bk-dialog">
        <Field label="Repository" helper="Only repos this instance serves.">
          <Select data-autofocus="" value={repo()} onChange={(event) => setRepo(event.currentTarget.value)}>
            <option value="">Choose a repository…</option>
            <For each={app.config()?.repos ?? []}>{(name) => <option value={name}>{name}</option>}</For>
          </Select>
        </Field>
        <Show when={repo()} keyed>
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
