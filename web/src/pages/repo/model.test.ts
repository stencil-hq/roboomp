import { describe, expect, test } from "bun:test";
import type { RepoItem } from "../../api/types";
import { fmtBytes, itemsQuery, labelsView, mergeItems, modelPool, parseItemFilters, parseTab, robompBadge, shellJoin, stepCommand, stepConditions } from "./model";

function item(number: number, title = `#${number}`): RepoItem {
  return { number, is_pr: false, title, author: null, labels: [], state: "open", state_reason: null, html_url: "", updated_at: "", robomp: null, latest_run: null };
}

test("parseTab falls back to items for unknown tabs", () => {
  expect(parseTab("config")).toBe("config");
  expect(parseTab("nope")).toBe("items");
  expect(parseTab(undefined)).toBe("items");
});

describe("item filters", () => {
  test("parse unknown values to defaults and trim the search", () => {
    expect(parseItemFilters({ state: "closed", kind: "discussion", q: "  crash " })).toEqual({ state: "open", kind: "all", q: "crash" });
    expect(parseItemFilters({ state: "all", kind: "pr" })).toEqual({ state: "all", kind: "pr", q: "" });
  });

  test("encode only non-default kind and search, plus cursor", () => {
    expect(itemsQuery({ state: "open", kind: "all", q: "" })).toEqual({ state: "open", limit: 100 });
    expect(itemsQuery({ state: "all", kind: "pr", q: "tui" }, "c1", 50)).toEqual({ state: "all", kind: "pr", q: "tui", cursor: "c1", limit: 50 });
  });
});

test("mergeItems keeps the fresh first page and drops items that moved across the page edge", () => {
  const first = [item(9, "fresh"), item(8)];
  const more = [item(8, "stale"), item(7), item(7)];
  expect(mergeItems(first, more).map((i) => [i.number, i.title])).toEqual([
    [9, "fresh"],
    [8, "#8"],
    [7, "#7"],
  ]);
});

test("labelsView caps labels and counts the rest", () => {
  expect(labelsView(["a", "b", "c", "d", "e"])).toEqual({ shown: ["a", "b", "c"], more: 2 });
  expect(labelsView(["a"])).toEqual({ shown: ["a"], more: 0 });
});

test("robompBadge maps known issue states and humanizes others", () => {
  expect(robompBadge({ state: "needs_info", classification: null, pr_number: null, branch: null })).toEqual({ label: "Needs info", tone: "warning" });
  expect(robompBadge({ state: "opened", classification: "bug", pr_number: 3, branch: null })).toEqual({ label: "PR opened", tone: "success" });
  expect(robompBadge({ state: "waiting_on_ci", classification: null, pr_number: null, branch: null })).toEqual({ label: "Waiting on ci", tone: "neutral" });
});

describe("profile rendering", () => {
  test("shellJoin quotes only what the shell would split or expand", () => {
    expect(shellJoin(["bun", "run", "check"])).toBe("bun run check");
    expect(shellJoin(["sh", "-c", "cargo test && echo it's ok"])).toBe(`sh -c 'cargo test && echo it'\\''s ok'`);
    expect(shellJoin(["echo", ""])).toBe("echo ''");
  });

  test("stepCommand prefers the recipe, and conditions list files and scripts", () => {
    expect(stepCommand({ name: "fix", command: [], recipe: "fix", when_files: [] })).toEqual({ text: "fix", recipe: true });
    expect(stepCommand({ name: "t", command: ["bun", "test"], recipe: null, when_files: [] })).toEqual({ text: "bun test", recipe: false });
    expect(stepConditions({ name: "c", command: ["x"], recipe: null, when_files: ["a/**", "b"], when_package_json_script: "check" })).toEqual([
      "if present: a/**, b",
      'package.json script "check"',
    ]);
  });

  test("modelPool splits the comma pool and treats null as the instance default", () => {
    expect(modelPool("openai/gpt-6, anthropic/opus ,")).toEqual(["openai/gpt-6", "anthropic/opus"]);
    expect(modelPool(null)).toEqual([]);
  });

  test("fmtBytes uses binary units", () => {
    expect(fmtBytes(4 * 1024 ** 3)).toBe("4 GiB");
    expect(fmtBytes(1536)).toBe("1.5 KiB");
    expect(fmtBytes(12)).toBe("12 B");
  });
});
