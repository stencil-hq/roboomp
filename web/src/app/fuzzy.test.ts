import { expect, test } from "bun:test";
import { fuzzyScore } from "./fuzzy";

test("substring beats scattered subsequence; word starts rank higher", () => {
  const exact = fuzzyScore("tern", "stencil-hq/tern");
  const scattered = fuzzyScore("tern", "the event runner");
  expect(exact).not.toBeNull();
  expect(scattered).not.toBeNull();
  expect(exact!).toBeGreaterThan(scattered!);
  expect(fuzzyScore("que", "Queue")!).toBeGreaterThan(fuzzyScore("que", "Run queued")!);
});

test("non-matching and scattered queries return null", () => {
  expect(fuzzyScore("xyz", "Overview")).toBeNull();
  expect(fuzzyScore("oh", "Run online checks")).toBeNull();
  expect(fuzzyScore("sb", "Sweep backlog")).not.toBeNull();
});
