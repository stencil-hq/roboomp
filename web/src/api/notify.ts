// Keyed toasts: a failure that repeats (the same request, the same poll)
// replaces its earlier toast instead of stacking a second one.

import { dismissToast, toast, type ToastOptions } from "@stencil-hq/ui";

const showing = new Map<string, number>();

/** Shows a toast under `key`, retiring the one this key showed before. */
export function notify(key: string, message: string, options?: ToastOptions): void {
  const earlier = showing.get(key);
  if (earlier !== undefined) dismissToast(earlier);
  showing.set(key, toast(message, options));
}
