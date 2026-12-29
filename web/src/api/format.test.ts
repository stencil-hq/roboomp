import { describe, expect, test } from "bun:test";
import {
  elapsedSeconds,
  fmtClock,
  fmtDuration,
  fmtRelative,
  fmtTimestamp,
  forgeUrl,
  kindLabel,
  parseIssueRef,
  repoPath,
  runTarget,
  runTone,
  wholeAxisTop,
} from "./format";

const NOW = Date.parse("2026-12-20T18:00:00Z");

describe("fmtDuration", () => {
  test("scales units and zero-pads the minor unit", () => {
    expect(fmtDuration(null)).toBe("—");
    expect(fmtDuration(4.25)).toBe("4.3s");
    expect(fmtDuration(42)).toBe("42s");
    expect(fmtDuration(192)).toBe("3m 12s");
    expect(fmtDuration(3600 + 4 * 60)).toBe("1h 04m");
    expect(fmtDuration(2 * 86400 + 3 * 3600)).toBe("2d 3h");
  });

  test("clamps negative clock skew to zero", () => {
    expect(fmtDuration(-3)).toBe("0.0s");
  });
});

describe("relative time", () => {
  test("past and future offsets", () => {
    expect(fmtRelative("2026-12-20T17:59:58Z", NOW)).toBe("just now");
    expect(fmtRelative("2026-12-20T17:59:30Z", NOW)).toBe("30s ago");
    expect(fmtRelative("2026-12-20T17:55:00Z", NOW)).toBe("5m ago");
    expect(fmtRelative("2026-12-20T15:00:00Z", NOW)).toBe("3h ago");
    expect(fmtRelative("2026-12-16T18:00:00Z", NOW)).toBe("4d ago");
    expect(fmtRelative("2026-12-20T18:02:00Z", NOW)).toBe("in 2m");
    expect(fmtRelative(null, NOW)).toBe("—");
  });

  test("elapsed seconds from stored microsecond timestamps", () => {
    expect(elapsedSeconds("2026-12-20T17:59:00.500000Z", NOW)).toBeCloseTo(59.5);
    expect(elapsedSeconds(undefined, NOW)).toBeNull();
  });

  test("UTC clock and timestamp", () => {
    expect(fmtClock("2026-12-20T07:06:05.934000Z")).toBe("07:06:05");
    expect(fmtTimestamp("2026-12-20T17:36:19.934000Z")).toBe("2026-12-20 17:36:19");
    expect(fmtTimestamp("garbage")).toBe("—");
  });
});

describe("run vocabulary", () => {
  test("kind labels cover the backend mapping and humanize unknown kinds", () => {
    expect(kindLabel("pr_comment")).toBe("PR comment");
    expect(kindLabel("review_followup")).toBe("Review follow-up");
    expect(kindLabel("release_ci")).toBe("Release CI");
    expect(kindLabel("future_kind")).toBe("Future kind");
  });

  test("only running is live; waiting and skipped stay neutral", () => {
    expect(runTone("running")).toBe("purple");
    expect(runTone("failed")).toBe("red");
    expect(runTone("done")).toBe("blue");
    expect(runTone("skipped")).toBe("neutral");
    expect(runTone("queued")).toBe("neutral");
  });

  test("run target falls back from issue key to repo to short delivery", () => {
    expect(runTarget({ issue_key: "a/b#3", repo: "a/b", delivery_id: "x" })).toBe("a/b#3");
    expect(runTarget({ issue_key: null, repo: "a/b", delivery_id: "x" })).toBe("a/b");
    expect(runTarget({ issue_key: null, repo: null, delivery_id: "0123456789abcdef" })).toBe("01234567");
  });
});

describe("wholeAxisTop", () => {
  test("every one of the four rules is a whole number", () => {
    expect(wholeAxisTop(5)).toBe(8);
    expect(wholeAxisTop(0)).toBe(4);
    expect(wholeAxisTop(4)).toBe(4);
    expect(wholeAxisTop(50)).toBe(60);
    expect(wholeAxisTop(130)).toBe(140);
    expect(wholeAxisTop(1900)).toBe(2000);
  });
});

describe("issue refs", () => {
  test("parses owner/repo#N and forge URLs", () => {
    expect(parseIssueRef("can1357/oh-my-pi#412")).toEqual({ repo: "can1357/oh-my-pi", number: 412 });
    expect(parseIssueRef(" https://github.com/stencil-hq/tern/issues/88 ")).toEqual({ repo: "stencil-hq/tern", number: 88 });
    expect(parseIssueRef("https://git.example.com/a.b/c-d/pull/7#discussion")).toEqual({ repo: "a.b/c-d", number: 7 });
  });

  test("rejects partial refs", () => {
    expect(parseIssueRef("oh-my-pi#3")).toBeNull();
    expect(parseIssueRef("a/b#0")).toBeNull();
    expect(parseIssueRef("a/b")).toBeNull();
  });

  test("links and routes", () => {
    expect(forgeUrl("https://github.com/", "a/b", 5, true)).toBe("https://github.com/a/b/pull/5");
    expect(repoPath("stencil-hq/tern")).toBe("/repos/stencil-hq/tern");
  });
});
