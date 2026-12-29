// Pure helpers for institutional-memory notes, shared by the Notes page and
// the repo Notes tab: URL filters, search and labels.

import type { RepoNote } from "../api/types";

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
