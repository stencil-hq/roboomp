// Wire types for robomp's console API (contract §3). snake_case, ISO-8601 UTC
// timestamps as stored, durations in float seconds.

export type RunState = "queued" | "running" | "done" | "failed" | "skipped";

export type RunKind =
  | "triage"
  | "comment"
  | "pr_comment"
  | "review"
  | "review_followup"
  | "refusal"
  | "release_ci"
  | "crash"
  | "performance"
  | "digest"
  | "cleanup"
  | "other";

export interface RunSummary {
  delivery_id: string;
  repo: string | null;
  /** "owner/repo#N" */
  issue_key: string | null;
  number: number | null;
  title: string | null;
  html_url: string | null;
  /** Backend-owned mapping from event_type + action (see RunKind); unknown kinds render verbatim. */
  kind: string;
  event_type: string;
  action: string | null;
  state: RunState;
  /** It ran, or an operator cancelled it while queued. False for events the bot chose to skip. */
  retryable: boolean;
  attempts: number;
  model: string | null;
  lane: string | null;
  received_at: string;
  started_at: string | null;
  finished_at: string | null;
  /** finished-started, or now-started while running. */
  duration_seconds: number | null;
  /** First meaningful line of last_error, ≤200 chars. */
  error_summary: string | null;
  issue_state: string | null;
  classification: string | null;
  pr_number: number | null;
  /** Higher = sooner. */
  priority: number;
  author: string | null;
}

export interface LaneInfo {
  name: string;
  capacity: number;
  repos: string[];
  running: number;
  queued: number;
  manifest: string | null;
}

export interface RepoSummary {
  repo: string;
  lane: string | null;
  manifest: string | null;
  open_issues: number;
  open_prs: number;
  handled: number;
  queued: number;
  running: number;
  done_24h: number;
  failed_24h: number;
  last_activity_at: string | null;
  pr_review_enabled: boolean;
  release_enabled: boolean;
  index_synced_at: string | null;
}

// ─── /api/session ───

export interface SessionResponse {
  authenticated: boolean;
  /** Only in GET: false means the console is open, so there is no session to lock. */
  auth_enabled?: boolean;
}

// ─── GET /api/config ───

export interface InstanceInfo {
  brand_name: string;
  bot_login: string;
  version: string;
  started_at: string;
  forge_web_url: string;
  github_mode: "proxy" | "pat";
}

export interface ConfigResponse {
  instance: InstanceInfo;
  lanes: LaneInfo[];
  repos: string[];
}

// ─── GET /api/overview ───

export interface OverviewCounts {
  queued: number;
  running: number;
  done_24h: number;
  failed_24h: number;
  skipped_24h: number;
  /** Active institutional-memory notes. */
  notes: number;
  /** Queued or running pull-based intake items. */
  intake_active?: number;
}

export interface ThroughputBucket {
  hour: string;
  done: number;
  failed: number;
}

export interface OverviewResponse {
  now: string;
  counts: OverviewCounts;
  lanes: LaneInfo[];
  running: RunSummary[];
  /** ≤10 failed in 24h whose issue is not terminal. */
  recent_failures: RunSummary[];
  /** 24 hourly buckets by finished_at, oldest first. */
  throughput: ThroughputBucket[];
  repos: RepoSummary[];
}

// ─── Runs ───

export interface RunsQuery {
  repo?: string;
  /** Comma-joined on the wire. */
  state?: RunState[];
  kind?: string;
  q?: string;
  include_skipped?: boolean;
  cursor?: string;
  limit?: number;
}

export interface RunsResponse {
  runs: RunSummary[];
  next_cursor: string | null;
}

export interface RunIssue {
  key: string;
  state: string;
  classification: string | null;
  branch: string | null;
  pr_number: number | null;
  session_dir_present: boolean;
  updated_at: string;
}

export interface RunDetailResponse {
  run: RunSummary;
  last_error: string | null;
  payload: Record<string, unknown>;
  issue: RunIssue | null;
  /** Same issue_key, newest first, ≤50. */
  related: RunSummary[];
  trace_available: boolean;
}

export interface ToolCall {
  id: string | number;
  tool: string;
  args: Record<string, unknown>;
  result: Record<string, unknown> | null;
  error: string | null;
  ts: string;
}

export interface ToolsResponse {
  calls: ToolCall[];
}

