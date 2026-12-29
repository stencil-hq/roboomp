import { expect, test } from "bun:test";
import type { RepoNote } from "../api/types";
import { filterNotes, parseNoteFilters } from "./notes";

const note = (id: number, over: Partial<RepoNote>): RepoNote => ({
  id, repo: "o/r", kind: "pitfall", status: "active", title: "", body: "", paths: [], symbols: [], origin_kind: "manual", fix_sha: null, culprit_sha: null,
  related_prs: [], reinforcements: 1, hits: 0, superseded_by: null, created_at: "", updated_at: "", ...over,
});
const notes = [
  note(1, { title: "Recall unread bytes", paths: ["crates/shell/src/pump.rs"] }),
  note(12, { body: "Never clamp effort", symbols: ["clampEffort"], status: "stale" }),
  note(3, { title: "Clamp the shell width", status: "graduated" }),
];
const ids = (search: { state?: string; q?: string }) => filterNotes(notes, parseNoteFilters(search)).map((n) => n.id);

test("state splits active notes from every retired status", () => {
  expect(ids({})).toEqual([1]);
  expect(ids({ state: "nope" })).toEqual([1]);
  expect(ids({ state: "retired" })).toEqual([12, 3]);
  expect(ids({ state: "all" })).toEqual([1, 12, 3]);
});

test("search needs every word, across text, paths and symbols", () => {
  expect(ids({ state: "all", q: "SHELL" })).toEqual([1, 3]);
  expect(ids({ state: "all", q: "shell clamp" })).toEqual([3]);
  expect(ids({ state: "all", q: "clampeffort" })).toEqual([12]);
});

test("#id matches exactly that note, within the state", () => {
  expect(ids({ state: "all", q: "#1" })).toEqual([1]);
  expect(ids({ q: "#12" })).toEqual([]);
});
