// Pure helpers for the repo detail page: tab/filter URL state, item labels and
// robomp-state badges, page merging, and a typed view of the resolved profile
// (`RepoProfile.model_dump(mode="json")`, see src/robomp/repo_config.py).

import type { Tone } from "@stencil-hq/ui";
import type { RepoItem, RepoItemRobomp, RepoItemsQuery, RepoNote } from "../../api/types";

// ─── URL state ───

export const REPO_TABS = ["items", "queue", "backlog", "notes", "releases", "config"] as const;
export type RepoTab = (typeof REPO_TABS)[number];

export function parseTab(raw: string | undefined): RepoTab {
  return REPO_TABS.includes(raw as RepoTab) ? (raw as RepoTab) : "items";
}

export interface ItemFilters {
  state: "open" | "all";
  kind: "issue" | "pr" | "all";
  q: string;
}

/** `?state=all&kind=pr&q=…` → filters (unknown values fall back to open / all / ""). */
export function parseItemFilters(params: { state?: string; kind?: string; q?: string }): ItemFilters {
  return {
    state: params.state === "all" ? "all" : "open",
    kind: params.kind === "issue" || params.kind === "pr" ? params.kind : "all",
    q: (params.q ?? "").trim(),
  };
}

/** Filters → API query, omitting defaults the server already applies. */
export function itemsQuery(filters: ItemFilters, cursor?: string, limit = 100): RepoItemsQuery {
  const query: RepoItemsQuery = { state: filters.state, limit };
  if (filters.kind !== "all") query.kind = filters.kind;
  if (filters.q) query.q = filters.q;
  if (cursor) query.cursor = cursor;
  return query;
}

/**
 * The polled first page followed by every "Load more" page, without the
 * duplicates that appear when an item's update moves it across a page edge.
 */
export function mergeItems(first: readonly RepoItem[], more: readonly RepoItem[]): RepoItem[] {
  const seen = new Set(first.map((item) => item.number));
  const out = [...first];
  for (const item of more) {
    if (seen.has(item.number)) continue;
    seen.add(item.number);
    out.push(item);
  }
  return out;
}

/** First `max` labels plus how many were left out. */
export function labelsView(labels: readonly string[], max = 3): { shown: string[]; more: number } {
  return { shown: labels.slice(0, max), more: Math.max(0, labels.length - max) };
}

// ─── robomp issue state (db.IssueState) ───

// Purple is work in flight, blue is work delivered; a state that waits on a person stays neutral.
const ROBOMP_STATES: Record<string, { label: string; tone: Tone }> = {
  new: { label: "New", tone: "neutral" },
  reproducing: { label: "Reproducing", tone: "purple" },
  fixing: { label: "Fixing", tone: "purple" },
  reviewing: { label: "Reviewing", tone: "purple" },
  opened: { label: "PR opened", tone: "blue" },
  merged: { label: "Merged", tone: "blue" },
  closed: { label: "Closed", tone: "neutral" },
  needs_info: { label: "Needs info", tone: "neutral" },
  abandoned: { label: "Abandoned", tone: "neutral" },
};

/** Badge for robomp's own issue state; unknown states are humanized, neutral. */
export function robompBadge(robomp: RepoItemRobomp): { label: string; tone: Tone } {
  const known = ROBOMP_STATES[robomp.state];
  if (known) return known;
  const words = robomp.state.replace(/[_-]+/g, " ").trim();
  return { label: words ? words[0].toUpperCase() + words.slice(1) : "—", tone: "neutral" };
}

// ─── Notes ───

export interface NoteFilters {
  /** `retired` is every status but active: stale, superseded, graduated. */
  state: "active" | "retired" | "all";
  q: string;
}

export function parseNoteFilters(search: { state?: string; q?: string }): NoteFilters {
  return { state: search.state === "retired" || search.state === "all" ? search.state : "active", q: search.q?.trim() ?? "" };
}

export const NOTE_KIND_LABELS: Record<RepoNote["kind"], string> = {
  invariant: "Invariant",
  sibling_checklist: "Checklist",
  pitfall: "Pitfall",
  review_lesson: "Review lesson",
};

export function noteStatusLabel(note: Pick<RepoNote, "status" | "superseded_by">): string {
  if (note.status === "superseded" && note.superseded_by !== null) return `Superseded by #${note.superseded_by}`;
  return note.status[0].toUpperCase() + note.status.slice(1);
}

