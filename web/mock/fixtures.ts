// Fixtures for the mock console API, modeled on a real robomp deployment:
// two lanes (oh-my-pi ×4, tern ×2), runs in every state and kind, issue
// indexes, host-tool audit rows, omp session traces and structured logs.
// Deterministic (seeded) so screenshots are stable across restarts.

import type {
  Check,
  LaneInfo,
  LogEntry,
  ReleaseRow,
  RepoItem,
  RepoNote,
  RunState,
  RunSummary,
  ToolCall,
  TraceEntry,
} from "../src/api/types";

export function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const rand = rng(1357);
const pick = <T>(list: readonly T[]): T => list[Math.floor(rand() * list.length)];

export const BOOT = Date.now();
export const iso = (ms: number) => new Date(ms).toISOString().replace("Z", "000Z");
const hex = (n: number) => Array.from({ length: n }, () => Math.floor(rand() * 16).toString(16)).join("");
export const uuid = () => `${hex(8)}-${hex(4)}-11f1-${hex(4)}-${hex(12)}`;

export const OMP = "can1357/oh-my-pi";
export const TERN = "stencil-hq/tern";

export const INSTANCE = {
  brand_name: "roboomp",
  bot_login: "roboomp",
  version: "0.9.4",
  started_at: iso(BOOT - (3 * 86400 + 4 * 3600 + 17 * 60) * 1000),
  forge_web_url: "https://github.com",
  github_mode: "proxy" as const,
};

export const LANE_DEFS: Omit<LaneInfo, "running" | "queued">[] = [
  { name: "oh-my-pi", capacity: 4, repos: [OMP], manifest: "/config/robomp.toml" },
  { name: "tern", capacity: 2, repos: [TERN], manifest: "/config/tern/robomp.toml" },
];

export const laneOf = (repo: string | null) => LANE_DEFS.find((lane) => repo && lane.repos.includes(repo))?.name ?? null;

export const MODELS = ["anthropic/claude-sonnet-4-5", "anthropic/claude-opus-4-5", "openai/gpt-5.1-codex", "google/gemini-3-pro"];

const AUTHORS = ["mkubiak", "zhiyuan-l", "paulsmith", "ariadne-v", "kev1n", "tobi", "oksana-d", "j-carver", "renard", "hikaru-n"];

const OMP_TITLES = [
  "`omp --continue` loses tool results after compaction",
  "Edit tool rejects CRLF files on Windows",
  "Support Ollama as a model provider",
  "LSP diagnostics stall on large monorepos",
  "Session picker crashes when a session file is empty",
  "Add `--json` output to `omp status`",
  "Bash tool leaks env vars into transcript",
  "Thinking tokens counted twice in usage summary",
  "Allow per-project skill directories",
  "`/model` switch drops the system prompt append",
  "Hashline edits fail when a file ends without newline",
  "Docs: explain RPC mode handshake",
  "Grep tool ignores .gitignore in nested repos",
  "Proposal: shareable session links",
  "Web search tool times out behind proxy",
  "Crash on SIGWINCH while streaming",
  "Duplicate: compaction drops tool results",
  "MCP servers restart on every prompt",
  "Read tool shows binary garbage for .pdf",
  "Feature: pin files to context",
];

const TERN_TITLES = [
  "Canvas freezes when pasting 500+ shapes",
  "TestFlight build crashes on launch (iOS 26.2)",
  "Sync conflict banner never clears",
  "Add keyboard shortcut for frame selection",
  "Exported PNG ignores device scale",
  "Arrow labels render under shapes",
  "Offline mode: queued edits replay out of order",
  "Feedback: zoom feels laggy on trackpad",
  "Crash when deleting a page with comments",
  "Docs: self-hosting sync server",
  "Font fallback missing for CJK text",
  "Undo after paste removes wrong shape",
];

const ERRORS = [
  "GateFailed: `cargo test -p omp-core` exited 101 (3 failed)",
  "RpcCommandError: omp exited with status 137 (OOM-killed) during tool call",
  "GitHubError: 403 Resource not accessible by integration (POST /repos/stencil-hq/tern/pulls)",
  "TimeoutError: task exceeded ROBOMP_TASK_TIMEOUT=2700s",
  "GitCommandError: git push rejected (non-fast-forward) on farm/3f9a1c2e/fix-crlf-edits",
  "RuntimeError: model returned empty response after 3 retries (anthropic overloaded_error)",
  "GateFailed: `bun test` exited 1 (canvas/paste.test.ts: 2 failed)",
];

