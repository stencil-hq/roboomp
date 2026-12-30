// Mock robomp console API (contract §3) for UI work without a backend:
//   bun --cwd=web run dev:mock      # serves :8080 (MOCK_PORT to override)
//   bun --cwd=web run dev           # vite proxies /api here
// State lives in memory; running traces grow every 2.5s, the dispatcher
// finishes/claims runs every ~20s, and SSE endpoints stream the live trace and
// a log tail.
//
// Auth mirrors robomp's console: POST /api/session {token: "mock-token"} sets
// the HttpOnly `robomp_console` cookie; every other /api/* answers 401 without
// it, and mutations also need `X-Robomp-Console: 1` (else 403).
//   MOCK_OPEN=1       no replay token needed: /api/* takes no session
//                     (mutations still need the header)
//   MOCK_AUTOLOGIN=1  GET /api/session (and GET /) issue the cookie, so the
//                     console opens unlocked; "Lock console" still locks it
//                     until the next unlock or a mock restart

import type {
  BacklogResponse,
  ConfigResponse,
  IntakeItem,
  LaneInfo,
  LogEntry,
  OverviewResponse,
  QueueResponse,
  RepoSummary,
  RunState,
  RunSummary,
  SetupResponse,
  IntakeRepoConfig,
  TraceEntry,
} from "../src/api/types";
import {
  buildItems,
  buildRuns,
  CANCELLED,
  INSTANCE,
  iso,
  LANE_DEFS,
  laneOf,
  makeLog,
  MODELS,
  type MockRun,
  NOTES,
  OMP,
  offlineChecks,
  onlineChecks,
  RELEASES,
  repoOfflineChecks,
  repoOnlineChecks,
  retryable,
  TERN,
  toolCallsFor,
  traceFor,
  traceLength,
  uuid,
} from "./fixtures";

const PORT = Number(process.env.MOCK_PORT ?? 8080);
const TOKEN = "mock-token";
const OPEN = Boolean(process.env.MOCK_OPEN);
const AUTOLOGIN = Boolean(process.env.MOCK_AUTOLOGIN);
const COOKIE = "robomp_console";
const SESSION = "mock-session";
// Set by "Lock console" so autologin does not immediately unlock again.
const LOCKED_MARKER = "robomp_mock_locked";

function cookies(request: Request): Map<string, string> {
  const out = new Map<string, string>();
  for (const part of (request.headers.get("cookie") ?? "").split(";")) {
    const at = part.indexOf("=");
    if (at > 0) out.set(part.slice(0, at).trim(), part.slice(at + 1).trim());
  }
  return out;
}

const sessionCookie = (value: string, maxAge: number) => `${COOKIE}=${value}; Path=/; HttpOnly; SameSite=Strict; Max-Age=${maxAge}`;
const issueSession = () => [sessionCookie(SESSION, 30 * 86400), `${LOCKED_MARKER}=; Path=/; Max-Age=0`];

function withCookies(response: Response, values: string[]): Response {
  for (const value of values) response.headers.append("set-cookie", value);
  return response;
}
const REPOS = [OMP, TERN];

const runs: MockRun[] = buildRuns();
const items = new Map(REPOS.map((repo) => [repo, buildItems(repo, runs)]));
const intakeConfigs = new Map<string, IntakeRepoConfig>(
  REPOS.map((repo, idx) => [
    repo,
    {
      repo,
      enabled: idx === 0,
      config_source: idx === 0 ? "ui" : "config",
      url_source: idx === 0 ? "ui" : "none",
      token_source: idx === 0 ? "ui" : "none",
      url_env: "ROBOMP_INTAKE_URL",
      token_env: "ROBOMP_INTAKE_TOKEN",
      url_configured: idx === 0,
      token_configured: idx === 0,
      base_url: idx === 0 ? "https://intake.example.com/v1/demo" : null,
      kinds: ["crash", "performance"],
      poll_interval_seconds: 300,
      heartbeat_interval_seconds: 300,
      lease_seconds: 3600,
      max_inflight: 1,
      draft_pr: false,
      updated_at: idx === 0 ? iso(Date.now() - 15 * 60_000) : null,
      push_enabled: idx === 0,
      push_token_env: "ROBOMP_INTAKE_PUSH_TOKEN",
    },
  ]),
);
const intakeItems: IntakeItem[] = [
  {
    key: `${OMP}#intake:crash:a1b2c3d4e5`,
    repo: OMP,
    kind: "crash",
    delivery_id: runs[0]?.delivery_id ?? "intake-crash-1",
    state: "running",
    lease_until: Math.floor(Date.now() / 1000) + 2700,
    pr_number: null,
    pr_url: null,
    ack_resolution: null,
    ack_note: null,
    target: "macos-arm64",
    version: "1.4.2",
    summary: "app::grid::Grid::resize (src/grid.rs:88:5)",
    event_state: "running",
    last_error: null,
    created_at: iso(Date.now() - 8 * 60_000),
    updated_at: iso(Date.now() - 40_000),
  },
  {
    key: `${OMP}#intake:performance:f0e1d2c3b4`,
    repo: OMP,
    kind: "performance",
    delivery_id: runs[1]?.delivery_id ?? "intake-perf-2",
    state: "done",
    lease_until: Math.floor(Date.now() / 1000) - 300,
    pr_number: 412,
    pr_url: `https://github.com/${OMP}/pull/412`,
    ack_resolution: "pr_opened",
    ack_note: null,
    target: "macos-arm64",
    version: "1.4.2",
    summary: "20.0s trace · 148 KB",
    event_state: "done",
    last_error: null,
    created_at: iso(Date.now() - 90 * 60_000),
    updated_at: iso(Date.now() - 35 * 60_000),
  },
  {
    key: `${TERN}#intake:crash:9988776655`,
    repo: TERN,
    kind: "crash",
    delivery_id: runs[2]?.delivery_id ?? "intake-crash-3",
    state: "dismissed",
    lease_until: Math.floor(Date.now() / 1000) - 7200,
    pr_number: null,
    pr_url: null,
    ack_resolution: "already_fixed",
    ack_note: "Fixed on main in commit 8b3f1a2.",
    target: "linux-x86_64",
    version: "0.9.1",
    summary: "renderer::atlas::evict (src/atlas.rs:142:9)",
    event_state: "done",
    last_error: null,
    created_at: iso(Date.now() - 180 * 60_000),
    updated_at: iso(Date.now() - 150 * 60_000),
  },
];
const logs: LogEntry[] = [];
let logSeq = 0;
for (let i = 0; i < 900; i++) logs.push(makeLog(++logSeq, Date.now() - (900 - i) * 4000, runs));