export type TraceKind = "prompt" | "assistant" | "thinking" | "tool_call" | "tool_result" | "model_change" | "note" | "error";

export interface TraceEntry {
  /** Stable "<session-file-stem>:<line>"; also the stream/list resume cursor. */
  id: string;
  ts: string;
  kind: TraceKind;
  text?: string;
  truncated?: boolean;
  full_length?: number;
  tool?: { name: string; call_id: string; args: unknown };
  result?: { call_id: string; is_error: boolean };
  usage?: { input_tokens?: number; output_tokens?: number; cost_usd?: number };
  model?: string;
}

export interface TraceQuery {
  /** Resume strictly after this TraceEntry.id. */
  cursor?: string;
  limit?: number;
  /** Return only the last N entries (oldest first). */
  tail?: number;
}

export interface TraceResponse {
  entries: TraceEntry[];
  /** Resume point (id of the last returned entry, or the incoming cursor); not an end marker. */
  next_cursor: string | null;
  /** More entries may still arrive. */
  live: boolean;
}

export interface RunMutationResponse {
  delivery_id: string;
  state: RunState;
}

export interface PromoteResponse {
  delivery_id: string;
  priority: number;
}

// ─── Queue ───

export interface QueueLane {
  lane: LaneInfo;
  running: RunSummary[];
  /** Claim order. */
  queued: RunSummary[];
}

export interface QueueResponse {
  lanes: QueueLane[];
  /** Slots for triage and PR reviews; they take no lane capacity. */
  light: { running: number; capacity: number };
}

// ─── Repos ───

export interface ReposResponse {
  repos: RepoSummary[];
}

export interface RepoDetailResponse {
  summary: RepoSummary;
  /** Resolved RepoProfile as JSON, secrets excluded. */
  profile: Record<string, unknown>;
  manifest_path: string | null;
}

export interface RepoItemRobomp {
  state: string;
  classification: string | null;
  pr_number: number | null;
  branch: string | null;
}

export interface RepoItem {
  number: number;
  is_pr: boolean;
  title: string;
  author: string | null;
  labels: string[];
  state: string;
  state_reason: string | null;
  html_url: string;
  updated_at: string;
  robomp: RepoItemRobomp | null;
  latest_run: RunSummary | null;
}

export interface RepoItemsQuery {
  state?: "open" | "all";
  kind?: "issue" | "pr" | "all";
  q?: string;
  cursor?: string;
  limit?: number;
}

export interface RepoItemsResponse {
  items: RepoItem[];
  next_cursor: string | null;
}

