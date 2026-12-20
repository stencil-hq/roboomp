// Backlog sweep result shaping (pure; unit-tested). Groups the items of a
// `POST /api/repos/{repo}/backlog` response: queued items first, then one
// group per skip reason, largest first.

import type { BacklogItem, BacklogResponse } from "../api/types";

export interface BacklogGroup {
  /** Stable group id: "queue" or "skip:<reason>". */
  key: string;
  label: string;
  queued: boolean;
  items: BacklogItem[];
}

export interface BacklogSummary {
  queued: number;
  skipped: number;
  groups: BacklogGroup[];
}

const NO_REASON = "no reason given";

export function summarizeBacklog(response: BacklogResponse, queuedLabel = "Would queue"): BacklogSummary {
  const queued: BacklogItem[] = [];
  const skips = new Map<string, BacklogItem[]>();
  for (const item of response.items) {
    if (item.queued) {
      queued.push(item);
      continue;
    }
    const reason = item.reason.trim() || NO_REASON;
    const list = skips.get(reason);
    if (list) list.push(item);
    else skips.set(reason, [item]);
  }
  const byNumber = (a: BacklogItem, b: BacklogItem) => a.number - b.number;
  const groups: BacklogGroup[] = [];
  if (queued.length) groups.push({ key: "queue", label: queuedLabel, queued: true, items: queued.sort(byNumber) });
  const skipGroups = [...skips.entries()]
    .sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))
    .map(([reason, items]) => ({ key: `skip:${reason}`, label: reason, queued: false, items: items.sort(byNumber) }));
  groups.push(...skipGroups);
  return { queued: queued.length, skipped: response.items.length - queued.length, groups };
}

/** "1 item" / "3 items". */
export function itemCount(n: number, noun = "item"): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}