export const CANCELLED = "cancelled by operator";
const SKIP_REASONS = [
  "bot-authored event",
  "repo not in allowlist",
  "event action not routed (labeled)",
  "duplicate delivery",
  "issue_comment without mention",
  CANCELLED,
];

interface KindSpec {
  kind: string;
  event_type: string;
  action: string | null;
  pr: boolean;
}

const KINDS: KindSpec[] = [
  { kind: "triage", event_type: "issues", action: "opened", pr: false },
  { kind: "triage", event_type: "issues", action: "reopened", pr: false },
  { kind: "comment", event_type: "issue_comment", action: "created", pr: false },
  { kind: "pr_comment", event_type: "issue_comment", action: "created", pr: true },
  { kind: "review", event_type: "pull_request", action: "opened", pr: true },
  { kind: "review", event_type: "pull_request", action: "ready_for_review", pr: true },
  { kind: "review_followup", event_type: "pull_request_review_comment", action: "created", pr: true },
  { kind: "refusal", event_type: "pull_request", action: "synchronize", pr: true },
  { kind: "release_ci", event_type: "workflow_run", action: "completed", pr: false },
  { kind: "cleanup", event_type: "issues", action: "closed", pr: false },
  { kind: "other", event_type: "push", action: null, pr: false },
];

export interface MockRun extends Omit<RunSummary, "retryable"> {
  last_error: string | null;
  payload: Record<string, unknown>;
  skip_reason: string | null;
}

/** Like the server: runs that were skipped rather than cancelled cannot be retried. */
export function retryable(run: MockRun): boolean {
  return run.state === "skipped" ? run.skip_reason === CANCELLED : run.state === "done" || run.state === "failed";
}

let issueSeq = { [OMP]: 1180, [TERN]: 402 } as Record<string, number>;

function makeRun(repo: string, state: RunState, receivedMs: number, kindIndex?: number): MockRun {
  const spec = KINDS[kindIndex ?? Math.floor(rand() * (state === "skipped" ? KINDS.length : 9))];
  const titles = repo === OMP ? OMP_TITLES : TERN_TITLES;
  const number = spec.kind === "release_ci" ? null : (issueSeq[repo] -= Math.floor(rand() * 3) + 1);
  const title = number == null ? null : pick(titles);
  const started = state === "queued" || state === "skipped" ? null : receivedMs + (2 + rand() * 40) * 1000;
  const runFor = (90 + rand() * 1500) * 1000;
  const finished = state === "done" || state === "failed" ? (started ?? receivedMs) + runFor : null;
  const error = state === "failed" ? pick(ERRORS) : null;
  const author = pick(AUTHORS);
  const issueKey = number == null ? null : `${repo}#${number}`;
  return {
    delivery_id: uuid(),
    repo,
    issue_key: issueKey,
    number,
    title,
    html_url: number == null ? null : `https://github.com/${repo}/${spec.pr ? "pull" : "issues"}/${number}`,
    kind: spec.kind,
    event_type: spec.event_type,
    action: spec.action,
    state,
    attempts: state === "failed" ? 1 + Math.floor(rand() * 3) : state === "queued" || state === "skipped" ? 0 : 1,
    model: state === "skipped" || state === "queued" ? null : pick(MODELS),
    lane: laneOf(repo),
    received_at: iso(receivedMs),
    started_at: started == null ? null : iso(started),
    finished_at: finished == null ? null : iso(finished),
    duration_seconds: started != null && finished != null ? (finished - started) / 1000 : null,
    error_summary: error,
    issue_state: state === "failed" ? "fixing" : state === "done" ? pick(["opened", "needs_info", "closed", "merged"]) : state === "running" ? "reproducing" : null,
    classification: spec.kind === "triage" && state === "done" ? pick(["bug", "question", "enhancement", "documentation", "duplicate", "invalid"]) : null,
    pr_number: spec.pr && number != null ? number : state === "done" && rand() < 0.3 ? (issueSeq[repo] + 40 + Math.floor(rand() * 20)) : null,
    priority: 0,
    author,
    last_error: error
      ? `Traceback (most recent call last):\n  File "/app/src/robomp/queue.py", line 412, in _run_event\n    await self._dispatch(row)\n  File "/app/src/robomp/tasks.py", line 233, in triage_issue\n    result = await asyncio.to_thread(run_task, inputs)\n  File "/app/src/robomp/worker.py", line 518, in run_task\n    raise ${error.split(":")[0]}(${JSON.stringify(error.split(": ").slice(1).join(": "))})\n${error}`
      : null,
    payload: {
      action: spec.action,
      [spec.pr ? "pull_request" : "issue"]: number == null ? undefined : { number, title, state: "open", user: { login: author, type: "User" }, html_url: `https://github.com/${repo}/issues/${number}`, labels: [] },
      repository: { full_name: repo, private: false, default_branch: "main" },
      sender: { login: author, type: "User" },
      installation: null,
    },
    skip_reason: state === "skipped" ? pick(SKIP_REASONS) : null,
  };
}

