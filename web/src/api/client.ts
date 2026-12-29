// Typed fetch layer for /api. Auth is the same-origin HttpOnly session cookie;
// every non-GET also sends `X-Robomp-Console: 1` (the server's CSRF guard).
// Every failure becomes an ApiError; unless `silent`, it is also surfaced as a
// red toast. 401 sends the app back to the unlock gate (no toast).

import { toast } from "@stencil-hq/ui";
import { notify } from "./notify";
import { reportUnauthenticated } from "./auth";
import { qs, repoSegment } from "./query";
import type {
  BacklogResponse,
  ConfigResponse,
  IntakePollResponse,
  IntakeQuery,
  IntakeResponse,
  InvitationResponse,
  LabelsResponse,
  LogsQuery,
  LogsResponse,
  NotesResponse,
  OverviewResponse,
  PromoteResponse,
  QueueResponse,
  ReleasesResponse,
  RepoDetailResponse,
  RepoItemsQuery,
  RepoItemsResponse,
  ReposResponse,
  RunDetailResponse,
  RunMutationResponse,
  RunsQuery,
  RunsResponse,
  SessionResponse,
  SetupResponse,
  SetupIntakeResponse,
  IntakeConfigSaveResponse,
  IntakeConfigUpdate,
  IntakeProbeRequest,
  IntakeProbeResponse,
  ToolsResponse,
  TraceEntry,
  TraceQuery,
  TraceResponse,
  WebhookResponse,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export interface RequestOptions {
  method?: "GET" | "POST" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  /** Skip the error toast (polls report through the live indicator instead). */
  silent?: boolean;
}

async function errorDetail(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "detail" in body) {
      return typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    }
  } catch {
    // Non-JSON error page (proxy, crash); fall through to the status text.
  }
  return response.statusText || `HTTP ${response.status}`;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-Robomp-Console"] = "1";
  }
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      credentials: "same-origin",
    });
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === "AbortError") throw cause;
    const error = new ApiError(0, "Network error: the roboomp server is unreachable");
    if (!options.silent) notify(`err:${path}`, "Request failed", { tone: "red", description: error.detail });
    throw error;
  }
  if (!response.ok) {
    const error = new ApiError(response.status, await errorDetail(response));
    // POST /api/session's own 401 means "wrong token" and is shown inline.
    if (error.status === 401 && path !== "/api/session") {
      reportUnauthenticated();
      throw error;
    }
    if (!options.silent) {
      notify(`err:${method}:${path}`, method === "GET" ? "Could not load data" : "Action failed", {
        tone: "red",
        description: `${error.status} · ${error.detail}`,
      });
    }
    throw error;
  }
  return (await response.json()) as T;
}

/**
 * Runs a mutation, toasting `success` on completion. Errors are already
 * toasted by `request`, so this resolves to `undefined` on failure.
 */
export async function runAction<T>(fn: () => Promise<T>, success?: string | ((result: T) => string)): Promise<T | undefined> {
  try {
    const result = await fn();
    if (success) toast(typeof success === "string" ? success : success(result), { tone: "blue" });
    return result;
  } catch (error) {
    if (error instanceof ApiError) return undefined;
    throw error;
  }
}

type GetOpts = Pick<RequestOptions, "signal" | "silent">;

const post = <T>(path: string, body?: unknown, o?: GetOpts) => request<T>(path, { method: "POST", body: body ?? {}, ...o });

/** Most notes `api.notes` returns (the server's own cap). */
export const NOTES_LIMIT = 500;

