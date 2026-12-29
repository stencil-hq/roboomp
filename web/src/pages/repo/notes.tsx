// Notes tab: the repository's institutional memory (`GET /api/notes`), lessons
// the retro pipeline drew from merged fixes. Filters are `?state=&q=`.

import { useSearchParams } from "@solidjs/router";
import { Badge, Chip, CodeBlock, EmptyState, Facts, Icon, Input, Pane, SegmentedControl } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, Index, type JSX, on, onCleanup, Show } from "solid-js";
import { api, NOTES_LIMIT } from "../../api/client";
import { commitUrl, fmtCount, fmtRelative, fmtTimestamp, forgeUrl } from "../../api/format";
import { createPoll } from "../../api/poll";
import type { RepoNote } from "../../api/types";
import { FoldMark, Loading, Toolbar, Unreachable } from "../../app/kit";
import { useApp } from "../../app/state";
import { filterNotes, NOTE_KIND_LABELS, noteStatusLabel, parseNoteFilters, type ResolvedProfile } from "./model";

export function NotesTab(props: { repo: string; config: ResolvedProfile["notes"] | undefined; manifest: string | null; now: number }) {
  const [search, setSearch] = useSearchParams<{ state?: string; q?: string }>();
  const filters = createMemo(() => parseNoteFilters(search));
  const notes = createPoll((signal) => api.notes(props.repo, { signal, silent: true }), 30000, { key: () => props.repo, name: "Notes" });
  const all = () => notes.data()?.notes ?? [];
  const shown = createMemo(() => filterNotes(all(), filters()));

  // Open rows by note id, so a poll that reorders the list keeps them open.
  const [open, setOpen] = createSignal<ReadonlySet<number>>(new Set());
  const toggle = (id: number) => {
    const next = new Set(open());
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setOpen(next);
  };

  // The search box edits a local draft and commits it to the URL after a pause.
  const [draft, setDraft] = createSignal(search.q ?? "");
  let debounce = 0;
  onCleanup(() => window.clearTimeout(debounce));
  const onSearch = (value: string) => {
    setDraft(value);
    window.clearTimeout(debounce);
    debounce = window.setTimeout(() => setSearch({ q: value.trim() || undefined }, { replace: true }), 250);
  };
  createEffect(on(() => search.q, (q) => q !== draft().trim() && setDraft(q ?? ""), { defer: true }));

  return (
    <Show
      when={all().length}
      fallback={
        <Pane code="MEM" title="Notes">
          <Show
            when={notes.data() && props.config}
            fallback={
              <Show when={notes.error() && !notes.data()} fallback={<Loading lines={5} />}>
                <Unreachable what="notes" detail={notes.error()?.detail} onRetry={() => void notes.refresh()} />
              </Show>
            }
          >
            {(config) => <NoNotes repo={props.repo} config={config()} manifest={props.manifest} />}
          </Show>
        </Pane>
      }
    >
      <Toolbar>
        <SegmentedControl
          aria-label="Note status"
          items={[
            { id: "active", label: "Active" },
            { id: "retired", label: "Retired" },
            { id: "all", label: "All" },
          ]}
          value={filters().state}
          onChange={(state) => setSearch({ state: state === "active" ? undefined : state }, { replace: true })}
        />
        <Input
          class="is-wide"
          type="search"
          placeholder="Search text, path, symbol or #id"
          aria-label="Search notes"
          prefix={<Icon name="search" size={14} aria-hidden="true" />}
          value={draft()}
          onInput={(event) => onSearch(event.currentTarget.value)}
          spellcheck={false}
          autocomplete="off"
        />
        <span class="console-toolbar-gap" />
        <span class="console-toolbar-note" role="status">
          {fmtCount(shown().length)} of {fmtCount(all().length)}
          {all().length === NOTES_LIMIT ? " loaded" : ""}
        </span>
      </Toolbar>

      <Pane code="MEM" title="Notes" bleed foot="Lessons from past regressions, given to agents that touch the same files · most confirmed first">
        <Show when={shown().length} fallback={<EmptyState icon="book" title="No notes match" />}>
          <ul class="re-notes">
            <Index each={shown()}>{(note) => <NoteItem note={note()} open={open().has(note().id)} onToggle={() => toggle(note().id)} now={props.now} />}</Index>
          </ul>
        </Show>
      </Pane>
    </Show>
  );
}

