import { expect, test } from "bun:test";
import { parseInjectedConfig } from "./config";
import { qs, withParam } from "./query";
import { backoffDelay } from "./sse";

test("qs drops empty values and comma-joins arrays", () => {
  expect(qs({ repo: "a/b", state: ["queued", "running"], q: "", kind: undefined, include_skipped: false, limit: 50 })).toBe(
    "?repo=a%2Fb&state=queued%2Crunning&include_skipped=false&limit=50",
  );
  expect(qs({ state: [] })).toBe("");
  expect(qs(undefined)).toBe("");
});

test("withParam appends to URLs with or without a query", () => {
  expect(withParam("/api/logs/stream", "cursor", "a:1")).toBe("/api/logs/stream?cursor=a%3A1");
  expect(withParam("/api/logs/stream?level=ERROR", "cursor", "9")).toBe("/api/logs/stream?level=ERROR&cursor=9");
});

test("stream backoff doubles to a 30s cap", () => {
  expect([0, 1, 2, 3, 4, 5, 6].map((n) => backoffDelay(n))).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000]);
});

test("injected config tolerates the raw sentinel and trims the forge URL", () => {
  // Unknown config: assume auth so GET /api/session decides.
  expect(parseInjectedConfig("__ROBOMP_CONFIG__").authEnabled).toBe(true);
  expect(parseInjectedConfig("{nope").brandName).toBe("roboomp");
  const cfg = parseInjectedConfig('{"authEnabled":false,"brandName":"prod","forgeWebUrl":"https://gh.io//"}');
  expect(cfg).toEqual({ authEnabled: false, brandName: "prod", forgeWebUrl: "https://gh.io", releaseSentinelEnabled: false });
});
