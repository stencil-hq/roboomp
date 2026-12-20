import { describe, expect, test } from "bun:test";
import type { RunSummary } from "../../api/types";
import { appendPage, mergeFirstPage, parseRunFilters, runFiltersToQuery, runFiltersToSearch } from "./filters";

const run = (id: string, received: string) => ({ delivery_id: id, received_at: received }) as RunSummary;

describe("run filters", () => {
  test("deep links: ?state=failed and ?state=running parse to one chip", () => {
    expect(parseRunFilters({ state: "failed" }).states).toEqual(["failed"]);
    expect(parseRunFilters({ state: "running" })).toEqual({ repo: "", states: ["running"], kind: "", q: "", skipped: false });
  });

  test("state=skipped turns the switch on; unknown states and kinds are dropped", () => {
    const filters = parseRunFilters({ state: "skipped,bogus,done", kind: "nope", skipped: "0" });
    expect(filters).toMatchObject({ states: ["done"], kind: "", skipped: true });
  });

  test("API query: skipped joins explicit states, else include_skipped", () => {
    expect(runFiltersToQuery({ repo: "", states: ["failed", "queued"], kind: "", q: "", skipped: true })).toEqual({
      state: ["queued", "failed", "skipped"],
    });
    expect(runFiltersToQuery({ repo: "a/b", states: [], kind: "review", q: "x", skipped: true })).toEqual({
      repo: "a/b",
      kind: "review",
      q: "x",
      include_skipped: true,
    });
    expect(runFiltersToQuery({ repo: "", states: [], kind: "", q: "", skipped: false })).toEqual({});
  });

  test("URL round trip keeps a canonical state order and drops empty keys", () => {
    const search = runFiltersToSearch({ repo: "", states: ["failed", "running"], kind: "", q: "", skipped: false });
    expect(search).toEqual({ repo: undefined, state: "running,failed", kind: undefined, q: undefined, skipped: undefined });
    expect(parseRunFilters(search as Record<string, string | undefined>).states).toEqual(["running", "failed"]);
  });
});

describe("page merge", () => {
  const older = [run("c", "2026-12-20T10:00:00Z"), run("d", "2026-12-20T09:00:00Z")];
  const firstOld = [run("a", "2026-12-20T12:00:00Z"), run("b", "2026-12-20T11:00:00Z")];

  test("without loaded pages the first page replaces everything", () => {
    const fresh = { runs: [run("z", "2026-12-20T13:00:00Z"), firstOld[0]], next_cursor: "x" };
    expect(mergeFirstPage([...firstOld, ...older], fresh, false).map((r) => r.delivery_id)).toEqual(["z", "a"]);
  });

  test("a new run keeps the pushed-out row and the loaded pages", () => {
    const fresh = { runs: [run("z", "2026-12-20T13:00:00Z"), firstOld[0]], next_cursor: "x" };
    expect(mergeFirstPage([...firstOld, ...older], fresh, true).map((r) => r.delivery_id)).toEqual(["z", "a", "b", "c", "d"]);
  });

  test("a row inside the first page's span that vanished no longer matches and is dropped", () => {
    const fresh = { runs: [firstOld[0], run("c", "2026-12-20T10:00:00Z")], next_cursor: "x" };
    expect(mergeFirstPage([...firstOld, ...older], fresh, true).map((r) => r.delivery_id)).toEqual(["a", "c", "d"]);
  });

  test("a complete first page (no cursor) is the whole result", () => {
    expect(mergeFirstPage([...firstOld, ...older], { runs: [firstOld[0]], next_cursor: null }, true)).toHaveLength(1);
  });

  test("appendPage skips duplicates", () => {
    expect(appendPage(firstOld, [firstOld[1], ...older]).map((r) => r.delivery_id)).toEqual(["a", "b", "c", "d"]);
  });
});
