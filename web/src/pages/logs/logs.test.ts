import { describe, expect, test } from "bun:test";
import { qs } from "../../api/query";
import type { LogEntry } from "../../api/types";
import { appendLines, fieldPreview, logFiltersToQuery, logFiltersToSearch, parseLogFilters, prependLines } from "./logs";

const line = (id: number): LogEntry => ({ id: `1:${id}`, ts: "2026-12-20T18:00:00Z", level: "INFO", logger: "robomp", msg: "m", fields: {} });

describe("log filters", () => {
  test("default level is info and stays out of the URL; unknown levels fall back", () => {
    expect(parseLogFilters({}).level).toBe("info");
    expect(parseLogFilters({ level: "WARNING" }).level).toBe("warning");
    expect(parseLogFilters({ level: "verbose" }).level).toBe("info");
    expect(logFiltersToSearch(parseLogFilters({ level: "info", repo: "a/b" }))).toEqual({
      level: undefined,
      logger: undefined,
      repo: "a/b",
      delivery: undefined,
      q: undefined,
    });
  });

  test("query string carries the level and drops empty filters", () => {
    const filters = parseLogFilters({ level: "error", delivery: " d-1 ", q: "boom" });
    expect(qs(logFiltersToQuery(filters))).toBe("?level=error&delivery=d-1&q=boom");
  });
});

describe("log buffer", () => {
  test("append caps from the oldest end and moves the older cursor to the new first line", () => {
    const start = { lines: [line(1), line(2), line(3)], older: "1:0" };
    const next = appendLines(start, [line(4), line(5)], 4);
    expect(next.lines.map((l) => l.id)).toEqual(["1:2", "1:3", "1:4", "1:5"]);
    expect(next.older).toBe("1:2");
    expect(appendLines(start, [line(4)], 4).older).toBe("1:0");
  });

  test("append skips lines replayed after a reconnect", () => {
    const next = appendLines({ lines: [line(1), line(2)], older: null }, [line(2), line(3)]);
    expect(next.lines.map((l) => l.id)).toEqual(["1:1", "1:2", "1:3"]);
  });

  test("prepend puts the older page first and takes its cursor", () => {
    const next = prependLines({ lines: [line(5), line(6)], older: "1:5" }, [line(3), line(4)], "1:3");
    expect(next.lines.map((l) => l.id)).toEqual(["1:3", "1:4", "1:5", "1:6"]);
    expect(next.older).toBe("1:3");
  });
});

describe("fieldPreview", () => {
  test("links delivery, issue and repo values; flattens and caps the rest", () => {
    const parts = fieldPreview({ delivery: "abc", issue: "o/r#12", repo: "o/r", err: "a\nb", n: 3, obj: { x: 1 }, key: "not-an-issue" }, 10);
    expect(parts).toEqual([
      { key: "delivery", value: "abc", href: "/runs/abc" },
      { key: "issue", value: "o/r#12", href: "/runs?q=o%2Fr%2312" },
      { key: "repo", value: "o/r", href: "/repos/o/r" },
      { key: "err", value: "a b", href: undefined },
      { key: "n", value: "3", href: undefined },
      { key: "obj", value: '{"x":1}', href: undefined },
      { key: "key", value: "not-an-is…", href: undefined },
    ]);
  });
});
