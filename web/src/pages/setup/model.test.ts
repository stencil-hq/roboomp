import { describe, expect, test } from "bun:test";
import type { LabelPlanEntry } from "../../api/types";
import { fixCopyText, fixParts, labelColor, labelPlan, sectionOf, sortLabelPlan, summarize } from "./model";

test("sectionOf routes doctor ids into the numbered sections", () => {
  expect(sectionOf({ id: "lane:oh-my-pi" })).toBe("config");
  expect(sectionOf({ id: "repos" })).toBe("config");
  expect(sectionOf({ id: "forge:auth" })).toBe("forge");
  expect(sectionOf({ id: "bot_login" })).toBe("forge");
  expect(sectionOf({ id: "gateway:token" })).toBe("runtime");
  expect(sectionOf({ id: "omp" })).toBe("runtime");
  expect(sectionOf({ id: "something-new" })).toBe("runtime");
});

describe("summarize", () => {
  test("counts passing among non-skipped checks and takes the worst tone", () => {
    const s = summarize([{ status: "ok" }, { status: "ok" }, { status: "ok" }, { status: "warn" }, { status: "skip" }]);
    expect(s.text).toBe("3 of 4 passing · 1 skipped");
    expect(s.tone).toBe("purple");
    expect(summarize([{ status: "ok" }, { status: "fail" }, { status: "warn" }]).tone).toBe("red");
  });

  test("all-skipped and empty sections say so instead of 0 of 0", () => {
    expect(summarize([{ status: "skip" }, { status: "skip" }])).toMatchObject({ text: "2 skipped", tone: "neutral" });
    expect(summarize([])).toMatchObject({ text: "no checks", tone: "neutral" });
  });
});

describe("label plan", () => {
  const labels: LabelPlanEntry[] = [
    { name: "question", color: "d876e3", action: "ok" },
    { name: "robomp:working", color: "a86af4", action: "create" },
    { name: "needs-repro", color: "FBCA04", action: "recolor" },
    { name: "answered", color: "0e8a16", action: "create" },
  ];

  test("counts changes and orders creates, recolors, then unchanged", () => {
    expect(labelPlan(labels)).toEqual({ create: 2, recolor: 1, ok: 1, changes: 3 });
    expect(sortLabelPlan(labels).map((l) => l.name)).toEqual(["answered", "robomp:working", "needs-repro", "question"]);
  });

  test("labelColor normalizes forge hex and rejects anything else", () => {
    expect(labelColor("FBCA04")).toBe("#fbca04");
    expect(labelColor("#abc")).toBe("#abc");
    expect(labelColor("red; background:url(x)")).toBeNull();
  });
});

describe("fix instructions", () => {
  test("split prose from backticked commands and copy just the commands", () => {
    const fix = "Sweep the backlog, or run `robomp backlog o/r`.";
    expect(fixParts(fix)).toEqual([
      { text: "Sweep the backlog, or run ", code: false },
      { text: "robomp backlog o/r", code: true },
      { text: ".", code: false },
    ]);
    expect(fixCopyText(fix)).toBe("robomp backlog o/r");
  });

  test("copy the whole instruction when it names no command", () => {
    const fix = "Give the bot account Write access (Settings → Collaborators).";
    expect(fixParts(fix)).toEqual([{ text: fix, code: false }]);
    expect(fixCopyText(fix)).toBe(fix);
  });

  test("an unmatched backtick stays literal prose", () => {
    expect(fixParts("use `foo")).toEqual([{ text: "use `foo", code: false }]);
  });
});
