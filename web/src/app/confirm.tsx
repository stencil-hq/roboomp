// Promise-based confirm dialog for destructive or queue-changing actions:
//   const confirm = createConfirm();
//   if (await confirm.ask({ title: "Cancel run?", body: …, confirm: "Cancel run", tone: "danger" })) …
//   … {confirm.view()} somewhere in the page.

import { createSignal, type JSX } from "solid-js";
import { Button, Modal } from "../ui";

export interface ConfirmRequest {
  title: string;
  body: JSX.Element;
  /** Label of the confirming button. */
  confirm: string;
  tone?: "danger" | "primary";
  eyebrow?: string;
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

  const view = () => (
    <Modal
      open={open()}
      onClose={() => settle(false)}
      eyebrow={request()?.eyebrow}
      title={request()?.title ?? ""}
      actions={
        <>
          <Button variant="ghost" onClick={() => settle(false)}>
            Keep
          </Button>
          <Button variant={request()?.tone ?? "danger"} data-autofocus onClick={() => settle(true)}>
            {request()?.confirm}
          </Button>
        </>
      }
    >
      {request()?.body}
    </Modal>
  );

  return { ask, view };
}
