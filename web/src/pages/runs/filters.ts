// Runs page filter state ↔ URL query ↔ /api/runs query, and the page merge
// that lets polling refresh the first page without dropping loaded pages.
// Pure; unit-tested.

import { RUN_STATES } from "../../api/format";
import type { RunState, RunSummary, RunsQuery, RunsResponse } from "../../api/types";

/** Backend run kinds (contract §3), in display order. */
export const RUN_KINDS = ["triage", "comment", "pr_comment", "review", "review_followup", "refusal", "release_ci", "crash", "performance", "digest", "cleanup", "other"];

/** States offered as chips; "skipped" is the separate include-skipped switch. */
export const CHIP_STATES: RunState[] = ["queued", "running", "done", "failed"];

export interface RunFilters {
  repo: string;
  states: RunState[];
  kind: string;
  q: string;
  skipped: boolean;
}

export type SearchParams = Record<string, string | string[] | undefined>;

const one = (value: string | string[] | undefined): string => (Array.isArray(value) ? (value[0] ?? "") : (value ?? "")).trim();

/** Reads filters from the URL (`?repo=&state=a,b&kind=&q=&skipped=1`). `state=skipped` turns the switch on. */
export function parseRunFilters(params: SearchParams): RunFilters {
  const requested = new Set(one(params.state).split(",").map((s) => s.trim()));
  return {
    repo: one(params.repo),
    states: CHIP_STATES.filter((state) => requested.has(state)),
    kind: RUN_KINDS.includes(one(params.kind)) ? one(params.kind) : "",
    q: one(params.q),
    skipped: one(params.skipped) === "1" || requested.has("skipped"),
  };
}

/** URL query for `setSearchParams` (undefined removes a key). */
export function runFiltersToSearch(filters: RunFilters): Record<string, string | undefined> {
  return {
    repo: filters.repo || undefined,
    state: filters.states.length ? sortStates(filters.states).join(",") : undefined,
    kind: filters.kind || undefined,
    q: filters.q || undefined,
    skipped: filters.skipped ? "1" : undefined,
  };
}

/** API query: explicit states get "skipped" appended when the switch is on. */
export function runFiltersToQuery(filters: RunFilters): RunsQuery {
  const query: RunsQuery = {};
  if (filters.repo) query.repo = filters.repo;
  if (filters.kind) query.kind = filters.kind;
  if (filters.q) query.q = filters.q;
  if (filters.states.length) query.state = sortStates(filters.skipped ? [...filters.states, "skipped"] : filters.states);
  else if (filters.skipped) query.include_skipped = true;
  return query;
}

export function hasRunFilters(filters: RunFilters): boolean {
  return Boolean(filters.repo || filters.states.length || filters.kind || filters.q || filters.skipped);
}

function sortStates(states: RunState[]): RunState[] {
  return RUN_STATES.filter((state) => states.includes(state));
}

/**
 * Merges a refreshed first page into the rows on screen. Without older pages
 * loaded the first page is the whole list. With older pages, rows the new
 * first page pushed out (older than its last row) stay; rows inside its time
 * span that it no longer contains stopped matching the filters and go.
 */
export function mergeFirstPage(current: RunSummary[], first: RunsResponse, extended: boolean): RunSummary[] {
  if (!extended || first.next_cursor === null || first.runs.length === 0) return first.runs;
  const ids = new Set(first.runs.map((run) => run.delivery_id));
  const boundary = first.runs[first.runs.length - 1].received_at;
  return [...first.runs, ...current.filter((run) => !ids.has(run.delivery_id) && run.received_at <= boundary)];
}

/** Appends an older page, skipping rows already shown. */
export function appendPage(current: RunSummary[], older: RunSummary[]): RunSummary[] {
  const ids = new Set(current.map((run) => run.delivery_id));
  return [...current, ...older.filter((run) => !ids.has(run.delivery_id))];
}