export function buildRuns(): MockRun[] {
  const runs: MockRun[] = [];
  const now = Date.now();
  // Running: 3 in oh-my-pi, 1 in tern.
  for (const [repo, n] of [
    [OMP, 3],
    [TERN, 1],
  ] as const) {
    for (let i = 0; i < n; i++) {
      const run = makeRun(repo, "running", now - (60 + rand() * 900) * 1000, i === 0 ? 0 : undefined);
      run.started_at = iso(Date.parse(run.received_at) + 3000);
      run.duration_seconds = null;
      run.model = MODELS[i % MODELS.length];
      runs.push(run);
    }
  }
  // Queued: claim order = priority desc, received asc.
  for (const [repo, n] of [
    [OMP, 4],
    [TERN, 2],
  ] as const) {
    for (let i = 0; i < n; i++) runs.push(makeRun(repo, "queued", now - (10 + i * 40 + rand() * 30) * 1000));
  }
  // History over ~3 days: done/failed, plus a lot of skipped noise.
  for (let i = 0; i < 260; i++) {
    const repo = rand() < 0.68 ? OMP : TERN;
    const age = (300 + rand() * 3 * 86400) * 1000;
    const roll = rand();
    const state: RunState = roll < 0.5 ? "skipped" : roll < 0.9 ? "done" : "failed";
    runs.push(makeRun(repo, state, now - age));
  }
  // Every kind appears at least once in history.
  KINDS.forEach((_, k) => runs.push(makeRun(k % 2 ? TERN : OMP, "done", now - (3600 + k * 1800) * 1000, k)));
  runs.sort((a, b) => Date.parse(b.received_at) - Date.parse(a.received_at));
  return runs;
}

export function buildItems(repo: string, runs: MockRun[]): RepoItem[] {
  const r = rng(repo.length * 97);
  const titles = repo === OMP ? OMP_TITLES : TERN_TITLES;
  const labels = ["bug", "enhancement", "question", "documentation", "needs-repro", "robomp:working", "robomp:answered", "good first issue"];
  const count = repo === OMP ? 64 : 23;
  const out: RepoItem[] = [];
  let number = repo === OMP ? 1192 : 410;
  for (let i = 0; i < count; i++) {
    number -= 1 + Math.floor(r() * 4);
    const isPr = r() < 0.28;
    const key = `${repo}#${number}`;
    const latest = runs.find((run) => run.issue_key === key) ?? null;
    const touched = latest !== null || r() < 0.4;
    const open = r() < 0.86;
    out.push({
      number,
      is_pr: isPr,
      title: titles[Math.floor(r() * titles.length)],
      author: AUTHORS[Math.floor(r() * AUTHORS.length)],
      labels: labels.filter(() => r() < 0.18),
      state: open ? "open" : "closed",
      state_reason: open ? null : r() < 0.5 ? "completed" : "not_planned",
      html_url: `https://github.com/${repo}/${isPr ? "pull" : "issues"}/${number}`,
      updated_at: iso(Date.now() - r() * 20 * 86400 * 1000),
      robomp: touched
        ? {
            state: latest?.issue_state ?? (["new", "opened", "needs_info", "fixing"] as const)[Math.floor(r() * 4)],
            classification: latest?.classification ?? (["bug", "question", "enhancement"] as const)[Math.floor(r() * 3)],
            pr_number: latest?.pr_number ?? null,
            branch: r() < 0.4 ? `farm/${Math.floor(r() * 0xffffffff).toString(16).padStart(8, "0")}/fix-${number}` : null,
          }
        : null,
      latest_run: latest && { ...latest, retryable: retryable(latest) },
    });
  }
  return out;
}

