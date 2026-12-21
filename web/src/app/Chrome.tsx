// Topbar and sidebar of the console shell.

import { useLocation } from "@solidjs/router";
import { createEffect, createMemo, For, on, Show } from "solid-js";
import { auth, setAuth } from "../api/auth";
import { api, runAction } from "../api/client";
import { fmtDuration, repoPath } from "../api/format";
import { connection } from "../api/health";
import { createNow } from "../api/poll";
import { Icon, IconButton, NavGroup, NavHeading, NavRow, SearchTrigger, ShellMenuButton, SidebarCard, StatusDot, TopbarSlash, useShellNav } from "../ui";
import { RobompMark } from "./layout";
import { useApp } from "./state";

const DOCS_URL = "https://github.com/stencil-hq/roboomp#readme";

/** Ends this browser's console session (DELETE /api/session) and returns to the gate. */
export async function lockConsole(): Promise<void> {
  const result = await runAction(() => api.lock(), "Console locked");
  if (result) setAuth("locked");
}

export function Topbar() {
  const app = useApp();
  const state = connection;
  return (
    <>
      <ShellMenuButton />
      <a class="rb-brand" href="/" aria-label="roboomp overview">
        <RobompMark class="rb-brand-mark" />
        roboomp
      </a>
      <TopbarSlash />
      <span class="rb-crumb" title={app.config()?.instance.bot_login ? `@${app.config()?.instance.bot_login}` : undefined}>
        {app.brand()}
      </span>
      <span class="rb-topbar-spacer" />
      <div class="rb-topbar-tools">
        <SearchTrigger placeholder="Search runs, repos, pages…" onClick={() => app.setCommandOpen(true)} />
        <span class="rb-live" data-state={state()} role="status" aria-live="polite">
          <StatusDot tone={state() === "live" ? "live" : state() === "reconnecting" ? "warning" : "idle"} ping={state() === "live"} />
          <span class="rb-live-word">{state() === "live" ? "live" : state() === "reconnecting" ? "reconnecting" : "connecting"}</span>
        </span>
        <Show when={auth() === "unlocked"}>
          <IconButton label="Lock console" onClick={() => void lockConsole()}>
            <Icon name="lock" />
          </IconButton>
        </Show>
        <a class="rb-icon-btn" href={DOCS_URL} target="_blank" rel="noopener noreferrer" aria-label="Documentation" title="Documentation">
          <Icon name="book" />
        </a>
      </div>
    </>
  );
}

export function Sidebar() {
  const app = useApp();
  const location = useLocation();
  const now = createNow(30_000);
  const path = () => location.pathname;
  const nav = useShellNav();
  createEffect(on(path, () => nav.setOpen(false), { defer: true }));
  const under = (prefix: string) => path() === prefix || path().startsWith(`${prefix}/`);
  const counts = () => app.overview.data()?.counts;
  const repoCounts = createMemo(() => {
    const out = new Map<string, number>();
    for (const repo of app.overview.data()?.repos ?? []) out.set(repo.repo, repo.running + repo.queued);
    return out;
  });
  const repos = () => app.config()?.repos ?? app.overview.data()?.repos.map((r) => r.repo) ?? [];
  const lanes = () => app.overview.data()?.lanes ?? app.config()?.lanes ?? [];
  const uptime = () => {
    const started = app.config()?.instance.started_at;
    return started ? fmtDuration((now() - Date.parse(started)) / 1000) : null;
  };

  return (
    <>
      <NavGroup label="Operate">
        <NavHeading>Operate</NavHeading>
        <NavRow href="/" active={path() === "/"} icon={<Icon name="home" />}>
          Overview
        </NavRow>
        <NavRow href="/queue" active={under("/queue")} icon={<Icon name="queue" />} count={counts()?.queued}>
          Queue
        </NavRow>
        <NavRow href="/runs" active={under("/runs")} icon={<Icon name="activity" />} count={counts()?.running}>
          Runs
        </NavRow>
        <NavRow href="/logs" active={under("/logs")} icon={<Icon name="terminal" />}>
          Logs
        </NavRow>
      </NavGroup>

      <NavGroup label="Repositories">
        <NavHeading
          action={
            <a href="/repos" aria-label="All repositories" title="All repositories">
              <Icon name="grid" size={14} />
            </a>
          }
        >
          Repositories
        </NavHeading>
        <Show when={path() === "/repos"}>
          <NavRow href="/repos" active icon={<Icon name="grid" />}>
            All repositories
          </NavRow>
        </Show>
        <For each={repos()}>
          {(repo) => (
            <NavRow href={repoPath(repo)} active={under(repoPath(repo))} icon={<Icon name="repo" />} count={repoCounts().get(repo)} mono title={repo}>
              {repo}
            </NavRow>
          )}
        </For>
      </NavGroup>

      <NavGroup label="Configure">
        <NavHeading>Configure</NavHeading>
        <NavRow href="/setup" active={under("/setup")} icon={<Icon name="settings" />}>
          Setup
        </NavRow>
      </NavGroup>

      <SidebarCard title={app.config() ? `roboomp ${app.config()?.instance.version}` : "roboomp"} icon={<Icon name="robot" size={14} />}>
        <div class="rb-side-meta">
          <Show when={uptime()}>
            <div class="rb-side-meta-row">
              <span>Uptime</span>
              <b>{uptime()}</b>
            </div>
          </Show>
          <For each={lanes()}>
            {(lane) => (
              <div class="rb-side-meta-row">
                <span class="rb-truncate">Lane {lane.name}</span>
                <b>
                  {lane.running}/{lane.capacity}
                  <Show when={lane.queued}>{` · ${lane.queued}q`}</Show>
                </b>
              </div>
            )}
          </For>
        </div>
      </SidebarCard>
    </>
  );
}
