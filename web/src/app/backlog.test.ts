import { describe, expect, test } from "bun:test";
import { summarizeBacklog } from "./backlog";

const item = (number: number, queued: boolean, reason: string) => ({ number, kind: "issue" as const, title: `#${number}`, queued, reason });

describe("summarizeBacklog", () => {
  test("queued group first, then skip reasons by size, items by number", () => {
    const summary = summarizeBacklog({
      items: [
        item(9, false, "already handled"),
        item(3, true, "triage"),
        item(7, false, "has a run"),
        item(1, true, "review"),
        item(2, false, "already handled"),
      ],
      queued: 2,
      skipped: 3,
    });
    expect(summary.queued).toBe(2);
    expect(summary.skipped).toBe(3);
    expect(summary.groups.map((g) => [g.label, g.items.map((i) => i.number)])).toEqual([
      ["Would queue", [1, 3]],
      ["already handled", [2, 9]],
      ["has a run", [7]],
    ]);
  });

  test("blank reasons share one labelled group; no queue group when nothing queues", () => {
    const summary = summarizeBacklog({ items: [item(4, false, " "), item(5, false, "")], queued: 0, skipped: 2 }, "Queued");
    expect(summary.groups).toHaveLength(1);
    expect(summary.groups[0]).toMatchObject({ key: "skip:no reason given", queued: false });
    expect(summary.groups[0].items).toHaveLength(2);
  });
});