export const RELEASES: Record<string, ReleaseRow[]> = {
  [OMP]: [
    {
      key: `${OMP}@v13.3.0`,
      tag: "v13.3.0",
      version: "13.3.0",
      state: "awaiting_ci",
      current_sha: "8c1f2ad94e0b7c3f5a6d2e1b9c8f7a6e5d4c3b2a",
      rounds: 1,
      last_error: null,
      created_at: iso(Date.now() - 42 * 60 * 1000),
      updated_at: iso(Date.now() - 6 * 60 * 1000),
    },
    {
      key: `${OMP}@v13.2.1`,
      tag: "v13.2.1",
      version: "13.2.1",
      state: "green",
      current_sha: "1d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e",
      rounds: 2,
      last_error: null,
      created_at: iso(Date.now() - 2.1 * 86400 * 1000),
      updated_at: iso(Date.now() - 2 * 86400 * 1000),
    },
    {
      key: `${OMP}@v13.2.0`,
      tag: "v13.2.0",
      version: "13.2.0",
      state: "superseded",
      current_sha: "a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9",
      rounds: 3,
      last_error: "release.yml: build-macos failed (codesign timeout)",
      created_at: iso(Date.now() - 4 * 86400 * 1000),
      updated_at: iso(Date.now() - 2.2 * 86400 * 1000),
    },
  ],
  [TERN]: [],
};

const note = (over: Pick<RepoNote, "id" | "title" | "body"> & Partial<RepoNote>): RepoNote => ({
  repo: OMP,
  kind: "invariant",
  status: "active",
  paths: [],
  symbols: [],
  origin_kind: "recent_regression",
  fix_sha: null,
  culprit_sha: null,
  related_prs: [],
  reinforcements: 1,
  hits: 0,
  superseded_by: null,
  created_at: iso(Date.now() - 5 * 86400 * 1000),
  updated_at: iso(Date.now() - 30 * 3600 * 1000),
  ...over,
});

export const NOTES: Record<string, RepoNote[]> = {
  [OMP]: [
    note({
      id: 31,
      title: "Resolve served effort aliases before selector validation or cap comparison",
      body: "Rule: Picker, mentions and /effort resolve served tiers and explicit aliases before validation/display; reject unsupported input, never clamp it.\nWhy: Raw membership rejects aliases; raw ordering misapplies caps.\nCheck: Cover alias/rejection across selectors and above-cap revive.",
      paths: ["packages/coding-agent/src/session/model-controls.ts", "packages/coding-agent/src/task/executor.ts", "packages/coding-agent/src/task/persisted-revive.ts", "packages/catalog/src/model-thinking.ts"],
      symbols: ["ModelControls.restoreThinkingLevel", "thinkingLevelCeiling", "resolveEffortCeilingForModel", "clampThinkingLevelToCeiling"],
      origin_kind: "cross_layer_invariant",
      fix_sha: "575bbe2640f625dcdbb1e5d5b8f5acdcc7f094b9",
      culprit_sha: "b4245732f107cfab124e540ab7d5ec4a6a426988",
      reinforcements: 3,
      hits: 22,
    }),
    note({
      id: 4,
      kind: "sibling_checklist",
      title: "Shell read-ahead: builtin reads and seeks must recall unread pipe bytes on every OS",
      body: "Rule: Recall read-ahead before any builtin reads or seeks stdin.\nCheck: unix and windows pumps, heredocs, `read` in loops.",
      paths: ["crates/shell/src/sys/pump.rs", "crates/shell/src/"],
      fix_sha: "85294b26b6c1d5e0f7a89b3c2d4e6f8091a2b3c4",
      related_prs: [24432, 24054],
      reinforcements: 2,
      hits: 32,
    }),
    note({ id: 9, kind: "pitfall", status: "superseded", superseded_by: 31, title: "Compare effort caps on the served ladder", body: "Rule: Never compare raw effort names.", paths: ["packages/catalog/src/model-thinking.ts"], hits: 3 }),
    note({ id: 7, kind: "review_lesson", status: "stale", title: "Keep the legacy session index in sync", body: "Rule: Write both indexes in one transaction.", paths: ["packages/coding-agent/src/session/legacy-index.ts"] }),
  ],
};