function NoteItem(props: { note: RepoNote; open: boolean; onToggle: () => void; now: number }) {
  const app = useApp();
  const commit = (sha: string) => (
    <a class="link" href={commitUrl(app.forgeUrl(), props.note.repo, sha)} target="_blank" rel="noreferrer" title={sha}>
      {sha.slice(0, 10)}
    </a>
  );
  const facts = () => {
    const note = props.note;
    const items: { label: string; value: JSX.Element; mono?: boolean }[] = [];
    if (note.paths.length) items.push({ label: "Applies to", value: <Tokens items={note.paths} /> });
    if (note.symbols.length) items.push({ label: "Symbols", value: <Tokens items={note.symbols} /> });
    if (note.fix_sha) items.push({ label: "Fixed by", mono: true, value: commit(note.fix_sha) });
    if (note.culprit_sha) items.push({ label: "Broken by", mono: true, value: commit(note.culprit_sha) });
    if (note.related_prs.length)
      items.push({
        label: "Pull requests",
        mono: true,
        value: (
          <span class="re-inline">
            <For each={note.related_prs}>
              {(number) => (
                <a class="link" href={forgeUrl(app.forgeUrl(), note.repo, number, true)} target="_blank" rel="noreferrer">
                  #{number}
                </a>
              )}
            </For>
          </span>
        ),
      });
    return items;
  };
  return (
    <li class="re-note" classList={{ "is-open": props.open }}>
      <button type="button" class="re-note-head" aria-expanded={props.open} onClick={props.onToggle}>
        <FoldMark open={props.open} />
        <span class="re-note-id">#{props.note.id}</span>
        <span class="re-note-title">{props.note.title}</span>
        <span class="re-note-meta">
          <Show when={props.note.status !== "active"}>
            <Badge tone="purple">{noteStatusLabel(props.note)}</Badge>
          </Show>
          <Badge>{NOTE_KIND_LABELS[props.note.kind]}</Badge>
          <span title="Fixes that taught or confirmed this note">×{props.note.reinforcements}</span>
          <span title="Times given to an agent">{fmtCount(props.note.hits)} uses</span>
          <span title={fmtTimestamp(props.note.updated_at)}>{fmtRelative(props.note.updated_at, props.now)}</span>
        </span>
      </button>
      <Show when={props.open}>
        <div class="re-note-body">
          <p class="re-note-text">{props.note.body}</p>
          <Facts items={facts()} />
        </div>
      </Show>
    </li>
  );
}

function Tokens(props: { items: string[] }) {
  return (
    <span class="re-chips">
      <For each={props.items}>{(item) => <Chip title={item}>{item}</Chip>}</For>
    </span>
  );
}

function NoNotes(props: { repo: string; config: ResolvedProfile["notes"]; manifest: string | null }) {
  return (
    <Show
      when={props.config.enabled && props.config.retro_enabled}
      fallback={
        <EmptyState icon="book" title="Notes are off for this repository">
          <p class="re-empty-p">
            When enabled, roboomp traces each merged fix back to the change that broke it and keeps the lesson for later runs. Turn it on in{" "}
            <span class="mono">{props.manifest ?? "the repository's manifest"}</span>, run <span class="mono">robomp config check</span>, then restart roboomp:
          </p>
          <CodeBlock class="re-empty-code" filename="robomp.toml" copy={`[repos."${props.repo}".notes]\nenabled = true\nretro_enabled = true`}>
            {`[repos."${props.repo}".notes]\nenabled = true\nretro_enabled = true`}
          </CodeBlock>
        </EmptyState>
      }
    >
      <EmptyState icon="book" title="No notes yet">
        A note appears here once a merged fix teaches something worth keeping.
      </EmptyState>
    </Show>
  );
}