/** One typed function per contract endpoint. */
export const api = {
  session: (o?: GetOpts) => request<SessionResponse>("/api/session", o),
  /** Exchanges the replay token for the session cookie; 401 = wrong token (not toasted). */
  unlock: (token: string) => request<SessionResponse>("/api/session", { method: "POST", body: { token }, silent: true }),
  lock: () => request<SessionResponse>("/api/session", { method: "DELETE" }),
  config: (o?: GetOpts) => request<ConfigResponse>("/api/config", o),
  overview: (o?: GetOpts) => request<OverviewResponse>("/api/overview", o),

  runs: (q: RunsQuery, o?: GetOpts) => request<RunsResponse>(`/api/runs${qs(q)}`, o),
  run: (id: string, o?: GetOpts) => request<RunDetailResponse>(`/api/runs/${encodeURIComponent(id)}`, o),
  runTools: (id: string, o?: GetOpts) => request<ToolsResponse>(`/api/runs/${encodeURIComponent(id)}/tools`, o),
  trace: (id: string, q: TraceQuery = {}, o?: GetOpts) => request<TraceResponse>(`/api/runs/${encodeURIComponent(id)}/trace${qs(q)}`, o),
  traceEntry: (id: string, entryId: string, o?: GetOpts) =>
    request<TraceEntry>(`/api/runs/${encodeURIComponent(id)}/trace/${encodeURIComponent(entryId)}`, o),
  retry: (id: string) => post<RunMutationResponse>(`/api/runs/${encodeURIComponent(id)}/retry`),
  cancel: (id: string) => post<RunMutationResponse>(`/api/runs/${encodeURIComponent(id)}/cancel`),
  promote: (id: string) => post<PromoteResponse>(`/api/runs/${encodeURIComponent(id)}/promote`),
  triage: (issue: string) => post<RunMutationResponse>("/api/triage", { issue }),

  queue: (o?: GetOpts) => request<QueueResponse>("/api/queue", o),

  repos: (o?: GetOpts) => request<ReposResponse>("/api/repos", o),
  repo: (repo: string, o?: GetOpts) => request<RepoDetailResponse>(`/api/repos/${repoSegment(repo)}`, o),
  repoItems: (repo: string, q: RepoItemsQuery, o?: GetOpts) => request<RepoItemsResponse>(`/api/repos/${repoSegment(repo)}/items${qs(q)}`, o),
  releases: (repo: string, o?: GetOpts) => request<ReleasesResponse>(`/api/repos/${repoSegment(repo)}/releases`, o),
  /** Every note of a repo (or of all repos), retired ones included, most reinforced first. */
  notes: (repo: string | undefined, o?: GetOpts) => request<NotesResponse>(`/api/notes${qs({ repo, status: "all", limit: NOTES_LIMIT })}`, o),
  /** Can take tens of seconds on big repos; pass `silent` to render the error inline instead of toasting. */
  backlog: (repo: string, dryRun: boolean, o?: GetOpts) =>
    request<BacklogResponse>(`/api/repos/${repoSegment(repo)}/backlog`, { method: "POST", body: { dry_run: dryRun }, ...o }),

  logs: (q: LogsQuery, o?: GetOpts) => request<LogsResponse>(`/api/logs${qs(q)}`, o),

  setup: (o?: GetOpts) => request<SetupResponse>("/api/setup", o),
  setupCheck: (o?: GetOpts) => post<SetupResponse>("/api/setup/check", { online: true }, o),
  syncLabels: (repo: string, dryRun: boolean, o?: GetOpts) => post<LabelsResponse>(`/api/setup/repos/${repoSegment(repo)}/labels`, { dry_run: dryRun }, o),
  ensureWebhook: (repo: string, o?: GetOpts) => post<WebhookResponse>(`/api/setup/repos/${repoSegment(repo)}/webhook`, undefined, o),
  acceptInvitation: (repo: string, o?: GetOpts) => post<InvitationResponse>("/api/setup/invitations/accept", { repo }, o),

  setupIntake: (o?: GetOpts) => request<SetupIntakeResponse>("/api/setup/intake", o),
  saveIntakeConfig: (repo: string, body: IntakeConfigUpdate, o?: GetOpts) =>
    post<IntakeConfigSaveResponse>(`/api/setup/intake/${repoSegment(repo)}`, body, o),
  resetIntakeConfig: (repo: string, o?: GetOpts) =>
    request<IntakeConfigSaveResponse>(`/api/setup/intake/${repoSegment(repo)}`, { method: "DELETE", ...o }),
  testIntakeConfig: (repo: string, body: IntakeProbeRequest, o?: GetOpts) =>
    post<IntakeProbeResponse>(`/api/setup/intake/${repoSegment(repo)}/test`, body, o),

  intake: (q: IntakeQuery = {}, o?: GetOpts) => request<IntakeResponse>(`/api/intake${qs(q)}`, o),
  intakePoll: (repo?: string, o?: GetOpts) => post<IntakePollResponse>("/api/intake/poll", repo ? { repo } : {}, o),
};

/** SSE endpoint URLs (cursor is appended by `createEventStream`). */
export const streams = {
  trace: (id: string) => `/api/runs/${encodeURIComponent(id)}/trace/stream`,
  logs: (q: Omit<LogsQuery, "cursor" | "limit">) => `/api/logs/stream${qs(q)}`,
};