// ─── Trace script ───

const TOOL_STEPS: { name: string; args: (run: MockRun) => unknown; result: string; error?: boolean }[] = [
  { name: "read", args: () => ({ path: "packages/coding-agent/src/session/compaction.ts", limit: 200 }), result: "export async function compactSession(session: Session, opts: CompactOptions) {\n  const keep = selectKeptMessages(session.messages, opts.budget);\n  …" },
  { name: "grep", args: () => ({ pattern: "toolResult", path: "packages/coding-agent/src" }), result: "src/session/compaction.ts:88:    if (m.role === 'toolResult') continue;\nsrc/session/serialize.ts:41:  toolResult: ToolResultMessage" },
  { name: "bash", args: () => ({ command: "bun test packages/coding-agent/test/compaction.test.ts" }), result: "✗ keeps tool results paired with their calls\n  expected 4 messages, received 3\n\n 11 pass\n 1 fail", error: true },
  { name: "edit", args: () => ({ path: "packages/coding-agent/src/session/compaction.ts", edits: [{ old: "if (m.role === 'toolResult') continue;", new: "if (m.role === 'toolResult' && !keptCalls.has(m.toolCallId)) continue;" }] }), result: "Applied 1 edit (+1 −1)" },
  { name: "bash", args: () => ({ command: "bun test packages/coding-agent/test/compaction.test.ts" }), result: " 12 pass\n 0 fail\nRan 12 tests across 1 file. [184ms]" },
  { name: "gh_post_comment", args: (run) => ({ issue: run.issue_key, body: "Reproduced on main: compaction drops a `toolResult` whose call survives…" }), result: '{"ok": true, "comment_id": 2716649001}' },
  { name: "gh_add_labels", args: (run) => ({ issue: run.issue_key, labels: ["bug", "robomp:working"] }), result: '{"ok": true}' },
  { name: "run_gates", args: () => ({ gates: ["lint", "test"] }), result: "lint: ok (3.1s)\ntest: ok (41.8s)" },
];

const THOUGHTS = [
  "The report says results vanish after compaction. If compaction keeps the assistant message with the tool call but drops the matching toolResult, the next resume would see a dangling call. Let me find where messages are filtered.",
  "Line 88 skips every toolResult unconditionally. That's the bug: it should keep results whose call is kept. I'll write a failing test first.",
  "Test fails as expected. Minimal fix: track kept call ids and keep their results.",
  "Gates pass. I'll summarize the root cause on the issue and open a PR from the farm branch.",
];

/** Deterministic trace entry `i` (0-based) of a run's session. */
export function traceEntry(run: MockRun, i: number, startMs: number): TraceEntry {
  const stem = `2026-12-20T${run.delivery_id.slice(0, 6)}`;
  const id = `${stem}:${i + 1}`;
  const ts = iso(startMs + i * 2500);
  if (i === 0) {
    return {
      id,
      ts,
      kind: "prompt",
      text: `You are robomp, triaging ${run.issue_key ?? run.repo}: "${run.title ?? "workflow run"}".\n\nRepository policy:\n- gates: lint, test\n- triage labels: bug, question, enhancement, documentation, duplicate, invalid\n\nIssue body:\n> After \`omp --continue\` on a long session, earlier tool results are missing and the model re-runs the same commands…`,
      truncated: true,
      full_length: 18342,
    };
  }
  if (i === 1) return { id, ts, kind: "model_change", model: run.model ?? MODELS[0] };
  const step = (i - 2) % 6;
  const round = Math.floor((i - 2) / 6);
  const tool = TOOL_STEPS[(round * 3 + Math.floor(step / 2)) % TOOL_STEPS.length];
  const callId = `toolu_${run.delivery_id.slice(0, 4)}${i.toString(36)}`;
  switch (step) {
    case 0:
      return { id, ts, kind: "thinking", text: THOUGHTS[round % THOUGHTS.length] };
    case 1:
      return {
        id,
        ts,
        kind: "assistant",
        text: round % 2 ? "Found it — the compaction filter drops tool results whose calls it keeps. Adding a regression test." : "Let me look at how compaction selects which messages survive.",
        usage: { input_tokens: 18000 + i * 900, output_tokens: 220 + i * 7, cost_usd: Number((0.012 * i).toFixed(4)) },
      };
    case 2:
    case 4:
      return { id, ts, kind: "tool_call", tool: { name: tool.name, call_id: callId, args: tool.args(run) } };
    case 3:
    case 5: {
      const prev = TOOL_STEPS[(round * 3 + Math.floor((step - 1) / 2)) % TOOL_STEPS.length];
      // A result answers the call right before it (entry i - 1).
      const answers = `toolu_${run.delivery_id.slice(0, 4)}${(i - 1).toString(36)}`;
      return { id, ts, kind: "tool_result", text: prev.result, result: { call_id: answers, is_error: prev.error === true } };
    }
  }
  return { id, ts, kind: "note", text: "…" };
}