// ─── Helpers ───

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });
const fail = (status: number, detail: string) => json({ detail }, status);

const summary = (run: MockRun): RunSummary => {
  const { last_error: _e, payload: _p, skip_reason: _s, ...rest } = run;
  const duration =
    run.state === "running" && run.started_at ? (Date.now() - Date.parse(run.started_at)) / 1000 : run.duration_seconds;
  return { ...rest, retryable: retryable(run), duration_seconds: duration };
};

const byId = (id: string) => runs.find((run) => run.delivery_id === id);

function claimOrder(lane: string): MockRun[] {
  return runs
    .filter((run) => run.state === "queued" && run.lane === lane)
    .sort((a, b) => b.priority - a.priority || Date.parse(a.received_at) - Date.parse(b.received_at));
}

function lanes(): LaneInfo[] {
  return LANE_DEFS.map((def) => ({
    ...def,
    running: runs.filter((run) => run.lane === def.name && run.state === "running").length,
    queued: runs.filter((run) => run.lane === def.name && run.state === "queued").length,
  }));
}

function repoSummary(repo: string): RepoSummary {
  const day = Date.now() - 86400_000;
  const mine = runs.filter((run) => run.repo === repo);
  const open = (items.get(repo) ?? []).filter((item) => item.state === "open");
  const finishedSince = (state: RunState) => mine.filter((run) => run.state === state && run.finished_at && Date.parse(run.finished_at) > day).length;
  return {
    repo,
    lane: laneOf(repo),
    manifest: LANE_DEFS.find((lane) => lane.repos.includes(repo))?.manifest ?? null,
    open_issues: open.filter((item) => !item.is_pr).length,
    open_prs: open.filter((item) => item.is_pr).length,
    handled: open.filter((item) => item.robomp || item.latest_run).length,
    queued: mine.filter((run) => run.state === "queued").length,
    running: mine.filter((run) => run.state === "running").length,
    done_24h: finishedSince("done"),
    failed_24h: finishedSince("failed"),
    last_activity_at: mine.find((run) => run.state !== "skipped")?.received_at ?? null,
    pr_review_enabled: repo === OMP,
    release_enabled: repo === OMP,
    index_synced_at: iso(Date.now() - 4 * 60_000),
  };
}

function overview(): OverviewResponse {
  const now = Date.now();
  const day = now - 86400_000;
  const hourStart = Math.floor(now / 3600_000) * 3600_000;
  const throughput = Array.from({ length: 24 }, (_, i) => {
    const from = hourStart - (23 - i) * 3600_000;
    const inHour = (state: RunState) =>
      runs.filter((run) => run.state === state && run.finished_at && Date.parse(run.finished_at) >= from && Date.parse(run.finished_at) < from + 3600_000).length;
    return { hour: iso(from), done: inHour("done"), failed: inHour("failed") };
  });
  const recent = (state: RunState) => runs.filter((run) => run.state === state && Date.parse(run.finished_at ?? run.received_at) > day);
  return {
    now: iso(now),
    counts: {
      queued: runs.filter((run) => run.state === "queued").length,
      running: runs.filter((run) => run.state === "running").length,
      done_24h: recent("done").length,
      failed_24h: recent("failed").length,
      skipped_24h: runs.filter((run) => run.state === "skipped" && Date.parse(run.received_at) > day).length,
      notes: ALL_NOTES.filter((note) => note.status === "active").length,
      intake_active: intakeItems.filter((item) => item.state === "queued" || item.state === "running").length,
    },
    lanes: lanes(),
    running: runs.filter((run) => run.state === "running").map(summary),
    recent_failures: recent("failed").slice(0, 10).map(summary),
    throughput,
    repos: REPOS.map(repoSummary),
  };
}