export interface ReleaseRow {
  key: string;
  tag: string;
  version: string;
  state: string;
  current_sha: string | null;
  rounds: number;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface ReleasesResponse {
  releases: ReleaseRow[];
}

/** One institutional-memory note (db.RepoNoteRow). */
export interface RepoNote {
  id: number;
  repo: string;
  kind: "invariant" | "sibling_checklist" | "pitfall" | "review_lesson";
  status: "active" | "superseded" | "stale" | "graduated";
  title: string;
  body: string;
  paths: string[];
  symbols: string[];
  origin_kind: string;
  fix_sha: string | null;
  culprit_sha: string | null;
  related_prs: number[];
  reinforcements: number;
  hits: number;
  superseded_by: number | null;
  created_at: string;
  updated_at: string;
}

export interface NotesResponse {
  notes: RepoNote[];
}

export interface BacklogItem {
  number: number;
  kind: "issue" | "pr";
  title: string;
  queued: boolean;
  reason: string;
}

export interface BacklogResponse {
  items: BacklogItem[];
  queued: number;
  skipped: number;
}

// ─── Logs ───

export interface LogEntry {
  /** Cursor-able. */
  id: string;
  ts: string;
  level: string;
  logger: string;
  msg: string;
  fields: Record<string, unknown>;
  exc?: string;
}

export interface LogsQuery {
  level?: string;
  logger?: string;
  repo?: string;
  delivery?: string;
  q?: string;
  cursor?: string;
  limit?: number;
}

export interface LogsResponse {
  /** Newest-last within the page. */
  entries: LogEntry[];
  /** Pages backwards to older entries. */
  next_cursor: string | null;
}

// ─── Setup ───

export type CheckStatus = "ok" | "warn" | "fail" | "skip";

export type CheckAction = "sync_labels" | "ensure_webhook" | "accept_invitation" | "sweep_backlog" | "run_online_checks";

export interface Check {
  id: string;
  title: string;
  status: CheckStatus;
  detail: string;
  /** Concrete operator instruction. */
  fix?: string;
  action?: CheckAction;
}

export interface ConfigProblem {
  severity: "error" | "warning";
  message: string;
  repo: string | null;
}

export interface SetupResponse {
  config: {
    files: string[];
    github_mode: "proxy" | "pat";
    forge_web_url: string;
    lanes: LaneInfo[];
    problems: ConfigProblem[];
  };
  checks: Check[];
  repos: { repo: string; checks: Check[] }[];
}

export interface LabelPlanEntry {
  name: string;
  color: string;
  action: "create" | "recolor" | "ok";
}

export interface LabelsResponse {
  labels: LabelPlanEntry[];
}

export interface WebhookResponse {
  hook: { id: number; url: string; events: string[]; active: boolean };
}

export interface InvitationResponse {
  accepted: boolean;
}

// ─── Intake (Setup + Intake progress) ───

export type IntakeKind = "crash" | "performance";
/** What an item can be: pulled ({@link IntakeKind}), or a digest an application pushed (RFC 002). */
export type IntakeItemKind = IntakeKind | "digest";
export type IntakeSecretSource = "ui" | "env" | "none";
export type IntakeState = "queued" | "running" | "pending_ack" | "done" | "dismissed" | "released";

export interface IntakeRepoConfig {
  repo: string;
  enabled: boolean;
  config_source: "ui" | "config";
  url_source: IntakeSecretSource;
  token_source: IntakeSecretSource;
  url_env: string;
  token_env: string;
  url_configured: boolean;
  token_configured: boolean;
  /** Only populated when `url_source === "ui"`; env-injected URLs remain opaque. */
  base_url: string | null;
  kinds: IntakeKind[];
  poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
  lease_seconds: number;
  max_inflight: number;
  draft_pr: boolean;
  updated_at: string | null;
  /** Whether applications may push profile digests to `/intake/<repo>`. */
  push_enabled: boolean;
  push_token_env: string;
}

export interface SetupIntakeResponse {
  repos: IntakeRepoConfig[];
}

export interface IntakeConfigUpdate {
  enabled: boolean;
  base_url?: string | null;
  clear_url?: boolean;
  token?: string | null;
  clear_token?: boolean;
  kinds: IntakeKind[];
  poll_interval_seconds: number;
  heartbeat_interval_seconds: number;
  lease_seconds: number;
  max_inflight: number;
  draft_pr: boolean;
}

export interface IntakeConfigSaveResponse {
  repo: IntakeRepoConfig;
}

export interface IntakeProbeRequest {
  base_url?: string | null;
  token?: string | null;
}

export interface IntakeProbeResponse {
  ok: boolean;
  status: number | null;
  detail: string;
}

export interface IntakeSummary {
  active: number;
  queued: number;
  running: number;
  pending_ack: number;
  done: number;
  dismissed: number;
  released: number;
  prs_opened: number;
}

export interface IntakeRepoStatus {
  repo: string;
  enabled: boolean;
  config_source: "ui" | "config";
  url_configured: boolean;
  token_configured: boolean;
  kinds: IntakeKind[];
  max_inflight: number;
  active: number;
  poll_interval_seconds: number;
  last_poll_at: string | null;
  last_error: string | null;
  last_claimed: number;
}

export interface IntakeItem {
  key: string;
  repo: string;
  kind: IntakeItemKind;
  delivery_id: string;
  state: IntakeState;
  lease_until: number;
  pr_number: number | null;
  pr_url: string | null;
  ack_resolution: string | null;
  ack_note: string | null;
  target: string | null;
  version: string | null;
  summary: string | null;
  event_state: RunState | null;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface IntakeQuery {
  repo?: string;
  kind?: IntakeItemKind | "";
  state?: IntakeState | "active" | "";
  limit?: number;
}

export interface IntakeResponse {
  summary: IntakeSummary;
  repos: IntakeRepoStatus[];
  items: IntakeItem[];
}

export interface IntakePollResponse {
  queued: number;
}

// ─── SSE event payloads ───

export interface TraceStateEvent {
  state: RunState;
}
