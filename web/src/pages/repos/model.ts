// Pure helpers for the Repositories table: coverage, text filter and the
// `?sort=` encoding (`key` ascending, `-key` descending).

import { parseTs } from "../../api/format";
import type { RepoSummary } from "../../api/types";

export type RepoSortKey = "repo" | "lane" | "open" | "handled" | "active" | "failed" | "activity" | "synced";

export interface RepoSort {
  key: RepoSortKey;
  desc: boolean;
}

const KEYS: readonly RepoSortKey[] = ["repo", "lane", "open", "handled", "active", "failed", "activity", "synced"];

export const DEFAULT_SORT: RepoSort = { key: "repo", desc: false };

/** Open issues + PRs. */
export function openItems(repo: RepoSummary): number {
  return repo.open_issues + repo.open_prs;
}

/** handled / open in 0–1; null when nothing is open (no coverage to show). */
export function coverage(repo: RepoSummary): number | null {
  const open = openItems(repo);
  return open > 0 ? Math.min(1, repo.handled / open) : null;
}

export function parseSort(raw: string | undefined): RepoSort {
  if (!raw) return DEFAULT_SORT;
  const desc = raw.startsWith("-");
  const key = (desc ? raw.slice(1) : raw) as RepoSortKey;
  return KEYS.includes(key) ? { key, desc } : DEFAULT_SORT;
}

/** URL value for a sort; undefined for the default so the query stays clean. */
export function formatSort(sort: RepoSort): string | undefined {
  if (sort.key === DEFAULT_SORT.key && sort.desc === DEFAULT_SORT.desc) return undefined;
  return `${sort.desc ? "-" : ""}${sort.key}`;
}

/** Clicking a header: same key flips direction; a new key starts descending for numbers/times, ascending for names. */
export function nextSort(current: RepoSort, key: RepoSortKey): RepoSort {
  if (current.key === key) return { key, desc: !current.desc };
  return { key, desc: key !== "repo" && key !== "lane" };
}

function sortValue(repo: RepoSummary, key: RepoSortKey): string | number {
  switch (key) {
    case "repo":
      return repo.repo.toLowerCase();
    case "lane":
      return (repo.lane ?? "").toLowerCase();
    case "open":
      return openItems(repo);
    case "handled":
      return coverage(repo) ?? -1;
    case "active":
      // Running weighs more than queued: a repo with work in flight sorts first.
      return repo.running * 1e6 + repo.queued;
    case "failed":
      return repo.failed_24h;
    case "activity": {
      const t = parseTs(repo.last_activity_at);
      return Number.isNaN(t) ? -Infinity : t;
    }
    case "synced": {
      const t = parseTs(repo.index_synced_at);
      return Number.isNaN(t) ? -Infinity : t;
    }
  }
}

/** Stable sort; ties fall back to the repo name ascending. */
export function sortRepos(repos: readonly RepoSummary[], sort: RepoSort): RepoSummary[] {
  const dir = sort.desc ? -1 : 1;
  return [...repos].sort((a, b) => {
    const va = sortValue(a, sort.key);
    const vb = sortValue(b, sort.key);
    if (va < vb) return -dir;
    if (va > vb) return dir;
    return a.repo.localeCompare(b.repo);
  });
}

/** Case-insensitive substring match on the repo name or lane. */
export function filterRepos(repos: readonly RepoSummary[], query: string): RepoSummary[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...repos];
  return repos.filter((repo) => repo.repo.toLowerCase().includes(q) || (repo.lane ?? "").toLowerCase().includes(q));
}