/** Entries available for a run at `now` (running traces grow every 2.5s). */
export function traceLength(run: MockRun, now: number): number {
  if (!run.started_at) return 0;
  const start = Date.parse(run.started_at);
  if (run.state === "running") return Math.max(1, Math.floor((now - start) / 2500) + 1);
  if (run.state === "done") return 2 + 6 * 4;
  if (run.state === "failed") return 2 + 6 * 2 + 1;
  return 0;
}

export function traceFor(run: MockRun, now: number): TraceEntry[] {
  const start = Date.parse(run.started_at ?? run.received_at);
  const n = traceLength(run, now);
  const out: TraceEntry[] = [];
  for (let i = 0; i < n; i++) out.push(traceEntry(run, i, start));
  if (run.state === "failed" && run.last_error) {
    const last = out[out.length - 1];
    out[out.length - 1] = { id: last.id, ts: last.ts, kind: "error", text: run.last_error };
  }
  return out;
}

export function toolCallsFor(run: MockRun): ToolCall[] {
  if (!run.started_at) return [];
  const start = Date.parse(run.started_at);
  return TOOL_STEPS.filter((t) => t.name.startsWith("gh_") || t.name === "run_gates").map((t, i) => ({
    id: 9000 + i,
    tool: t.name,
    args: t.args(run) as Record<string, unknown>,
    result: t.error ? null : { ok: true },
    error: t.error ? "exit 1" : null,
    ts: iso(start + (i + 1) * 47_000),
  }));
}

// ─── Logs ───

const LOGGERS = ["robomp.server", "robomp.queue", "robomp.worker", "robomp.tasks", "robomp.host_tools", "robomp.github_backend", "uvicorn.access"];

export function makeLog(seq: number, ms: number, runs: MockRun[]): LogEntry {
  const r = rng(seq * 7919);
  const run = runs[Math.floor(r() * Math.min(runs.length, 40))];
  const roll = r();
  const fields: Record<string, unknown> = { repo: run.repo, delivery: run.delivery_id };
  if (run.issue_key) fields.issue = run.issue_key;
  let level = "INFO";
  let logger = LOGGERS[Math.floor(r() * LOGGERS.length)];
  let msg: string;
  let exc: string | undefined;
  if (roll < 0.06) {
    level = "ERROR";
    logger = "robomp.queue";
    msg = "task_failed";
    fields.error = pick(ERRORS);
    exc = run.last_error ?? `Traceback (most recent call last):\n  File "/app/src/robomp/worker.py", line 518, in run_task\nRuntimeError: ${fields.error}`;
  } else if (roll < 0.16) {
    level = "WARNING";
    msg = pick(["rate_limited", "gate_retry", "webhook_redelivered", "slot_wait"]);
    fields.retry_after = Math.floor(r() * 60);
  } else if (roll < 0.3) {
    level = "DEBUG";
    msg = pick(["claim_scan", "session_resume", "cache_hit"]);
    fields.elapsed_ms = Math.floor(r() * 40);
  } else {
    msg = pick(["webhook_received", "event_claimed", "worktree_ready", "omp_spawned", "tool_call", "event_done", "labels_applied", "comment_posted"]);
    if (msg === "tool_call") fields.tool = pick(["gh_post_comment", "gh_add_labels", "run_gates", "gh_open_pr"]);
    if (msg === "event_done") fields.duration_s = Number((60 + r() * 900).toFixed(1));
  }
  return { id: String(seq), ts: iso(ms), level, logger, msg, fields, exc };
}

