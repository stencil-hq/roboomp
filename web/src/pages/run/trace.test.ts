import { describe, expect, test } from "bun:test";
import type { TraceEntry } from "../../api/types";
import { appendTrace, emptyTrace, fmtSize, inlineCode, replaceEntry, segmentText, summarizeArgs } from "./trace";

const call = (id: string, callId: string, name = "bash", args: unknown = {}): TraceEntry => ({
  id,
  ts: "2026-12-20T18:00:00Z",
  kind: "tool_call",
  tool: { name, call_id: callId, args },
});
const result = (id: string, callId: string, isError = false): TraceEntry => ({
  id,
  ts: "2026-12-20T18:00:01Z",
  kind: "tool_result",
  text: "out",
  result: { call_id: callId, is_error: isError },
});
const note = (id: string): TraceEntry => ({ id, ts: "2026-12-20T18:00:00Z", kind: "note", text: "n" });

describe("appendTrace", () => {
  test("pairs results with calls by call_id across batches, keeping order and indexes", () => {
    let model = appendTrace(emptyTrace(), [note("s:1"), call("s:2", "a"), call("s:2.1", "b")]);
    model = appendTrace(model, [result("s:3", "b", true), result("s:4", "a")]);
    expect(model.items.map((i) => i.type)).toEqual(["entry", "tool", "tool"]);
    const [, first, second] = model.items;
    expect(first.type === "tool" && first.result?.id).toBe("s:4");
    expect(second.type === "tool" && second.result?.result?.is_error).toBe(true);
    expect(model.toolCount).toBe(2);
  });

  test("replayed ids are ignored and orphan results stay standalone", () => {
    let model = appendTrace(emptyTrace(), [call("s:1", "a"), result("s:2", "a")]);
    model = appendTrace(model, [call("s:1", "a"), result("s:2", "a"), result("s:3", "zzz")]);
    expect(model.items).toHaveLength(2);
    expect(model.items[1]).toMatchObject({ type: "entry", id: "s:3" });
  });

  test("a second result for the same call is not swallowed", () => {
    const model = appendTrace(emptyTrace(), [call("s:1", "a"), result("s:2", "a"), result("s:3", "a")]);
    expect(model.items.map((i) => i.id)).toEqual(["s:1", "s:3"]);
  });

  test("replaceEntry swaps a result inside its tool item", () => {
    const model = appendTrace(emptyTrace(), [call("s:1", "a"), result("s:2", "a")]);
    const next = replaceEntry(model, { ...result("s:2", "a"), text: "full output" });
    const item = next.items[0];
    expect(item.type === "tool" && item.result?.text).toBe("full output");
    expect(model.items[0].type === "tool" && model.items[0].result?.text).toBe("out");
  });
});

describe("summarizeArgs", () => {
  test("lead key first, newlines flattened, others as key=value", () => {
    expect(summarizeArgs({ timeout: 30, command: "cd repo\nls -la" })).toBe("cd repo ls -la  timeout=30");
    expect(summarizeArgs({ only: "value" })).toBe("value");
    expect(summarizeArgs({ a: [1, 2], b: { c: 1 } })).toBe("a=[2]  b={…}");
    expect(summarizeArgs({})).toBe("");
  });

  test("caps the length with an ellipsis", () => {
    const out = summarizeArgs({ command: "x".repeat(500) }, 20);
    expect(out).toHaveLength(20);
    expect(out.endsWith("…")).toBe(true);
  });
});

describe("segmentText / inlineCode", () => {
  test("fenced blocks split out with their language; unclosed fences run to the end", () => {
    expect(segmentText("Intro\n```ts\nconst a = 1;\n```\nAfter `x`.\n~~~\nopen")).toEqual([
      { type: "text", text: "Intro" },
      { type: "code", lang: "ts", text: "const a = 1;" },
      { type: "text", text: "After `x`." },
      { type: "code", lang: "", text: "open" },
    ]);
  });

  test("inline code spans; stray backticks stay literal", () => {
    expect(inlineCode("run `bun test` now ` ok")).toEqual([
      { code: false, text: "run " },
      { code: true, text: "bun test" },
      { code: false, text: " now ` ok" },
    ]);
  });

  test("fmtSize", () => {
    expect(fmtSize(900)).toBe("900 B");
    expect(fmtSize(9014)).toBe("8.8 KB");
    expect(fmtSize(18342)).toBe("18 KB");
  });
});
