// Connection health for the topbar live indicator. Every poll and stream
// registers as a source and reports success/failure; the console is "live"
// while at least one source is active and none is failing.

import { createSignal } from "solid-js";

export type Connection = "idle" | "live" | "reconnecting";

const [active, setActive] = createSignal<ReadonlySet<string>>(new Set());
const [failing, setFailing] = createSignal<ReadonlySet<string>>(new Set());
let seq = 0;

function withEntry(set: ReadonlySet<string>, id: string, on: boolean): ReadonlySet<string> {
  if (set.has(id) === on) return set;
  const next = new Set(set);
  if (on) next.add(id);
  else next.delete(id);
  return next;
}

export interface HealthSource {
  ok(): void;
  fail(): void;
  /** Stop counting this source (owner disposed or stream ended). */
  release(): void;
}

export function healthSource(name: string): HealthSource {
  const id = `${name}#${++seq}`;
  return {
    ok() {
      setActive((s) => withEntry(s, id, true));
      setFailing((s) => withEntry(s, id, false));
    },
    fail() {
      setActive((s) => withEntry(s, id, true));
      setFailing((s) => withEntry(s, id, true));
    },
    release() {
      setActive((s) => withEntry(s, id, false));
      setFailing((s) => withEntry(s, id, false));
    },
  };
}

export function connection(): Connection {
  if (failing().size > 0) return "reconnecting";
  return active().size > 0 ? "live" : "idle";
}