// ─── Setup ───

export function offlineChecks(): Check[] {
  return [
    { id: "config", title: "Manifests load", status: "ok", detail: "2 manifests, 2 lanes, 2 repos" },
    { id: "omp", title: "omp binary", status: "ok", detail: "omp 13.2.1 at /usr/local/bin/omp" },
    { id: "toolchains", title: "Toolchains", status: "ok", detail: "bun 1.3.4, rust 1.92.0, node 24.11.1 (mise)" },
    {
      id: "gateway",
      title: "Model gateway",
      status: "warn",
      detail: "models.yml lists google/gemini-3-pro but no GEMINI_API_KEY is set",
      fix: "Set GEMINI_API_KEY in .env or remove google/gemini-3-pro from [gateway.models] in /config/robomp.toml, then run `robomp provision`.",
    },
    { id: "prompts", title: "Prompt layers", status: "ok", detail: "bundle + /config/prompts (3 fragments)" },
  ];
}

export function repoOfflineChecks(repo: string): Check[] {
  return [
    { id: "profile", title: "Profile resolves", status: "ok", detail: repo === OMP ? "extends builtin:node-bun" : "extends builtin:node-bun + gates.ios" },
    {
      id: "caches",
      title: "Artifact caches",
      status: repo === OMP ? "ok" : "warn",
      detail: repo === OMP ? "2 caches warm" : "node_modules cache cold",
      fix: repo === OMP ? undefined : "docker compose exec robomp robomp cache warm --repo stencil-hq/tern",
    },
  ];
}

export function onlineChecks(): Check[] {
  return [
    { id: "forge_auth", title: "Forge auth", status: "ok", detail: "gh-proxy reachable; token scopes repo, workflow" },
    { id: "bot_login", title: "Bot login", status: "ok", detail: "authenticated as @roboomp" },
    { id: "gateway_online", title: "Gateway reachability", status: "ok", detail: "anthropic, openai reachable (p50 212ms)" },
  ];
}

export function repoOnlineChecks(repo: string): Check[] {
  if (repo === OMP) {
    return [
      { id: "access", title: "Bot access", status: "ok", detail: "push + triage on can1357/oh-my-pi" },
      { id: "webhook", title: "Webhook", status: "ok", detail: "hook 498812331 → https://robomp.example.net/webhook/github · 6 events · last delivery 200" },
      {
        id: "labels",
        title: "Labels",
        status: "warn",
        detail: "2 missing, 1 to recolor",
        fix: "Sync labels from here or run `robomp labels sync --repo can1357/oh-my-pi`.",
        action: "sync_labels",
      },
      { id: "invitation", title: "Invitation", status: "ok", detail: "no pending invitation" },
      {
        id: "backlog",
        title: "Backlog",
        status: "warn",
        detail: "17 open items robomp has never touched",
        fix: "Sweep the backlog to queue triage for them.",
        action: "sweep_backlog",
      },
    ];
  }
  return [
    {
      id: "access",
      title: "Bot access",
      status: "fail",
      detail: "@roboomp has read access only (push required to open PRs)",
      fix: "Grant @roboomp the Write role in stencil-hq/tern → Settings → Collaborators.",
    },
    {
      id: "webhook",
      title: "Webhook",
      status: "fail",
      detail: "no hook targets https://robomp.example.net/webhook/github",
      fix: "Repair it here, or add a webhook with content type JSON, the shared secret and events issues, issue_comment, pull_request, pull_request_review_comment, workflow_run.",
      action: "ensure_webhook",
    },
    { id: "labels", title: "Labels", status: "ok", detail: "taxonomy in sync" },
    {
      id: "invitation",
      title: "Invitation",
      status: "warn",
      detail: "pending invitation from stencil-hq (write)",
      fix: "Accept the invitation so @roboomp gains write access.",
      action: "accept_invitation",
    },
    { id: "backlog", title: "Backlog", status: "ok", detail: "every open item has been handled" },
  ];
}
