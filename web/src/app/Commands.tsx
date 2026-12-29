// ⌘K: jump to pages, repos and runs (server search by repo#n / delivery
// prefix / title), plus actions. Also the global "Triage issue" dialog.

import { useNavigate } from "@solidjs/router";
import { Button, type CommandGroup, type CommandItem, CommandMenu, Field, flipTheme, Input, Modal, theme } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, on, onCleanup } from "solid-js";
import { auth } from "../api/auth";
import { api, runAction } from "../api/client";
import { parseIssueRef, repoPath, runPath, runTarget, stateLabel } from "../api/format";
import type { RunSummary } from "../api/types";
import { lockConsole } from "./Chrome";
import { fuzzyScore } from "./fuzzy";
import { PAGES, REPO_ICON } from "./pages";
import { useApp } from "./state";

/** A palette row, plus the words it answers to without showing them. */
interface Entry extends CommandItem {
  keywords?: string;
}

/** The entries `query` matches, best first: a match in the label outranks one in the hidden words. */
function matching(query: string, entries: Entry[]): Entry[] {
  if (!query.trim()) return entries;
  const scored: { entry: Entry; score: number }[] = [];
  for (const entry of entries) {
    const label = fuzzyScore(query, entry.label);
    const hidden = label === null ? fuzzyScore(query, `${entry.description ?? ""} ${entry.keywords ?? ""}`) : null;
    const score = label ?? (hidden === null ? null : hidden - 50);
    if (score !== null) scored.push({ entry, score });
  }
  return scored.sort((a, b) => b.score - a.score).map((row) => row.entry);
}

export function CommandPalette() {
  const app = useApp();
  const navigate = useNavigate();
  const [query, setQuery] = createSignal("");
  const [runs, setRuns] = createSignal<RunSummary[]>([]);
  const [loading, setLoading] = createSignal(false);

  let timer = 0;
  let controller: AbortController | null = null;
  createEffect(
    on([query, app.commandOpen], ([q, open]) => {
      window.clearTimeout(timer);
      controller?.abort();
      // Server-side run search: repo#n, delivery prefix or title (≥3 chars).
      const search = open && q.trim().length >= 3 ? q.trim() : null;
      if (!search) {
        setRuns([]);
        setLoading(false);
        return;
      }
      setLoading(true);
      timer = window.setTimeout(async () => {
        const ctrl = new AbortController();
        controller = ctrl;
        try {
          const res = await api.runs({ q: search, include_skipped: true, limit: 8 }, { signal: ctrl.signal, silent: true });
          if (!ctrl.signal.aborted) setRuns(res.runs);
        } catch {
          if (!ctrl.signal.aborted) setRuns([]);
        } finally {
          if (!ctrl.signal.aborted) setLoading(false);
        }
      }, 180);
    }),
  );
  onCleanup(() => {
    window.clearTimeout(timer);
    controller?.abort();
  });

  const groups = createMemo<CommandGroup[]>(() => {
    const repos = app.config()?.repos ?? [];
    const ref = parseIssueRef(query());
    const actions: Entry[] = [];
    if (app.canMutate()) {
      actions.push({
        id: "act:triage",
        label: ref ? `Triage ${ref.repo}#${ref.number}` : "Triage issue…",
        icon: "sparkle",
        keywords: "queue issue run",
        onSelect: () => app.openTriage(ref ? `${ref.repo}#${ref.number}` : ""),
      });
      for (const repo of repos) {
        actions.push({
          id: `act:sweep:${repo}`,
          label: `Sweep backlog for ${repo}`,
          icon: "layers",
          keywords: "backlog queue untouched",
          onSelect: () => navigate(`${repoPath(repo)}?tab=backlog`),
        });
      }
      actions.push({
        id: "act:online",
        label: "Run online checks",
        icon: "shield-check",
        keywords: "doctor setup forge webhook",
        onSelect: () => navigate("/setup?online=1"),
      });
    }
    actions.push({
      id: "act:theme",
      label: theme() === "light" ? "Switch to dark theme" : "Switch to light theme",
      icon: theme() === "light" ? "moon" : "sun",
      hint: "T",
      keywords: "appearance polarity light dark mode",
      onSelect: () => flipTheme(),
    });
    if (auth() === "unlocked") {
      actions.push({ id: "act:lock", label: "Lock console", icon: "lock", keywords: "logout sign out session", onSelect: () => void lockConsole() });
    }
    return [
      {
        label: "Pages",
        items: matching(
          query(),
          PAGES.map((page) => ({
            id: `page:${page.path}`,
            label: page.label,
            icon: page.icon,
            hint: page.path,
            keywords: page.keywords,
            onSelect: () => navigate(page.path),
          })),
        ),
      },
      {
        label: "Repositories",
        items: matching(
          query(),
          repos.map((repo) => ({
            id: `repo:${repo}`,
            label: repo,
            icon: REPO_ICON,
            keywords: "repository",
            onSelect: () => navigate(repoPath(repo)),
          })),
        ),
      },
      {
        // Already filtered by the server.
        label: "Runs",
        items: runs().map((run) => ({
          id: `run:${run.delivery_id}`,
          label: runTarget(run),
          description: run.title ?? undefined,
          icon: "activity",
          hint: stateLabel(run.state),
          onSelect: () => navigate(runPath(run.delivery_id)),
        })),
      },
      { label: "Actions", items: matching(query(), actions) },
    ];
  });

  return (
    <CommandMenu
      open={app.commandOpen()}
      onClose={() => {
        app.setCommandOpen(false);
        setQuery("");
      }}
      query={query()}
      onQueryChange={setQuery}
      groups={groups()}
      loading={loading()}
      placeholder="Jump to a page, repo, or run (owner/repo#123, delivery id)…"
    />
  );
}

/** Global "Triage issue" dialog: queues `owner/repo#N` or an issue URL, then opens the run. */
export function TriageDialog() {
  const app = useApp();
  const navigate = useNavigate();
  const [value, setValue] = createSignal("");
  const [busy, setBusy] = createSignal(false);
  createEffect(
    on(app.triage, (t) => {
      if (t.open) setValue(t.prefill);
    }),
  );
  const ref = () => parseIssueRef(value());
  const invalid = () => Boolean(value().trim() && !ref());
  const submit = async (event?: Event) => {
    event?.preventDefault();
    const parsed = ref();
    if (!parsed || busy()) return;
    setBusy(true);
    const result = await runAction(() => api.triage(value().trim()), `Queued ${parsed.repo}#${parsed.number}`);
    setBusy(false);
    if (result) {
      app.closeTriage();
      navigate(runPath(result.delivery_id));
    }
  };
  return (
    <Modal
      open={app.triage().open}
      onClose={app.closeTriage}
      eyebrow="Queue"
      title="Triage issue"
      actions={
        <>
          <Button variant="ghost" onClick={app.closeTriage}>
            Cancel
          </Button>
          <Button variant="primary" icon="sparkle" busy={busy()} disabled={!ref()} onClick={() => void submit()}>
            Queue triage
          </Button>
        </>
      }
    >
      <form onSubmit={(event) => void submit(event)}>
        <Field
          label="Issue"
          helper="owner/repo#123 or an issue URL. The repo must be served by this instance."
          error={invalid() ? "Not an issue reference" : undefined}
        >
          <Input
            data-autofocus=""
            placeholder="can1357/oh-my-pi#412"
            value={value()}
            onInput={(event) => setValue(event.currentTarget.value)}
            autocomplete="off"
            spellcheck={false}
          />
        </Field>
      </form>
    </Modal>
  );
}
