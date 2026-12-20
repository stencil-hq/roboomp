import { expect, test } from "bun:test";
import { fuzzyMatch, highlightSegments } from "./fuzzy";

test("substring beats scattered subsequence; word starts rank higher", () => {
  const exact = fuzzyMatch("tern", "stencil-hq/tern");
  const scattered = fuzzyMatch("tern", "the event runner");
  expect(exact).not.toBeNull();
  expect(scattered).not.toBeNull();
  expect(exact!.score).toBeGreaterThan(scattered!.score);
  expect(fuzzyMatch("que", "Queue")!.score).toBeGreaterThan(fuzzyMatch("que", "Run queued")!.score);
});

test("non-matching and scattered queries return null", () => {
  expect(fuzzyMatch("xyz", "Overview")).toBeNull();
  expect(fuzzyMatch("oh", "Run online checks")).toBeNull();
  expect(fuzzyMatch("sb", "Sweep backlog")).not.toBeNull();
});

test("highlight segments mark matched characters", () => {
  const match = fuzzyMatch("ovw", "Overview")!;
  expect(highlightSegments("Overview", match.positions)).toEqual([
    { text: "Ov", mark: true },
    { text: "ervie", mark: false },
    { text: "w", mark: true },
  ]);
});
