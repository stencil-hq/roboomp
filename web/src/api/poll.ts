// Reactive polling: fetch now, then every `ms` after each response settles
// (never overlapping). Pauses while the tab is hidden and refetches the moment
// it is visible again. Errors flip the live indicator; the first failure of a
// streak raises one toast, later ones update nothing until recovery.

import { type Accessor, batch, createEffect, createSignal, on, onCleanup } from "solid-js";
import { notify } from "./notify";
import { ApiError } from "./client";
import { healthSource } from "./health";

export interface Poll<T> {
  /** Latest successful value (kept across failures). */
  data: Accessor<T | undefined>;
  /** Error of the last attempt, cleared on success. */
  error: Accessor<ApiError | undefined>;
  /** True until the first response (success or failure) for the current key. */
  loading: Accessor<boolean>;
  /** Epoch ms of the last successful response. */
  updatedAt: Accessor<number>;
  /** Fetch now (e.g. after a mutation), resetting the timer. */
  refresh: () => Promise<void>;
  /** Replace data locally (optimistic updates); the next poll overwrites it. */
  mutate: (value: T) => void;
}

export interface PollOptions {
  /**
   * Reactive inputs (filters, route params). When the key changes, data is
   * cleared and fetched immediately. `fn` itself is not tracked.
   */
  key?: Accessor<unknown>;
  /** Name used for the live indicator and toast dedupe. */
  name?: string;
  /**
   * Secondary data (e.g. a trace tail): failures neither toast nor flip the
   * live indicator; read `error()` to render them.
   */
  background?: boolean;
}

/**
 * `createPoll((signal) => api.overview({ signal, silent: true }), 3000)`.
 * `fn` receives an AbortSignal that fires on cleanup/key change; pass
 * `silent: true` so failures go through the poll's own error handling.
 */
export function createPoll<T>(fn: (signal: AbortSignal) => Promise<T>, ms: number, options: PollOptions = {}): Poll<T> {
  const [data, setData] = createSignal<T>();
  const [error, setError] = createSignal<ApiError>();
  const [loading, setLoading] = createSignal(true);
  const [updatedAt, setUpdatedAt] = createSignal(0);
  const health = options.background ? null : healthSource(options.name ?? "poll");
  let timer = 0;
  let controller: AbortController | null = null;
  let generation = 0;
  let failing = false;
  let disposed = false;

  const schedule = () => {
    window.clearTimeout(timer);
    if (disposed || document.hidden) return;
    timer = window.setTimeout(() => void tick(), ms);
  };

  const tick = async (): Promise<void> => {
    window.clearTimeout(timer);
    controller?.abort();
    const ctrl = new AbortController();
    controller = ctrl;
    const gen = generation;
    try {
      const value = await fn(ctrl.signal);
      if (gen !== generation || disposed) return;
      batch(() => {
        setData(() => value);
        setError(undefined);
        setLoading(false);
        setUpdatedAt(Date.now());
      });
      failing = false;
      health?.ok();
    } catch (cause) {
      if (ctrl.signal.aborted || gen !== generation || disposed) return;
      const err = cause instanceof ApiError ? cause : new ApiError(0, String(cause));
      batch(() => {
        setError(err);
        setLoading(false);
      });
      // A 404 is the server's answer (the thing is gone), not a broken link; the page says so itself.
      if (!health || err.status === 404) return schedule();
      health.fail();
      if (!failing) {
        failing = true;
        notify(`poll:${options.name ?? "poll"}`, "Connection problem", {
          tone: "purple",
          description: `${options.name ?? "Live data"}: ${err.detail}. Retrying…`,
        });
      }
    } finally {
      if (controller === ctrl) controller = null;
    }
    if (gen === generation) schedule();
  };

  const onVisibility = () => {
    if (document.hidden) {
      window.clearTimeout(timer);
      controller?.abort();
    } else {
      void tick();
    }
  };
  document.addEventListener("visibilitychange", onVisibility);

  if (options.key) {
    createEffect(
      on(options.key, () => {
        generation++;
        batch(() => {
          setData(undefined);
          setLoading(true);
          setError(undefined);
        });
        void tick();
      }),
    );
  } else {
    void tick();
  }

  onCleanup(() => {
    disposed = true;
    window.clearTimeout(timer);
    controller?.abort();
    document.removeEventListener("visibilitychange", onVisibility);
    health?.release();
  });

  return {
    data,
    error,
    loading,
    updatedAt,
    refresh: tick,
    mutate: (value) => setData(() => value),
  };
}

/** A ticking clock (epoch ms) for live elapsed times; pauses while hidden. */
export function createNow(ms = 1000): Accessor<number> {
  const [now, setNow] = createSignal(Date.now());
  const id = window.setInterval(() => {
    if (!document.hidden) setNow(Date.now());
  }, ms);
  onCleanup(() => window.clearInterval(id));
  return now;
}
