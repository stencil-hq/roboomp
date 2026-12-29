// Pure helpers for the Setup checklist: which numbered section a global check
// belongs to, per-section summaries ("3 of 4 passing"), the label-sync plan
// counts, and splitting a `fix` instruction into prose and copyable commands.

import type { Tone } from "@stencil-hq/ui";
import type { Check, CheckStatus, LabelPlanEntry } from "../../api/types";

export type SectionId = "config" | "runtime" | "forge";

/**
 * Global check ids come from `robomp doctor` (`repos`, `lane:<name>`, `omp`,
 * `gateway[:…]`, `forge[:auth]`) plus online extras; anything unrecognized is
 * a runtime check.
 */
export function sectionOf(check: Pick<Check, "id">): SectionId {
  const prefix = check.id.split(":")[0];
  if (prefix === "repos" || prefix === "lane" || prefix === "config") return "config";
  if (prefix.startsWith("forge") || prefix.startsWith("bot")) return "forge";
  return "runtime";
}

/** How a check result is lit: blue passes, purple warns, red fails, neutral was skipped. */
export type SummaryTone = Tone;

export interface CheckSummary {
  ok: number;
  warn: number;
  fail: number;
  skip: number;
  /** "3 of 4 passing"; skipped checks count toward neither side. */
  text: string;
  tone: SummaryTone;
}

export function summarize(checks: readonly Pick<Check, "status">[]): CheckSummary {
  const counts: Record<CheckStatus, number> = { ok: 0, warn: 0, fail: 0, skip: 0 };
  for (const check of checks) counts[check.status]++;
  const considered = counts.ok + counts.warn + counts.fail;
  let text: string;
  if (checks.length === 0) text = "no checks";
  else if (considered === 0) text = `${counts.skip} skipped`;
  else text = `${counts.ok} of ${considered} passing${counts.skip ? ` · ${counts.skip} skipped` : ""}`;
  const tone: SummaryTone = counts.fail ? "red" : counts.warn ? "purple" : counts.ok ? "blue" : "neutral";
  return { ...counts, text, tone };
}

const STATUS_TONE: Record<CheckStatus, SummaryTone> = { ok: "blue", warn: "purple", fail: "red", skip: "neutral" };

export function statusTone(status: CheckStatus): SummaryTone {
  return STATUS_TONE[status];
}

/** Counts per action, in the order the diff lists them. */
export function labelPlan(labels: readonly LabelPlanEntry[]): { create: number; recolor: number; ok: number; changes: number } {
  const out = { create: 0, recolor: 0, ok: 0, changes: 0 };
  for (const label of labels) out[label.action]++;
  out.changes = out.create + out.recolor;
  return out;
}

/** Changes first (create, then recolor), then unchanged; alphabetical within each. */
export function sortLabelPlan(labels: readonly LabelPlanEntry[]): LabelPlanEntry[] {
  const rank = { create: 0, recolor: 1, ok: 2 } as const;
  return [...labels].sort((a, b) => rank[a.action] - rank[b.action] || a.name.localeCompare(b.name));
}

/** `d73a4a` / `#D73A4A` → `#d73a4a`; null for anything that is not a 3/6-digit hex. */
export function labelColor(raw: string): string | null {
  const hex = raw.replace(/^#/, "").toLowerCase();
  return /^([0-9a-f]{3}|[0-9a-f]{6})$/.test(hex) ? `#${hex}` : null;
}

export interface FixPart {
  text: string;
  code: boolean;
}

/** Splits "Sweep it, or run `robomp backlog o/r`." into prose and code spans. */
export function fixParts(fix: string): FixPart[] {
  const parts: FixPart[] = [];
  const pieces = fix.split("`");
  // An unmatched backtick leaves an even piece count; keep its tail as prose.
  const balanced = pieces.length % 2 === 1;
  pieces.forEach((text, i) => {
    const code = balanced && i % 2 === 1;
    if (!text) return;
    const last = parts[parts.length - 1];
    if (last && !last.code && !code) last.text += `\`${text}`;
    else parts.push({ text, code });
  });
  return parts;
}

/** What the copy button copies: the command(s) when the fix names any, else the whole instruction. */
export function fixCopyText(fix: string): string {
  const commands = fixParts(fix).filter((part) => part.code);
  return commands.length ? commands.map((part) => part.text).join("\n") : fix;
}
