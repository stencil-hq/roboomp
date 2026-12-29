// Promise-based confirm dialog for destructive or queue-changing actions:
//   const confirm = createConfirm();
//   if (await confirm.ask({ title: "Cancel run?", body: …, confirm: "Cancel run", cancel: "Keep running", tone: "red" })) …
//   … {confirm.view()} somewhere in the page.

import { ConfirmDialog } from "@stencil-hq/ui";
import { createSignal, type JSX } from "solid-js";
import { runTarget } from "../api/format";
import type { RunSummary } from "../api/types";

export interface ConfirmRequest {
  title: string;
  body: JSX.Element;
  /** Legend of the confirming key: the verb. */
  confirm: string;
  /** Legend of the key that backs out; name it when the action is itself a cancellation. */
  cancel?: string;
  /** `red` for actions that end or discard work. */
  tone?: "red";
}

/** What stopping a run asks first: cancelling one in flight, or dropping one that still waits. */
export function cancelRunRequest(run: RunSummary): ConfirmRequest {
  const running = run.state === "running";
  return {
    title: running ? `Cancel ${runTarget(run)}?` : `Drop ${runTarget(run)} from the queue?`,
    body: running
      ? "The worker stops at its next checkpoint and the run ends as failed (cancelled). Retry requeues it."
      : 'The run is marked skipped ("cancelled by operator") and never claimed. Retry requeues it later.',
    confirm: running ? "Cancel run" : "Drop from queue",
    cancel: running ? "Keep running" : "Keep queued",
    tone: "red",
  };
}

export function createConfirm() {
  const [open, setOpen] = createSignal(false);
  // Kept after close so the dialog keeps its text during the exit transition.
  const [request, setRequest] = createSignal<ConfirmRequest | null>(null);
  let resolve: ((ok: boolean) => void) | null = null;

  const settle = (ok: boolean) => {
    setOpen(false);
    resolve?.(ok);
    resolve = null;
  };

  const ask = (next: ConfirmRequest): Promise<boolean> => {
    resolve?.(false);
    setRequest(next);
    setOpen(true);
    const pending = Promise.withResolvers<boolean>();
    resolve = pending.resolve;
    return pending.promise;
  };

  // The dialog calls `onConfirm`, then `onClose`: by then the promise has settled, so the close is a no-op.
  const view = () => (
    <ConfirmDialog
      open={open()}
      onClose={() => settle(false)}
      onConfirm={() => settle(true)}
      title={request()?.title ?? ""}
      confirmLabel={request()?.confirm ?? ""}
      cancelLabel={request()?.cancel}
      tone={request()?.tone}
    >
      {request()?.body}
    </ConfirmDialog>
  );

  return { ask, view };
}
