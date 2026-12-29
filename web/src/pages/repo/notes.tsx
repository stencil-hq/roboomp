// Notes tab: this repository's slice of the notes, and how to turn them on.

import { CodeBlock, EmptyState } from "@stencil-hq/ui";
import { Show } from "solid-js";
import { api } from "../../api/client";
import { createPoll } from "../../api/poll";
import { Loading } from "../../app/kit";
import { NotesList } from "../../app/NotesList";
import type { ResolvedProfile } from "./model";

export function NotesTab(props: { repo: string; config: ResolvedProfile["notes"] | undefined; manifest: string | null; now: number }) {
  const notes = createPoll((signal) => api.notes(props.repo, { signal, silent: true }), 30000, { key: () => props.repo, name: "Notes" });
  return (
    <NotesList
      notes={notes}
      now={props.now}
      empty={
        <Show when={props.config} fallback={<Loading lines={5} />}>
          {(config) => <NoNotes repo={props.repo} config={config()} manifest={props.manifest} />}
        </Show>
      }
    />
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
