// ⌘K: jump to pages, repos and runs (server search by repo#n / delivery
// prefix / title), plus actions. Also the global "Triage issue" dialog.

import { useNavigate } from "@solidjs/router";
import { createEffect, createMemo, createSignal, on, onCleanup } from "solid-js";
import { auth } from "../api/auth";
import { api, runAction } from "../api/client";
import { parseIssueRef, repoPath, runPath, runTarget, stateLabel } from "../api/format";
import type { RunSummary } from "../api/types";
import { Button, type CommandGroup, CommandMenu, Field, Input, Modal, onHotkey } from "../ui";
import { lockConsole } from "./Chrome";
import { useApp } from "./state";

const PAGES = [
  { path: "/", label: "Overview", icon: "home", keywords: "dashboard home stats" },
  { path: "/queue", label: "Queue", icon: "queue", keywords: "lanes backlog pending promote" },
  { path: "/runs", label: "Runs", icon: "activity", keywords: "events history deliveries" },
  { path: "/logs", label: "Logs", icon: "terminal", keywords: "tail errors log" },
  { path: "/repos", label: "Repositories", icon: "grid", keywords: "repos projects" },
  { path: "/setup", label: "Setup", icon: "settings", keywords: "doctor checks config webhook labels" },
] as const;

export function CommandPalette() {
  const app = useApp();
  const navigate = useNavigate();
  const [query, setQuery] = createSignal("");
  const [runs, setRuns] = createSignal<RunSummary[]>([]);
  const [loading, setLoading] = createSignal(false);

  onHotkey("mod+k", () => app.setCommandOpen(!app.commandOpen()));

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

  const close = () => {
    app.setCommandOpen(false);
    setQuery("");
  };

  const groups = createMemo<CommandGroup[]>(() => {
    const repos = app.config()?.repos ?? [];
    const ref = parseIssueRef(query());
    const actions: CommandGroup["items"] = [];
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
          icon: "inbox",
          keywords: "backlog queue untouched",
          onSelect: () => navigate(`${repoPath(repo)}?tab=backlog`),
        });
      }
      actions.push({
        id: "act:online",
        label: "Run online checks",
        icon: "shield",
        keywords: "doctor setup forge webhook",
        onSelect: () => navigate("/setup?online=1"),
      });
      if (auth() === "unlocked") {
        actions.push({ id: "act:lock", label: "Lock console", icon: "lock", keywords: "logout sign out session", onSelect: () => void lockConsole() });
      }
    }
    return [
      {
        label: "Runs",
        filter: false,
        items: runs().map((run) => ({
          id: `run:${run.delivery_id}`,
          label: `${runTarget(run)}${run.title ? ` · ${run.title}` : ""}`,
          icon: "activity",
          hint: stateLabel(run.state),
          onSelect: () => navigate(runPath(run.delivery_id)),
        })),
      },
      {
        label: "Pages",
        items: PAGES.map((page) => ({
          id: `page:${page.path}`,
          label: page.label,
          icon: page.icon,
          keywords: page.keywords,
          onSelect: () => navigate(page.path),
        })),
      },
      {
        label: "Repositories",
        items: repos.map((repo) => ({
          id: `repo:${repo}`,
          label: repo,
          icon: "repo",
          keywords: "repository",
          onSelect: () => navigate(repoPath(repo)),
        })),
      },
      { label: "Actions", items: actions },
    ];
  });

  return (
    <CommandMenu
      open={app.commandOpen()}
      onClose={close}
      query={query()}
      onQueryChange={setQuery}
      groups={groups()}
      loading={loading()}
      placeholder="Jump to a page, repo, or run (owner/repo#123, delivery id)…"
      emptyText={loading() ? "Searching runs…" : "No matches"}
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
          <Button variant="primary" busy={busy()} disabled={!ref()} onClick={() => void submit()}>
            Queue triage
          </Button>
        </>
      }
    >
      <form class="rb-triage-form" onSubmit={(event) => void submit(event)}>
        <Field
          label="Issue"
          for="rb-triage-issue"
          helper="owner/repo#123 or an issue URL. The repo must be served by this instance."
          error={value().trim() && !ref() ? "Not an issue reference" : undefined}
        >
          <Input
            id="rb-triage-issue"
            data-autofocus
            placeholder="can1357/oh-my-pi#412"
            value={value()}
            onInput={(event) => setValue(event.currentTarget.value)}
            error={Boolean(value().trim() && !ref())}
            autocomplete="off"
            spellcheck={false}
          />
        </Field>
      </form>
    </Modal>
  );
}
