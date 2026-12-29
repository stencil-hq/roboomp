// Label sync dialog: a dry run lists what would change (create / recolor /
// already ok, with color swatches); "Apply" runs it for real and shows the
// result in place.

import { Badge, Button, Callout, Modal, Table, Td, Th, toast, type Tone } from "@stencil-hq/ui";
import { createEffect, createSignal, For, on, onCleanup, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import type { LabelPlanEntry } from "../../api/types";
import { Loading } from "../../app/kit";
import { labelColor, labelPlan, sortLabelPlan } from "./model";

type Phase =
  | { step: "loading" }
  | { step: "plan"; labels: LabelPlanEntry[] }
  | { step: "applying"; labels: LabelPlanEntry[] }
  | { step: "done"; labels: LabelPlanEntry[] }
  | { step: "error"; detail: string };

const ACTION_BADGE: Record<LabelPlanEntry["action"], { tone: Tone; label: string }> = {
  create: { tone: "blue", label: "Create" },
  recolor: { tone: "purple", label: "Recolor" },
  ok: { tone: "neutral", label: "OK" },
};

export function LabelSyncModal(props: { repo: string | null; onClose: () => void }) {
  const [phase, setPhase] = createSignal<Phase>({ step: "loading" });
  let ctrl: AbortController | null = null;
  onCleanup(() => ctrl?.abort());

  const preview = async (repo: string) => {
    ctrl?.abort();
    const mine = new AbortController();
    ctrl = mine;
    setPhase({ step: "loading" });
    try {
      const { labels } = await api.syncLabels(repo, true, { signal: mine.signal, silent: true });
      if (!mine.signal.aborted) setPhase({ step: "plan", labels: sortLabelPlan(labels) });
    } catch (error) {
      if (mine.signal.aborted || !(error instanceof ApiError)) return;
      setPhase({ step: "error", detail: `${error.status ? `${error.status} · ` : ""}${error.detail}` });
    }
  };

  createEffect(on(() => props.repo, (repo) => repo && void preview(repo)));

  const apply = async () => {
    const repo = props.repo;
    const current = phase();
    if (!repo || current.step !== "plan") return;
    setPhase({ step: "applying", labels: current.labels });
    try {
      // The real run reports what it did per label (create / recolor / ok).
      const { labels } = await api.syncLabels(repo, false, { silent: true });
      const applied = labelPlan(labels);
      setPhase({ step: "done", labels: sortLabelPlan(labels) });
      toast(`Labels synced on ${repo}`, { tone: "blue", description: `${applied.create} created · ${applied.recolor} recolored` });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      setPhase({ step: "error", detail: `${error.status ? `${error.status} · ` : ""}${error.detail}` });
    }
  };

  const labels = () => {
    const p = phase();
    return p.step === "plan" || p.step === "applying" || p.step === "done" ? p.labels : [];
  };
  const plan = () => labelPlan(labels());
  const failure = () => {
    const p = phase();
    return p.step === "error" ? p.detail : null;
  };
  const done = () => (phase().step === "done" ? plan() : null);

  return (
    <Modal
      open={props.repo !== null}
      onClose={() => props.onClose()}
      eyebrow={props.repo ?? undefined}
      title="Sync labels"
      size="lg"
      actions={
        <>
          <Button variant="ghost" onClick={() => props.onClose()}>
            {phase().step === "done" ? "Close" : "Cancel"}
          </Button>
          <Show when={phase().step === "error"}>
            <Button onClick={() => props.repo && void preview(props.repo)}>Try again</Button>
          </Show>
          <Show when={phase().step === "plan" || phase().step === "applying"}>
            <Button variant="primary" busy={phase().step === "applying"} disabled={plan().changes === 0} onClick={() => void apply()}>
              {plan().changes ? `Apply ${plan().changes} change${plan().changes === 1 ? "" : "s"}` : "Nothing to apply"}
            </Button>
          </Show>
        </>
      }
    >
      <Show when={phase().step !== "loading"} fallback={<Loading lines={6} label="Comparing the repository's labels with the taxonomy" />}>
        <Show
          when={failure() === null}
          fallback={
            <Callout tone="red" lead="Could not sync the labels.">
              {failure()}
            </Callout>
          }
        >
          <div class="su-labels">
            <Show
              when={done()}
              fallback={
                <p class="su-labels-lede">
                  {plan().changes
                    ? `${plan().create} to create and ${plan().recolor} to recolor; ${plan().ok} already match. Existing labels are never deleted or renamed.`
                    : `All ${plan().ok} taxonomy labels already match. Nothing to change.`}
                </p>
              }
            >
              {(applied) => (
                <Callout tone="blue" lead="Synced.">
                  {applied().create} created, {applied().recolor} recolored, {applied().ok} already matched.
                </Callout>
              )}
            </Show>
            <Table dense aria-label="Label changes">
              <thead>
                <tr>
                  <Th>Label</Th>
                  <Th>Color</Th>
                  <Th>Change</Th>
                </tr>
              </thead>
              <tbody>
                <For each={labels()}>
                  {(label) => {
                    const color = labelColor(label.color);
                    return (
                      <tr classList={{ "is-settled": label.action === "ok" }}>
                        <Td primary>
                          <span class="su-label" style={color ? { "--su-swatch": color } : undefined}>
                            {label.name}
                          </span>
                        </Td>
                        <Td mono>
                          <span class="su-swatch-cell">
                            <i class="su-swatch" style={color ? { "--su-swatch": color } : undefined} aria-hidden="true" />
                            {color ?? label.color}
                          </span>
                        </Td>
                        <Td>
                          <Badge tone={ACTION_BADGE[label.action].tone}>{ACTION_BADGE[label.action].label}</Badge>
                        </Td>
                      </tr>
                    );
                  }}
                </For>
              </tbody>
            </Table>
          </div>
        </Show>
      </Show>
    </Modal>
  );
}
