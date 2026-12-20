import { describe, expect, test } from "bun:test";
import type { RepoSummary } from "../../api/types";
import { coverage, filterRepos, formatSort, nextSort, parseSort, sortRepos } from "./model";

function repo(name: string, over: Partial<RepoSummary> = {}): RepoSummary {
  return {
    repo: name,
    lane: "main",
    manifest: null,
    open_issues: 0,
    open_prs: 0,
    handled: 0,
    queued: 0,
    running: 0,
    done_24h: 0,
    failed_24h: 0,
    last_activity_at: null,
    pr_review_enabled: false,
    release_enabled: false,
    index_synced_at: null,
    ...over,
  };
}

describe("coverage", () => {
  test("is null when nothing is open and clamps above 1", () => {
    expect(coverage(repo("a/b"))).toBeNull();
    expect(coverage(repo("a/b", { open_issues: 3, open_prs: 1, handled: 3 }))).toBe(0.75);
    // handled counts can briefly exceed the index's open count after a sync.
    expect(coverage(repo("a/b", { open_issues: 2, handled: 5 }))).toBe(1);
  });
});

describe("sort encoding", () => {
  test("round-trips and rejects unknown keys", () => {
    expect(parseSort("-failed")).toEqual({ key: "failed", desc: true });
    expect(parseSort("lane")).toEqual({ key: "lane", desc: false });
    expect(parseSort("-bogus")).toEqual({ key: "repo", desc: false });
    expect(parseSort(undefined)).toEqual({ key: "repo", desc: false });
    expect(formatSort({ key: "failed", desc: true })).toBe("-failed");
    expect(formatSort({ key: "repo", desc: false })).toBeUndefined();
  });

  test("a new numeric column starts descending; the same column flips", () => {
    expect(nextSort({ key: "repo", desc: false }, "failed")).toEqual({ key: "failed", desc: true });
    expect(nextSort({ key: "failed", desc: true }, "failed")).toEqual({ key: "failed", desc: false });
    expect(nextSort({ key: "failed", desc: true }, "lane")).toEqual({ key: "lane", desc: false });
  });
});

describe("sortRepos", () => {
  const repos = [
    repo("z/z", { running: 0, queued: 9, last_activity_at: "2026-12-20T10:00:00Z" }),
    repo("a/a", { running: 1, queued: 0, last_activity_at: null }),
    repo("m/m", { running: 0, queued: 0, last_activity_at: "2026-12-20T12:00:00Z" }),
  ];

  test("active puts running work ahead of any queue length", () => {
    expect(sortRepos(repos, { key: "active", desc: true }).map((r) => r.repo)).toEqual(["a/a", "z/z", "m/m"]);
  });

  test("missing timestamps sort last when descending", () => {
    expect(sortRepos(repos, { key: "activity", desc: true }).map((r) => r.repo)).toEqual(["m/m", "z/z", "a/a"]);
  });

  test("does not mutate its input", () => {
    sortRepos(repos, { key: "repo", desc: false });
    expect(repos[0].repo).toBe("z/z");
  });
});

test("filterRepos matches repo or lane, case-insensitively", () => {
  const repos = [repo("can1357/oh-my-pi", { lane: "omp" }), repo("stencil-hq/tern", { lane: "tern" })];
  expect(filterRepos(repos, "OH-MY").map((r) => r.repo)).toEqual(["can1357/oh-my-pi"]);
  expect(filterRepos(repos, "tern").map((r) => r.repo)).toEqual(["stencil-hq/tern"]);
  expect(filterRepos(repos, "  ")).toHaveLength(2);
});
