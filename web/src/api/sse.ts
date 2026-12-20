// EventSource wrapper with exponential backoff and cursor resume. The browser's
// own auto-reconnect is replaced so retries back off and resume from the last
// seen event id (`?cursor=<id>`, "strictly after"). An `end` event closes the
// stream for good.

import { type Accessor, createEffect, createSignal, on, onCleanup } from "solid-js";
import { requestSessionCheck } from "./auth";
import { healthSource } from "./health";
import { withParam } from "./query";

export type StreamStatus = "connecting" | "open" | "retrying" | "ended" | "closed";

/** Backoff for the n-th consecutive failure (0-based): 1s, 2s, 4s … capped at 30s. */
export function backoffDelay(attempt: number, jitter = 0): number {
  return Math.min(30_000, 1000 * 2 ** Math.max(0, attempt)) + jitter;
}

export interface StreamHandlers {
  /** Named SSE events → handler with the parsed JSON `data`. */
  events: Record<string, (data: unknown) => void>;
  /** Called once the server sends `end` (terminal; no reconnect). */
  onEnd?: () => void;
}

export interface EventStreamOptions extends StreamHandlers {
  /**
   * Endpoint URL without the cursor (see `streams.*`). An accessor reconnects
   * from scratch (cursor reset) whenever it changes, e.g. on filter edits.
   */
  url: string | Accessor<string>;
  /** Resume point for the first connection (e.g. the last entry from a REST page). */
  cursor?: string | null;
  /** Health-indicator name. */
  name?: string;
}

export interface EventStream {
  status: Accessor<StreamStatus>;
  /** Last event id seen (the resume cursor). */
  cursor: () => string | null;
  close: () => void;
}

/**
 * Opens an SSE stream for the owner's lifetime. Handlers receive parsed JSON;
 * events with an `id:` advance the cursor used on reconnect.
 */
export function createEventStream(options: EventStreamOptions): EventStream {
  const [status, setStatus] = createSignal<StreamStatus>("connecting");
  const health = healthSource(options.name ?? "stream");
  let cursor = options.cursor ?? null;
  let source: EventSource | null = null;
  let attempt = 0;
  let timer = 0;
  let stopped = false;

  const shutdown = (final: StreamStatus) => {
    stopped = true;
    window.clearTimeout(timer);
    source?.close();
    source = null;
    setStatus(final);
    health.release();
  };

  const connect = () => {
    if (stopped) return;
    setStatus(attempt === 0 ? "connecting" : "retrying");
    const url = typeof options.url === "function" ? options.url() : options.url;
    const es = new EventSource(cursor ? withParam(url, "cursor", cursor) : url);
    source = es;
    es.onopen = () => {
      attempt = 0;
      setStatus("open");
      health.ok();
    };
    es.onerror = () => {
      if (stopped || source !== es) return;
      es.close();
      source = null;
      health.fail();
      // EventSource hides the status; a 401 (session gone) shows up here, so
      // let the gate re-check the session.
      requestSessionCheck();
      setStatus("retrying");
      timer = window.setTimeout(connect, backoffDelay(attempt++, Math.random() * 400));
    };
    for (const name in options.events) {
      const handler = options.events[name];
      es.addEventListener(name, (event) => {
        const message = event as MessageEvent<string>;
        if (message.lastEventId) cursor = message.lastEventId;
        handler(message.data ? JSON.parse(message.data) : null);
      });
    }
    es.addEventListener("end", () => {
      shutdown("ended");
      options.onEnd?.();
    });
  };

  if (typeof options.url === "function") {
    createEffect(
      on(options.url, (_, previous) => {
        if (previous !== undefined) {
          window.clearTimeout(timer);
          source?.close();
          source = null;
          cursor = null;
          attempt = 0;
        }
        connect();
      }),
    );
  } else {
    connect();
  }
  onCleanup(() => {
    if (!stopped) shutdown("closed");
  });

  return { status, cursor: () => cursor, close: () => shutdown("closed") };
}
