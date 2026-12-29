// Pure display helpers shared by every page. All return "—" for missing input
// so templates stay terse. Times are ISO-8601 UTC strings from the API.

import type { Tone } from "@stencil-hq/ui";
import type { RunState, RunSummary } from "./types";

export const DASH = "—";

/** Parses an API timestamp to epoch ms (NaN when invalid). */
export function parseTs(iso: string | null | undefined): number {
  return iso ? Date.parse(iso) : Number.NaN;
}

/** Compact duration: 42s · 3m 12s · 1h 04m · 2d 3h. */
export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return DASH;
  const s = Math.max(0, seconds);
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    return `${m}m ${String(Math.floor(s % 60)).padStart(2, "0")}s`;
  }
  if (s < 86400) {
    const h = Math.floor(s / 3600);
    return `${h}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
  }
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

/** Seconds between `iso` and `now` (ms); null when `iso` is missing. */
export function elapsedSeconds(iso: string | null | undefined, now: number): number | null {
  const t = parseTs(iso);
  return Number.isNaN(t) ? null : Math.max(0, (now - t) / 1000);
}

/** Relative time: just now · 12s ago · 5m ago · 3h ago · 4d ago · in 2m. */
export function fmtRelative(iso: string | null | undefined, now: number): string {
  const t = parseTs(iso);
  if (Number.isNaN(t)) return DASH;
  const delta = (now - t) / 1000;
  const abs = Math.abs(delta);
  if (abs < 5) return "just now";
  let unit: string;
  if (abs < 60) unit = `${Math.round(abs)}s`;
  else if (abs < 3600) unit = `${Math.floor(abs / 60)}m`;
  else if (abs < 86400) unit = `${Math.floor(abs / 3600)}h`;
  else if (abs < 86400 * 60) unit = `${Math.floor(abs / 86400)}d`;
  else unit = `${Math.floor(abs / (86400 * 30))}mo`;
  return delta >= 0 ? `${unit} ago` : `in ${unit}`;
}

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

/** UTC wall clock HH:MM:SS. */
export function fmtClock(iso: string | null | undefined): string {
  const t = parseTs(iso);
  if (Number.isNaN(t)) return DASH;
  const d = new Date(t);
  return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}`;
}

/** UTC "YYYY-MM-DD HH:MM:SS" (machine string, sortable). */
export function fmtTimestamp(iso: string | null | undefined): string {
  const t = parseTs(iso);
  if (Number.isNaN(t)) return DASH;
  const d = new Date(t);
  return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ${fmtClock(iso)}`;
}

/** UTC hour label "HH:00" for throughput buckets. */
export function fmtHour(iso: string): string {
  const t = parseTs(iso);
  return Number.isNaN(t) ? iso : `${pad2(new Date(t).getUTCHours())}:00`;
}

/** Thousands-separated integer. */
export function fmtCount(n: number | null | undefined): string {
  return n == null || !Number.isFinite(n) ? DASH : Math.round(n).toLocaleString("en-US");
}

/** Percentage with no decimals (0–1 input). */
export function fmtPercent(ratio: number): string {
  return Number.isFinite(ratio) ? `${Math.round(ratio * 100)}` : DASH;
}

// ─── Run vocabulary ───

const KIND_LABELS: Record<string, string> = {
  triage: "Triage",
  comment: "Comment",
  pr_comment: "PR comment",
  review: "PR review",
  review_followup: "Review follow-up",
  refusal: "Refusal",
  release_ci: "Release CI",
  crash: "Crash",
  performance: "Performance",
  digest: "Profile digest",
  cleanup: "Cleanup",
  other: "Other",
};

/** Sentence-case label for a backend run kind; unknown kinds are humanized. */
export function kindLabel(kind: string): string {
  const known = KIND_LABELS[kind];
  if (known) return known;
  const words = kind.replace(/[_-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : DASH;
}

export const RUN_STATES: RunState[] = ["queued", "running", "done", "failed", "skipped"];

const STATE_LABELS: Record<RunState, string> = {
  queued: "Queued",
  running: "Running",
  done: "Done",
  failed: "Failed",
  skipped: "Skipped",
};

export function stateLabel(state: RunState | string): string {
  return STATE_LABELS[state as RunState] ?? kindLabel(state);
}

const STATE_TONE: Record<RunState, Tone> = {
  running: "purple",
  queued: "neutral",
  done: "blue",
  failed: "red",
  skipped: "neutral",
};

/** Tone of a run state: purple while live, blue once done, red on a fault; waiting and skipped stay neutral. */
export function runTone(state: RunState | string): Tone {
  return STATE_TONE[state as RunState] ?? "neutral";
}

export function isActive(state: RunState): boolean {
  return state === "queued" || state === "running";
}

/** A model without its provider prefix (`anthropic/claude-opus-4-5` → `claude-opus-4-5`): the part that tells runs apart. */
export function shortModel(model: string | null | undefined): string {
  return model ? model.slice(model.lastIndexOf("/") + 1) : DASH;
}

/**
 * Top of a count axis that is ruled in `steps` equal parts: the smallest round
 * value at or above `peak` whose every rule is a whole number.
 */
export function wholeAxisTop(peak: number, steps = 4): number {
  const step = Math.max(1, Math.ceil(peak / steps));
  const magnitude = 10 ** Math.floor(Math.log10(step));
  return Math.ceil((step / magnitude) * 2) / 2 * magnitude * steps;
}

/** "owner/repo#N", else the repo, else the short delivery id. */
export function runTarget(run: Pick<RunSummary, "issue_key" | "repo" | "delivery_id">): string {
  return run.issue_key ?? run.repo ?? shortId(run.delivery_id);
}

export function shortId(id: string | null | undefined): string {
  if (!id) return DASH;
  return id.length > 8 ? id.slice(0, 8) : id;
}

// ─── Issue refs ───

export interface IssueRef {
  repo: string;
  number: number;
}

const REF_RE = /^([\w.-]+\/[\w.-]+)#(\d+)$/;
const URL_RE = /^https?:\/\/[^/]+\/([\w.-]+\/[\w.-]+)\/(?:issues|pull)\/(\d+)(?:[/?#].*)?$/;

/** Parses `owner/repo#N` or an issue/PR URL. */
export function parseIssueRef(input: string): IssueRef | null {
  const text = input.trim();
  const match = REF_RE.exec(text) ?? URL_RE.exec(text);
  if (!match) return null;
  const number = Number(match[2]);
  return number > 0 ? { repo: match[1], number } : null;
}

/** Forge web link for an issue or PR. */
export function forgeUrl(base: string, repo: string, number: number, isPr = false): string {
  return `${base.replace(/\/+$/, "")}/${repo}/${isPr ? "pull" : "issues"}/${number}`;
}

/** Forge web link for a commit. */
export function commitUrl(base: string, repo: string, sha: string): string {
  return `${base.replace(/\/+$/, "")}/${repo}/commit/${sha}`;
}

/** In-app route for a repo ("owner/name" → "/repos/owner/name"). */
export function repoPath(repo: string): string {
  return `/repos/${repo.split("/").map(encodeURIComponent).join("/")}`;
}

export function runPath(deliveryId: string): string {
  return `/runs/${encodeURIComponent(deliveryId)}`;
}

/** First non-empty line, truncated. */
export function firstLine(text: string | null | undefined, max = 160): string {
  if (!text) return "";
  const line = text.split("\n").find((l) => l.trim()) ?? "";
  const trimmed = line.trim();
  return trimmed.length > max ? `${trimmed.slice(0, max - 1)}…` : trimmed;
}