function setup(online: boolean): SetupResponse {
  return {
    config: {
      files: ["/config/robomp.toml", "/config/tern/robomp.toml"],
      github_mode: INSTANCE.github_mode,
      forge_web_url: INSTANCE.forge_web_url,
      lanes: lanes(),
      problems: [{ severity: "warning", message: "[repos.\"stencil-hq/tern\"].release is set but release.workflow is empty; the sentinel stays off", repo: TERN }],
    },
    checks: online ? [...offlineChecks(), ...onlineChecks()] : offlineChecks(),
    repos: REPOS.map((repo) => ({ repo, checks: online ? [...repoOfflineChecks(repo), ...repoOnlineChecks(repo)] : repoOfflineChecks(repo) })),
  };
}

/** Resolved `RepoProfile.model_dump(mode="json")` as `GET /api/repos/{repo}` returns it (secrets redacted). */
function profile(repo: string): Record<string, unknown> {
  const omp = repo === OMP;
  const step = (name: string, command: string[], extra: Record<string, unknown> = {}) => ({ name, command, recipe: null, when_files: [], ...extra });
  const gate = (name: string, command: string[], extra: Record<string, unknown> = {}) =>
    step(name, command, { on: ["push", "open_pr", "retag"], mutates: false, when_package_json_script: null, timeout: 600, ...extra });
  return {
    enabled: true,
    toolchains: {
      tools: omp ? { bun: "1.3.4", node: "24.11.1", rust: "1.92.0" } : { bun: "1.3.4", node: "24.11.1" },
      rustup: omp,
      prepend_shims: {},
      append_shims: omp ? { python: "python3" } : {},
    },
    agent: { model: omp ? MODELS.slice(0, 3).join(",") : null, provider: null, thinking: omp ? "high" : null },
    maintainers: omp ? ["can1357"] : null,
    reviewer_bots: null,
    prompts_dirs: omp ? ["/config/prompts", "/config/prompts/oh-my-pi"] : ["/config/prompts"],
    prompt_fragments: omp ? { style: "Prefer small, focused PRs. Run `bun run check` before pushing." } : {},
    load_repo_prompt_fragments: !omp,
    workspace: {
      bootstrap: [step("install", ["bun", "install", "--frozen-lockfile"], { when_files: ["bun.lock"], timeout: 300, best_effort: true }), ...(omp ? [] : [{ name: "xcode", command: [], recipe: "xcode-setup", when_files: [], timeout: 900, best_effort: false }])],
      reclaim_dirs: omp ? ["node_modules", "target"] : ["node_modules", "DerivedData"],
      reclaim_max_depth: 4,
      shared_caches: [{ name: "bun", path: "/cache/bun", env: "BUN_INSTALL_CACHE_DIR" }],
      private_caches: omp ? [{ name: "cargo-target", relpath: "target", env: "CARGO_TARGET_DIR" }] : [],
      env: omp ? { NODE_OPTIONS: "<redacted>" } : {},
      home_files: { ".npmrc": "<64 chars>" },
    },
    gates: omp
      ? [gate("check", ["bun", "run", "check"], { when_package_json_script: "check", mutates: true }), gate("test", ["bun", "test"], { timeout: 1200 }), gate("cargo", ["cargo", "test", "--workspace"], { when_files: ["crates/**"], on: ["push", "open_pr"], timeout: 1800 })]
      : [gate("lint", ["bun", "run", "lint"]), { name: "ios", command: [], recipe: "ios-tests", when_files: [], on: ["open_pr"], mutates: false, when_package_json_script: null, timeout: 2400 }],
    artifact_caches: omp
      ? [{ name: "natives", from_repo: false, key_paths: ["crates/", "Cargo.lock"], output_dir: "packages/natives/dist", required_globs: ["*.node"], required_files: [], include_target_triple: true, seed_dir: null, max_entries_per_repo: 8, max_bytes: 4 * 1024 ** 3, build_command: ["bun", "run", "build:natives"], build_timeout: 1800, build_on_miss: true }]
      : [{ name: "app", from_repo: true, key_paths: [], output_dir: "", required_globs: [], required_files: [], include_target_triple: true, seed_dir: null, max_entries_per_repo: 8, max_bytes: 4 * 1024 ** 3, build_command: [], build_timeout: 1800, build_on_miss: false }],
    triage: {
      primary_types: ["bug", "enhancement", "question", "proposal", "documentation", "wontfix", "invalid", "duplicate"],
      auto_pr_types: ["bug", "documentation"],
      priority_required_types: ["bug"],
      priority_labels: ["prio:p0", "prio:p1", "prio:p2", "prio:p3"],
      area_labels: omp ? ["area:tui", "area:agent", "area:natives"] : ["area:ios", "area:web"],
      platform_labels: omp ? ["os:macos", "os:linux", "os:windows"] : [],
      custom_dimensions: omp ? { provider: { prefix: "provider:", parent_label: null, description: "Model provider involved" } } : {},
      triaged_label: "triaged",
      needs_info_label: "needs-info",
      duplicate_label: "duplicate",
    },
    pr_review: {
      enabled: omp,
      skip_bots: ["dependabot"],
      rank_labels: ["review:p0", "review:p1", "review:p2", "review:p3"],
      type_labels: ["feat", "fix", "docs", "refactor", "perf", "test", "chore", "ci", "build"],
      area_labels: null,
      triaged_label: "triaged",
      custom_dimensions: null,
    },
    pr_template: {
      required_sections: ["## Repro", "## Cause", "## Fix", "## Verification"],
      feature_sections: null,
      require_closing_keyword: true,
      branch_prefix: "farm",
    },
    release: { enabled: omp, commit_prefix: "chore: bump version to ", tag_prefix: "v", max_rounds: 5, task_timeout_seconds: 3600, models: omp ? [MODELS[1]] : [] },
    media: { max_image_bytes: 8 * 1024 ** 2 },
    notes: { enabled: true, retro_enabled: omp },
  };
}