/** Notes in the filter's state that contain every search word; `#12` matches that id only. */
export function filterNotes(notes: RepoNote[], filters: NoteFilters): RepoNote[] {
  const id = /^#(\d+)$/.exec(filters.q)?.[1];
  const words = filters.q.toLowerCase().split(/\s+/).filter(Boolean);
  return notes.filter((note) => {
    if (filters.state !== "all" && (note.status === "active") !== (filters.state === "active")) return false;
    if (id) return note.id === Number(id);
    if (!words.length) return true;
    const text = [note.title, note.body, NOTE_KIND_LABELS[note.kind], ...note.paths, ...note.symbols].join("\n").toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

// ─── Resolved profile ───

export interface BuildStep {
  name: string;
  command: string[];
  recipe: string | null;
  when_files: string[];
}

export interface BootstrapStep extends BuildStep {
  timeout: number;
  best_effort: boolean;
}

export interface GateSpec extends BuildStep {
  on: string[];
  mutates: boolean;
  when_package_json_script: string | null;
  timeout: number;
}

export interface ArtifactCache {
  name: string;
  from_repo: boolean;
  key_paths: string[];
  output_dir: string;
  required_globs: string[];
  required_files: string[];
  include_target_triple: boolean;
  seed_dir: string | null;
  max_entries_per_repo: number;
  max_bytes: number;
  build_command: string[];
  build_timeout: number;
  build_on_miss: boolean;
}

export interface CustomDimension {
  prefix: string;
  parent_label: string | null;
  description: string;
}

export interface ResolvedProfile {
  enabled: boolean;
  toolchains: { tools: Record<string, string>; rustup: boolean; prepend_shims: Record<string, string>; append_shims: Record<string, string> };
  agent: { model: string | null; provider: string | null; thinking: string | null };
  maintainers: string[] | null;
  reviewer_bots: string[] | null;
  prompts_dirs: string[];
  prompt_fragments: Record<string, string>;
  load_repo_prompt_fragments: boolean;
  workspace: {
    bootstrap: BootstrapStep[];
    reclaim_dirs: string[];
    reclaim_max_depth: number;
    shared_caches: { name: string; path: string; env: string }[];
    private_caches: { name: string; relpath: string; env: string }[];
    env: Record<string, string>;
    home_files: Record<string, string>;
  };
  gates: GateSpec[];
  artifact_caches: ArtifactCache[];
  triage: {
    primary_types: string[];
    auto_pr_types: string[];
    priority_required_types: string[];
    priority_labels: string[];
    area_labels: string[];
    platform_labels: string[];
    custom_dimensions: Record<string, CustomDimension>;
    triaged_label: string | null;
    needs_info_label: string | null;
    duplicate_label: string | null;
  };
  pr_review: {
    enabled: boolean;
    skip_bots: string[];
    rank_labels: string[];
    type_labels: string[];
    area_labels: string[] | null;
    triaged_label: string | null;
    custom_dimensions: Record<string, CustomDimension> | null;
  };
  pr_template: { required_sections: string[]; feature_sections: string[] | null; require_closing_keyword: boolean; branch_prefix: string };
  release: { enabled: boolean; commit_prefix: string; tag_prefix: string; max_rounds: number; task_timeout_seconds: number; models: string[] };
  media: { max_image_bytes: number };
  notes: { enabled: boolean; retro_enabled: boolean };
}

/** The API sends `Record<string, unknown>`; the backend model forbids extra keys, so the shape is fixed. */
export function asProfile(raw: Record<string, unknown>): ResolvedProfile | null {
  return typeof raw.workspace === "object" && Array.isArray(raw.gates) && typeof raw.triage === "object" ? (raw as unknown as ResolvedProfile) : null;
}

const SAFE_ARG = /^[\w@%+=:,./-]+$/;

/** argv → a copy-pasteable shell line (single-quotes args that need it). */
export function shellJoin(argv: readonly string[]): string {
  return argv.map((arg) => (arg && SAFE_ARG.test(arg) ? arg : `'${arg.replaceAll("'", `'\\''`)}'`)).join(" ");
}

/** What a bootstrap step / gate runs: its argv, or the repository recipe it delegates to. */
export function stepCommand(step: BuildStep): { text: string; recipe: boolean } {
  return step.recipe !== null ? { text: step.recipe, recipe: true } : { text: shellJoin(step.command), recipe: false };
}

/** Extra conditions on a step beyond its stages ("if present: crates/**", "package.json script \"check\""). */
export function stepConditions(step: BuildStep & { when_package_json_script?: string | null }): string[] {
  const out: string[] = [];
  if (step.when_files.length) out.push(`if present: ${step.when_files.join(", ")}`);
  if (step.when_package_json_script) out.push(`package.json script "${step.when_package_json_script}"`);
  return out;
}

/** `agent.model` is a comma-separated pool; empty means the instance default applies. */
export function modelPool(model: string | null): string[] {
  return (model ?? "")
    .split(",")
    .map((piece) => piece.trim())
    .filter(Boolean);
}

const STAGE_LABELS: Record<string, string> = { push: "push", open_pr: "open PR", retag: "retag" };

export function stageLabel(stage: string): string {
  return STAGE_LABELS[stage] ?? stage;
}

/** 4294967296 → "4 GiB"; 8388608 → "8 MiB". */
export function fmtBytes(bytes: number): string {
  if (!Number.isFinite(bytes)) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit++;
  }
  return `${Number.isInteger(value) ? value : value.toFixed(1)} ${units[unit]}`;
}
