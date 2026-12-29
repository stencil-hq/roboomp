// Notes: what roboomp learned from past regressions, across every repo this
// instance serves. A repo's own slice is its Notes tab.

import { EmptyState, Masthead, Pane, Stat, StatGroup, Wall } from "@stencil-hq/ui";
import { createMemo } from "solid-js";
import { api } from "../../api/client";
import { fmtCount } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import { useTitle } from "../../app/kit";
import { NotesList } from "../../app/NotesList";
import "./notes.css";

export default function NotesPage() {
  const now = createNow(30_000);
  useTitle(() => "Notes");
  const notes = createPoll((signal) => api.notes(undefined, { signal, silent: true }), 30_000, { name: "Notes" });
  const totals = createMemo(() => {
    const all = notes.data()?.notes;
    if (!all) return undefined;
    const active = all.filter((note) => note.status === "active");
    return {
      active: active.length,
      retired: all.length - active.length,
      confirmed: active.filter((note) => note.reinforcements > 1).length,
      uses: all.reduce((sum, note) => sum + note.hits, 0),
    };
  });

  return (
    <Wall>
      <Masthead cols={5} rows={2} eyebrow="Lessons from merged fixes" title="Notes" />
      <Pane class="np-vitals" cols={11} col={6} rows={2} bleed>
        <StatGroup aria-label="Note totals">
          <Stat label="Active" value={fmtCount(totals()?.active)} detail="given to agents" />
          <Stat label="Confirmed" value={fmtCount(totals()?.confirmed)} detail="active, taught by 2+ fixes" />
          <Stat label="Uses" value={fmtCount(totals()?.uses)} detail="times given to an agent" />
          <Stat label="Retired" value={fmtCount(totals()?.retired)} detail="stale or replaced" />
        </StatGroup>
      </Pane>
      <NotesList
        notes={notes}
        now={now()}
        empty={
          <EmptyState icon="book" title="No notes yet">
            A note appears here once a merged fix teaches something worth keeping. A repository's own Notes tab shows whether notes are on for it.
          </EmptyState>
        }
      />
    </Wall>
  );
}