const ALL_NOTES = Object.values(NOTES).flat();

/** Repos whose label taxonomy the mock has "synced" (dry runs report no changes afterwards). */
const labelsSynced = new Set<string>();

function page<T>(list: T[], cursor: string | null, limit: number): { slice: T[]; next: string | null } {
  const start = cursor ? Number(cursor) : 0;
  const slice = list.slice(start, start + limit);
  return { slice, next: start + limit < list.length ? String(start + limit) : null };
}

// ─── Simulated dispatcher ───

function tick(): void {
  const now = Date.now();
  for (const def of LANE_DEFS) {
    const running = runs.filter((run) => run.lane === def.name && run.state === "running");
    const oldest = running.sort((a, b) => Date.parse(a.started_at ?? "") - Date.parse(b.started_at ?? ""))[0];
    if (oldest && traceLength(oldest, now) > 40) {
      const failed = Math.random() < 0.2;
      oldest.state = failed ? "failed" : "done";
      oldest.finished_at = iso(now);
      oldest.duration_seconds = (now - Date.parse(oldest.started_at ?? oldest.received_at)) / 1000;
      oldest.issue_state = failed ? "fixing" : "opened";
      if (failed) {
        oldest.error_summary = "GateFailed: `bun test` exited 1 (2 failed)";
        oldest.last_error = `Traceback (most recent call last):\n  File "/app/src/robomp/host_tools.py", line 801, in run_gates\nGateFailed: \`bun test\` exited 1 (2 failed)`;
      }
    }
    const busy = runs.filter((run) => run.lane === def.name && run.state === "running").length;
    const next = claimOrder(def.name)[0];
    if (next && busy < def.capacity) {
      next.state = "running";
      next.started_at = iso(now);
      next.attempts += 1;
      next.model = MODELS[Math.floor(Math.random() * 3)];
      next.issue_state = "reproducing";
    }
  }
  // A fresh webhook now and then keeps the queue non-empty.
  if (Math.random() < 0.5) {
    const template = runs.find((run) => run.kind === "triage" && run.state === "done");
    if (template) {
      runs.unshift({
        ...template,
        delivery_id: uuid(),
        state: "queued",
        attempts: 0,
        model: null,
        received_at: iso(now),
        started_at: null,
        finished_at: null,
        duration_seconds: null,
        error_summary: null,
        last_error: null,
        issue_state: null,
        priority: 0,
      });
    }
  }
}
setInterval(tick, 20_000);
setInterval(() => {
  logs.push(makeLog(++logSeq, Date.now(), runs));
  if (logs.length > 5000) logs.splice(0, logs.length - 5000);
}, 1200);

// ─── SSE ───

const encoder = new TextEncoder();

