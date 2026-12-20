// Logs page filter state ↔ URL ↔ /api/logs query, the capped line buffer and
// the compact field preview with in-app links. Pure; unit-tested.

import { repoPath, runPath } from "../../api/format";
import type { LogEntry, LogsQuery } from "../../api/types";

export const LOG_LEVELS = ["debug", "info", "warning", "error"] as const;
export type LogLevel = (typeof LOG_LEVELS)[number];
/** Level shown when the URL names none ("this level and above"). */
export const DEFAULT_LEVEL: LogLevel = "info";
/** Lines kept in memory; the oldest drop off as the tail grows. */
export const BUFFER_CAP = 5000;

export interface LogFilters {
  level: LogLevel;
  logger: string;
  repo: string;
  delivery: string;
  q: string;
}

type SearchParams = Record<string, string | string[] | undefined>;

const one = (value: string | string[] | undefined): string => (Array.isArray(value) ? (value[0] ?? "") : (value ?? "")).trim();

export function parseLogFilters(params: SearchParams): LogFilters {
  const level = one(params.level).toLowerCase();
  return {
    level: (LOG_LEVELS as readonly string[]).includes(level) ? (level as LogLevel) : DEFAULT_LEVEL,
    logger: one(params.logger),
    repo: one(params.repo),
    delivery: one(params.delivery),
    q: one(params.q),
  };
}

export function logFiltersToSearch(filters: LogFilters): Record<string, string | undefined> {
  return {
    level: filters.level === DEFAULT_LEVEL ? undefined : filters.level,
    logger: filters.logger || undefined,
    repo: filters.repo || undefined,
    delivery: filters.delivery || undefined,
    q: filters.q || undefined,
  };
}

/** Query for both `/api/logs` and `/api/logs/stream` (empty values dropped by `qs`). */
export function logFiltersToQuery(filters: LogFilters): Omit<LogsQuery, "cursor" | "limit"> {
  return { level: filters.level, logger: filters.logger, repo: filters.repo, delivery: filters.delivery, q: filters.q };
}

export function hasLogFilters(filters: LogFilters): boolean {
  return filters.level !== DEFAULT_LEVEL || Boolean(filters.logger || filters.repo || filters.delivery || filters.q);
}

// ─── Buffer ───

export interface LogBuffer {
  lines: LogEntry[];
  /** Cursor for "Load older" (entries strictly before it), null at the start of the log. */
  older: string | null;
}

/** Appends new lines, dropping the oldest past `cap`; the older cursor then points at the new first line. */
export function appendLines(buffer: LogBuffer, fresh: LogEntry[], cap = BUFFER_CAP): LogBuffer {
  if (!fresh.length) return buffer;
  const seen = new Set(buffer.lines.slice(-fresh.length * 2).map((line) => line.id));
  const merged = buffer.lines.concat(fresh.filter((line) => !seen.has(line.id)));
  if (merged.length <= cap) return { lines: merged, older: buffer.older };
  const lines = merged.slice(merged.length - cap);
  return { lines, older: lines[0].id };
}

/** Prepends an older page (newest-last) and takes its cursor. */
export function prependLines(buffer: LogBuffer, page: LogEntry[], nextCursor: string | null): LogBuffer {
  const first = buffer.lines[0]?.id;
  const older = first ? page.filter((line) => line.id !== first) : page;
  return { lines: older.concat(buffer.lines), older: nextCursor };
}

// ─── Fields ───

export interface FieldPart {
  key: string;
  value: string;
  /** In-app route for delivery / issue / repo values. */
  href?: string;
}

const ISSUE_KEY = /^[\w.-]+\/[\w.-]+#\d+$/;
const REPO = /^[\w.-]+\/[\w.-]+$/;

/** In-app link for a field value: delivery → run, issue → its runs, repo → repo page. */
export function fieldHref(key: string, value: unknown): string | undefined {
  if (typeof value !== "string" || !value) return undefined;
  if (key === "delivery" || key === "delivery_id") return runPath(value);
  if ((key === "issue" || key === "issue_key" || key === "key") && ISSUE_KEY.test(value)) return `/runs?q=${encodeURIComponent(value)}`;
  if (key === "repo" && REPO.test(value)) return repoPath(value);
  return undefined;
}

function fieldText(value: unknown, max: number): string {
  const text = typeof value === "string" ? value : JSON.stringify(value) ?? String(value);
  const flat = text.replace(/\s+/g, " ");
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat;
}

/** `key=value` parts for the one-line preview; values flattened and capped at `max` chars. */
export function fieldPreview(fields: Record<string, unknown>, max = 80): FieldPart[] {
  const parts: FieldPart[] = [];
  for (const key in fields) {
    const value = fields[key];
    parts.push({ key, value: fieldText(value, max), href: fieldHref(key, value) });
  }
  return parts;
}
