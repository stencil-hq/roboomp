// Trace shaping for the run detail timeline (pure; unit-tested): pairing tool
// calls with their results, incremental appends from REST pages and SSE,
// one-line argument summaries, and splitting assistant text into prose,
// inline code and fenced blocks.

import type { TraceEntry } from "../../api/types";

export type TraceItem =
  | { type: "entry"; id: string; entry: TraceEntry }
  | { type: "tool"; id: string; call: TraceEntry; result: TraceEntry | null };

export interface TraceModel {
  items: TraceItem[];
  /** call_id → index of its tool item. */
  calls: Map<string, number>;
  /** Every entry id seen (reconnect replays are dropped). */
  seen: Set<string>;
  toolCount: number;
}

export function emptyTrace(): TraceModel {
  return { items: [], calls: new Map(), seen: new Set(), toolCount: 0 };
}

/**
 * Appends entries in order. A tool_result attaches to its call's item (by
 * `call_id`); results whose call is not in the trace stay standalone. Returns
 * a new model with a new `items` array (indexes of existing items are stable).
 */
export function appendTrace(model: TraceModel, entries: TraceEntry[]): TraceModel {
  const items = model.items.slice();
  let toolCount = model.toolCount;
  for (const entry of entries) {
    if (model.seen.has(entry.id)) continue;
    model.seen.add(entry.id);
    if (entry.kind === "tool_call" && entry.tool) {
      model.calls.set(entry.tool.call_id, items.length);
      items.push({ type: "tool", id: entry.id, call: entry, result: null });
      toolCount++;
      continue;
    }
    if (entry.kind === "tool_result" && entry.result) {
      const index = model.calls.get(entry.result.call_id);
      const item = index === undefined ? undefined : items[index];
      if (item?.type === "tool" && !item.result) {
        items[index!] = { ...item, result: entry };
        continue;
      }
    }
    items.push({ type: "entry", id: entry.id, entry });
  }
  return { items, calls: model.calls, seen: model.seen, toolCount };
}

/** Replaces one entry (e.g. after fetching its untruncated version) wherever it sits. */
export function replaceEntry(model: TraceModel, full: TraceEntry): TraceModel {
  const index = model.items.findIndex(
    (item) => (item.type === "entry" && item.entry.id === full.id) || (item.type === "tool" && (item.call.id === full.id || item.result?.id === full.id)),
  );
  if (index === -1) return model;
  const items = model.items.slice();
  const item = items[index];
  if (item.type === "entry") items[index] = { ...item, entry: full };
  else if (item.call.id === full.id) items[index] = { ...item, call: full };
  else items[index] = { ...item, result: full };
  return { ...model, items };
}

// ─── Argument summaries ───

/** Keys that say the most about a call, checked first. */
const LEAD_KEYS = ["command", "cmd", "path", "file", "file_path", "pattern", "query", "url", "issue", "number", "name", "title"];

function scalar(value: unknown): string {
  if (value === null || value === undefined) return String(value);
  if (typeof value === "string") return value.replace(/\s+/g, " ").trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return `[${value.length}]`;
  return "{…}";
}

/** Compact one-line args: a lone/lead value bare, then `key=value` pairs, capped at `max` chars. */
export function summarizeArgs(args: unknown, max = 140): string {
  let out: string;
  if (args === null || args === undefined) out = "";
  else if (typeof args !== "object" || Array.isArray(args)) out = scalar(args);
  else {
    const entries = Object.entries(args as Record<string, unknown>);
    if (entries.length === 0) out = "";
    else {
      const lead = entries.find(([key]) => LEAD_KEYS.includes(key)) ?? (entries.length === 1 ? entries[0] : undefined);
      const rest = entries.filter((entry) => entry !== lead).map(([key, value]) => `${key}=${scalar(value)}`);
      out = [lead ? scalar(lead[1]) : null, ...rest].filter((part) => part !== null).join("  ");
    }
  }
  return out.length > max ? `${out.slice(0, max - 1)}…` : out;
}

// ─── Assistant text ───

export type TextSegment = { type: "text"; text: string } | { type: "code"; lang: string; text: string };

const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([\w+#.-]*)[^\n]*$/;

/** Splits markdown-ish text into prose and fenced code blocks (an unclosed fence runs to the end). */
export function segmentText(text: string): TextSegment[] {
  const segments: TextSegment[] = [];
  const lines = text.split("\n");
  let prose: string[] = [];
  const flush = () => {
    const joined = prose.join("\n");
    if (joined.trim()) segments.push({ type: "text", text: joined.replace(/^\n+|\n+$/g, "") });
    prose = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const open = FENCE.exec(lines[i]);
    if (!open) {
      prose.push(lines[i]);
      continue;
    }
    flush();
    const marker = open[1];
    const body: string[] = [];
    let j = i + 1;
    while (j < lines.length && !lines[j].trim().startsWith(marker)) body.push(lines[j++]);
    segments.push({ type: "code", lang: open[2], text: body.join("\n") });
    i = j;
  }
  flush();
  return segments;
}

export type InlinePart = { code: boolean; text: string };

/** Splits prose on single-backtick spans. Unmatched backticks stay literal. */
export function inlineCode(text: string): InlinePart[] {
  const parts: InlinePart[] = [];
  const re = /`([^`\n]+)`/g;
  let last = 0;
  for (let match = re.exec(text); match; match = re.exec(text)) {
    if (match.index > last) parts.push({ code: false, text: text.slice(last, match.index) });
    parts.push({ code: true, text: match[1] });
    last = match.index + match[0].length;
  }
  if (last < text.length) parts.push({ code: false, text: text.slice(last) });
  return parts;
}

/** "4.0 KB" style size for `full_length` (characters ≈ bytes for display). */
export function fmtSize(chars: number): string {
  if (chars < 1024) return `${chars} B`;
  const kb = chars / 1024;
  return kb < 1024 ? `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB` : `${(kb / 1024).toFixed(1)} MB`;
}

/** Pretty JSON for args/results; strings pass through. */
export function prettyJson(value: unknown): string {
  return typeof value === "string" ? value : (JSON.stringify(value, null, 2) ?? String(value));
}