function sse(start: (send: (event: string, data: unknown, id?: string) => void, close: () => void) => () => void): Response {
  let stop = () => {};
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      let closed = false;
      const send = (event: string, data: unknown, id?: string) => {
        if (closed) return;
        controller.enqueue(encoder.encode(`${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
      };
      const close = () => {
        if (closed) return;
        closed = true;
        stop();
        controller.close();
      };
      const heartbeat = setInterval(() => !closed && controller.enqueue(encoder.encode(": hb\n\n")), 15_000);
      const inner = start(send, close);
      stop = () => {
        clearInterval(heartbeat);
        inner();
      };
    },
    cancel() {
      stop();
    },
  });
  return new Response(stream, { headers: { "content-type": "text/event-stream", "cache-control": "no-store", connection: "keep-alive" } });
}

function traceAfter(entries: TraceEntry[], cursor: string | null): TraceEntry[] {
  if (!cursor) return entries;
  const index = entries.findIndex((entry) => entry.id === cursor);
  return index === -1 ? entries : entries.slice(index + 1);
}

function traceStream(run: MockRun, cursor: string | null): Response {
  return sse((send, close) => {
    let lastId = cursor;
    let state = run.state;
    const flush = () => {
      const fresh = traceAfter(traceFor(run, Date.now()), lastId);
      for (const entry of fresh) {
        send("entry", entry, entry.id);
        lastId = entry.id;
      }
      if (run.state !== state) {
        state = run.state;
        send("state", { state });
      }
      if (run.state !== "running" && run.state !== "queued") {
        send("end", {});
        close();
      }
    };
    flush();
    const timer = setInterval(flush, 1000);
    return () => clearInterval(timer);
  });
}

function logMatches(entry: LogEntry, params: URLSearchParams): boolean {
  const level = params.get("level");
  const logger = params.get("logger");
  const repo = params.get("repo");
  const delivery = params.get("delivery");
  const q = params.get("q")?.toLowerCase();
  if (level && LEVELS.indexOf(entry.level) < LEVELS.indexOf(level.toUpperCase())) return false;
  if (logger && !entry.logger.startsWith(logger)) return false;
  if (repo && entry.fields.repo !== repo) return false;
  if (delivery && entry.fields.delivery !== delivery) return false;
  if (q && !`${entry.msg} ${JSON.stringify(entry.fields)}`.toLowerCase().includes(q)) return false;
  return true;
}
const LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];

function logStream(params: URLSearchParams): Response {
  return sse((send) => {
    let last = Number(params.get("cursor") ?? logs[logs.length - 1]?.id ?? 0);
    const timer = setInterval(() => {
      for (const entry of logs) {
        if (Number(entry.id) <= last) continue;
        last = Number(entry.id);
        if (logMatches(entry, params)) send("log", entry, entry.id);
      }
    }, 500);
    return () => clearInterval(timer);
  });
}

// ─── Router ───

const INDEX = `<!doctype html><html><head><title>roboomp mock</title></head><body><p>roboomp mock API on :${PORT}. Run <code>bun run dev</code> and open the Vite URL.</p><script id="robomp-config" type="application/json">${JSON.stringify(
  { brandName: INSTANCE.brand_name, forgeWebUrl: INSTANCE.forge_web_url, releaseSentinelEnabled: true },
)}</script></body></html>`;

async function body(request: Request): Promise<Record<string, unknown>> {
  try {
    const data: unknown = await request.json();
    return data && typeof data === "object" ? (data as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

async function handle(request: Request): Promise<Response> {
  const url = new URL(request.url);
  const path = decodeURIComponent(url.pathname);
  const params = url.searchParams;
  const method = request.method;

  const jar = cookies(request);
  const autologin = AUTOLOGIN && !jar.has(LOCKED_MARKER);
  if (path === "/") {
    const page = new Response(INDEX, { headers: { "content-type": "text/html" } });
    return autologin ? withCookies(page, issueSession()) : page;
  }
  if (path === "/healthz") return json({ ok: true });

  if (path === "/api/session") {
    if (method === "GET") {
      if (OPEN) return json({ authenticated: true, auth_enabled: false });
      if (jar.get(COOKIE) === SESSION) return json({ authenticated: true, auth_enabled: true });
      if (autologin) return withCookies(json({ authenticated: true, auth_enabled: true }), issueSession());
      return json({ authenticated: false, auth_enabled: true });
    }
    if (method === "POST") {
      if ((await body(request)).token !== TOKEN) return fail(401, "invalid token");
      return withCookies(json({ authenticated: true }), issueSession());
    }
    if (method === "DELETE") {
      return withCookies(json({ authenticated: false }), [sessionCookie("", 0), `${LOCKED_MARKER}=1; Path=/; SameSite=Strict`]);
    }
    return fail(405, "method not allowed");
  }
  if (path.startsWith("/api/")) {
    if (!OPEN && jar.get(COOKIE) !== SESSION) return fail(401, "unauthenticated");
    if (method !== "GET" && request.headers.get("x-robomp-console") !== "1") {
      return fail(403, "requests that change state need X-Robomp-Console: 1");
    }
  }

  // Latency so loading states are visible.
  await Bun.sleep(40 + Math.random() * 80);

  if (path === "/api/config") {
    const body: ConfigResponse = { instance: INSTANCE, lanes: lanes(), repos: REPOS };
    return json(body);
  }
  if (path === "/api/overview") return json(overview());

  if (path === "/api/runs") {
    const states = params.get("state")?.split(",").filter(Boolean) ?? [];
    const includeSkipped = params.get("include_skipped") === "true" || states.includes("skipped");
    const repo = params.get("repo");
    const kind = params.get("kind");
    const q = params.get("q")?.trim().toLowerCase();
    const filtered = runs.filter(
      (run) =>
        (includeSkipped || run.state !== "skipped") &&
        (!states.length || states.includes(run.state)) &&
        (!repo || run.repo === repo) &&
        (!kind || run.kind === kind) &&
        (!q || run.delivery_id.startsWith(q) || run.issue_key?.toLowerCase() === q || run.issue_key?.toLowerCase().includes(q) || run.title?.toLowerCase().includes(q)),
    );
    const { slice, next } = page(filtered, params.get("cursor"), Number(params.get("limit") ?? 50));
    return json({ runs: slice.map(summary), next_cursor: next });
  }

  const runMatch = /^\/api\/runs\/([^/]+)(?:\/(.+))?$/.exec(path);
  if (runMatch) {
    const run = byId(runMatch[1]);
    if (!run) return fail(404, "unknown delivery");
    const rest = runMatch[2];
    if (!rest && method === "GET") {
      return json({
        run: summary(run),
        last_error: run.last_error,
        payload: run.payload,
        issue: run.issue_key
          ? {
              key: run.issue_key,
              state: run.issue_state ?? "new",
              classification: run.classification,
              branch: run.state === "skipped" ? null : `farm/${run.delivery_id.slice(0, 8)}/issue-${run.number}`,
              pr_number: run.pr_number,
              session_dir_present: run.started_at !== null,
              updated_at: run.finished_at ?? run.started_at ?? run.received_at,
            }
          : null,
        related: runs.filter((other) => other.issue_key && other.issue_key === run.issue_key && other !== run).slice(0, 50).map(summary),
        trace_available: run.started_at !== null,
      });
    }
    if (rest === "tools") return json({ calls: toolCallsFor(run) });
    if (rest === "trace") {
      const all = traceFor(run, Date.now());
      const cursor = params.get("cursor");
      const tail = params.get("tail");
      const after = traceAfter(all, cursor);
      const entries = tail ? after.slice(-Number(tail)) : after.slice(0, Number(params.get("limit") ?? 200));
      return json({ entries, next_cursor: entries[entries.length - 1]?.id ?? cursor, live: run.state === "running" || run.state === "queued" });
    }
    if (rest === "trace/stream") return traceStream(run, params.get("cursor") ?? request.headers.get("last-event-id"));
    if (rest?.startsWith("trace/")) {
      const entry = traceFor(run, Date.now()).find((e) => e.id === rest.slice("trace/".length));
      if (!entry) return fail(404, "unknown trace entry");
      return json({ ...entry, truncated: false, text: entry.truncated ? `${entry.text}\n\n${"(full prompt continues) ".repeat(40)}` : entry.text });
    }
    if (method === "POST" && rest === "retry") {
      if (run.state === "queued" || run.state === "running") return fail(409, "run is active");
      if (!retryable(run)) return fail(409, `delivery ${run.delivery_id} was skipped and never ran: ${run.skip_reason}`);
      Object.assign(run, { state: "queued", finished_at: null, started_at: null, duration_seconds: null, error_summary: null });
      return json({ delivery_id: run.delivery_id, state: "queued" });
    }
    if (method === "POST" && rest === "cancel") {
      if (run.state !== "queued" && run.state !== "running") return fail(409, "run is not active");
      run.state = "skipped";
      run.skip_reason = CANCELLED;
      run.finished_at = iso(Date.now());
      return json({ delivery_id: run.delivery_id, state: run.state });
    }
    if (method === "POST" && rest === "promote") {
      if (run.state !== "queued") return fail(409, "only queued runs can be promoted");
      const top = Math.max(0, ...claimOrder(run.lane ?? "").map((other) => other.priority));
      run.priority = top + 1;
      return json({ delivery_id: run.delivery_id, priority: run.priority });
    }
    return fail(405, "method not allowed");
  }

  if (path === "/api/triage" && method === "POST") {
    const issue = String((await body(request)).issue ?? "");
    const match = /([\w.-]+\/[\w.-]+)(?:#|\/issues\/)(\d+)/.exec(issue);
    if (!match) return fail(400, "expected owner/repo#N or an issue URL");
    if (!REPOS.includes(match[1])) return fail(403, `${match[1]} is not served by this instance`);
    const key = `${match[1]}#${match[2]}`;
    if (runs.some((run) => run.issue_key === key && (run.state === "queued" || run.state === "running"))) return fail(409, `${key} already has an active run`);
    const run: MockRun = {
      ...runs.find((r) => r.repo === match[1] && r.kind === "triage")!,
      delivery_id: `manual-${uuid()}`,
      issue_key: key,
      number: Number(match[2]),
      title: `Issue ${key}`,
      state: "queued",
      attempts: 0,
      model: null,
      received_at: iso(Date.now()),
      started_at: null,
      finished_at: null,
      duration_seconds: null,
      error_summary: null,
      last_error: null,
      priority: 0,
    };
    runs.unshift(run);
    return json({ delivery_id: run.delivery_id, state: "queued" });
  }

  if (path === "/api/queue") {
    const body: QueueResponse = {
      lanes: lanes().map((lane) => ({
        lane,
        running: runs.filter((run) => run.lane === lane.name && run.state === "running").map(summary),
        queued: claimOrder(lane.name).map(summary),
      })),
      light: { running: 0, capacity: 2 },
    };
    return json(body);
  }

  if (path === "/api/repos") return json({ repos: REPOS.map(repoSummary) });

  if (path === "/api/notes" && method === "GET") {
    const status = params.get("status") ?? "active";
    const repo = params.get("repo");
    const notes = repo ? (NOTES[repo] ?? []) : ALL_NOTES;
    return json({ notes: notes.filter((note) => status === "all" || note.status === status) });
  }

  const repoMatch = /^\/api\/repos\/([\w.-]+\/[\w.-]+)(?:\/(.+))?$/.exec(path);
  if (repoMatch) {
    const repo = repoMatch[1];
    if (!REPOS.includes(repo)) return fail(404, "repo not served");
    const rest = repoMatch[2];
    if (!rest) return json({ summary: repoSummary(repo), profile: profile(repo), manifest_path: LANE_DEFS.find((l) => l.repos.includes(repo))?.manifest ?? null });
    if (rest === "items") {
      const state = params.get("state") ?? "open";
      const kind = params.get("kind") ?? "all";
      const q = params.get("q")?.toLowerCase();
      const list = (items.get(repo) ?? []).filter(
        (item) =>
          (state === "all" || item.state === "open") &&
          (kind === "all" || (kind === "pr") === item.is_pr) &&
          (!q || item.title.toLowerCase().includes(q) || String(item.number) === q),
      );
      const { slice, next } = page(list, params.get("cursor"), Number(params.get("limit") ?? 100));
      return json({ items: slice, next_cursor: next });
    }
    if (rest === "releases") return json({ releases: RELEASES[repo] ?? [] });
    if (rest === "backlog" && method === "POST") {
      const dryRun = (await body(request)).dry_run !== false;
      await Bun.sleep(900);
      const open = (items.get(repo) ?? []).filter((item) => item.state === "open");
      const out: BacklogResponse["items"] = open.map((item) => {
        const reason = item.robomp ? "already handled" : item.latest_run ? "has a run" : item.labels.includes("robomp:working") ? "robomp label present" : "untouched";
        return { number: item.number, kind: item.is_pr ? "pr" : "issue", title: item.title, queued: reason === "untouched", reason: reason === "untouched" ? (item.is_pr ? "review" : "triage") : reason }; // queued items carry the task, like sweep_backlog
      });
      if (!dryRun) {
        for (const entry of out.filter((e) => e.queued)) {
          const item = open.find((i) => i.number === entry.number)!;
          item.robomp = { state: "queued", classification: null, pr_number: null, branch: null };
          runs.unshift({ ...runs.find((r) => r.repo === repo && r.kind === "triage")!, delivery_id: `backlog-${uuid()}`, issue_key: `${repo}#${item.number}`, number: item.number, title: item.title, state: "queued", attempts: 0, model: null, received_at: iso(Date.now()), started_at: null, finished_at: null, duration_seconds: null, error_summary: null, last_error: null, priority: -1 });
        }
      }
      return json({ items: out, queued: out.filter((e) => e.queued).length, skipped: out.filter((e) => !e.queued).length });
    }
    return fail(404, "not found");
  }

  if (path === "/api/logs") {
    const filtered = logs.filter((entry) => logMatches(entry, params));
    const cursor = params.get("cursor");
    const limit = Number(params.get("limit") ?? 200);
    const end = cursor ? filtered.findIndex((entry) => entry.id === cursor) : filtered.length;
    const startIndex = Math.max(0, (end === -1 ? filtered.length : end) - limit);
    const slice = filtered.slice(startIndex, end === -1 ? filtered.length : end);
    return json({ entries: slice, next_cursor: startIndex > 0 ? slice[0]?.id ?? null : null });
  }
  if (path === "/api/logs/stream") return logStream(params);

  if (path === "/api/setup" && method === "GET") return json(setup(false));
  if (path === "/api/setup/check" && method === "POST") {
    await Bun.sleep(1200);
    return json(setup(true));
  }
  const labelMatch = /^\/api\/setup\/repos\/([\w.-]+\/[\w.-]+)\/(labels|webhook)$/.exec(path);
  if (labelMatch && method === "POST") {
    if (labelMatch[2] === "labels") {
      // Like labels_sync: a dry run reports the diff, a real run reports what it did; afterwards everything is ok.
      const dryRun = (await body(request)).dry_run !== false;
      const synced = labelsSynced.has(labelMatch[1]);
      const change = (action: "create" | "recolor") => (synced ? ("ok" as const) : action);
      const labels = [
        { name: "bug", color: "d73a4a", action: "ok" as const },
        { name: "question", color: "d876e3", action: "ok" as const },
        { name: "triaged", color: "0e8a16", action: change("create") },
        { name: "needs-info", color: "fbca04", action: change("recolor") },
        { name: "prio:p1", color: "e99695", action: change("create") },
        { name: "area:tui", color: "1d76db", action: "ok" as const },
      ];
      if (!dryRun) labelsSynced.add(labelMatch[1]);
      return json({ labels });
    }
    if (labelMatch[1] === TERN) return fail(501, "ROBOMP_PUBLIC_URL is not set; roboomp does not know its webhook URL");
    return json({ hook: { id: 498812331, url: "https://robomp.example.net/webhook/github", events: ["issues", "issue_comment", "pull_request", "pull_request_review_comment", "workflow_run"], active: true } });
  }
  if (path === "/api/setup/invitations/accept" && method === "POST") {
    const repo = String((await body(request)).repo ?? "");
    if (!REPOS.includes(repo)) return fail(403, "repo not in allowlist");
    return json({ accepted: repo === TERN });
  }

  if (path === "/api/setup/intake" && method === "GET") {
    return json({ repos: REPOS.map((repo) => intakeConfigs.get(repo)!) });
  }
  const intakeTestMatch = /^\/api\/setup\/intake\/([\w.-]+\/[\w.-]+)\/test$/.exec(path);
  if (intakeTestMatch && method === "POST") {
    const repo = intakeTestMatch[1];
    if (!REPOS.includes(repo)) return fail(404, "repo not served");
    const data = await body(request);
    const cur = intakeConfigs.get(repo)!;
    const url = String(data.base_url ?? cur.base_url ?? "").trim();
    const hasTok = Boolean(String(data.token ?? "").trim()) || cur.token_configured;
    if (!url || !hasTok) return fail(400, "base_url and bearer token are required");
    return json({ ok: true, status: 409, detail: "Connected and authenticated (no items claimed)." });
  }
  const intakeRepoMatch = /^\/api\/setup\/intake\/([\w.-]+\/[\w.-]+)$/.exec(path);
  if (intakeRepoMatch) {
    const repo = intakeRepoMatch[1];
    if (!REPOS.includes(repo)) return fail(404, "repo not served");
    const cur = intakeConfigs.get(repo)!;
    if (method === "POST") {
      const data = await body(request);
      const nextUrl = data.clear_url ? null : typeof data.base_url === "string" ? data.base_url.trim() || null : cur.base_url;
      const nextHasTok = data.clear_token ? false : Boolean(String(data.token ?? "").trim()) || cur.token_configured;
      const updated: IntakeRepoConfig = {
        ...cur,
        enabled: Boolean(data.enabled),
        config_source: "ui",
        base_url: nextUrl,
        url_source: nextUrl ? "ui" : "none",
        url_configured: Boolean(nextUrl),
        token_source: nextHasTok ? "ui" : "none",
        token_configured: nextHasTok,
        kinds: Array.isArray(data.kinds) && data.kinds.length ? data.kinds : ["crash", "performance"],
        poll_interval_seconds: Number(data.poll_interval_seconds ?? cur.poll_interval_seconds),
        heartbeat_interval_seconds: Number(data.heartbeat_interval_seconds ?? cur.heartbeat_interval_seconds),
        lease_seconds: Number(data.lease_seconds ?? cur.lease_seconds),
        max_inflight: Number(data.max_inflight ?? cur.max_inflight),
        draft_pr: Boolean(data.draft_pr),
        updated_at: iso(Date.now()),
      };
      intakeConfigs.set(repo, updated);
      return json({ repo: updated });
    }
    if (method === "DELETE") {
      const reset: IntakeRepoConfig = {
        ...cur,
        enabled: false,
        config_source: "config",
        base_url: null,
        url_source: "none",
        url_configured: false,
        token_source: "none",
        token_configured: false,
        updated_at: null,
      };
      intakeConfigs.set(repo, reset);
      return json({ repo: reset });
    }
  }

  if (path === "/api/intake" && method === "GET") {
    const repoFilter = params.get("repo");
    const kindFilter = params.get("kind");
    const stateFilter = params.get("state");
    const filtered = intakeItems.filter(
      (item) =>
        (!repoFilter || item.repo === repoFilter) &&
        (!kindFilter || item.kind === kindFilter) &&
        (!stateFilter || (stateFilter === "active" ? item.state === "queued" || item.state === "running" : item.state === stateFilter)),
    );
    const active = intakeItems.filter((i) => i.state === "queued" || i.state === "running").length;
    return json({
      summary: {
        active,
        queued: intakeItems.filter((i) => i.state === "queued").length,
        running: intakeItems.filter((i) => i.state === "running").length,
        pending_ack: intakeItems.filter((i) => i.state === "pending_ack").length,
        done: intakeItems.filter((i) => i.state === "done").length,
        dismissed: intakeItems.filter((i) => i.state === "dismissed").length,
        released: intakeItems.filter((i) => i.state === "released").length,
        prs_opened: intakeItems.filter((i) => Boolean(i.pr_url)).length,
      },
      repos: REPOS.map((repo) => {
        const cfg = intakeConfigs.get(repo)!;
        return {
          repo,
          enabled: cfg.enabled,
          config_source: cfg.config_source,
          url_configured: cfg.url_configured,
          token_configured: cfg.token_configured,
          kinds: cfg.kinds,
          max_inflight: cfg.max_inflight,
          active: intakeItems.filter((i) => i.repo === repo && (i.state === "queued" || i.state === "running")).length,
          poll_interval_seconds: cfg.poll_interval_seconds,
          last_poll_at: cfg.enabled ? iso(Date.now() - 45_000) : null,
          last_error: null,
          last_claimed: cfg.enabled ? 1 : 0,
        };
      }),
      items: filtered,
    });
  }
  if (path === "/api/intake/poll" && method === "POST") {
    await Bun.sleep(300);
    return json({ queued: 0 });
  }

  return fail(404, "not found");
}

Bun.serve({ port: PORT, idleTimeout: 0, fetch: handle });
console.log(
  `roboomp mock API on http://127.0.0.1:${PORT}  (replay token: ${TOKEN}${AUTOLOGIN ? ", autologin" : ""})`,
);
