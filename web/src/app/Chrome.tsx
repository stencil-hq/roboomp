// The console's bar and sidebar, for the design system's `Shell`.

import { useLocation } from "@solidjs/router";
import { Facts, Icon, NavGroup, NavHeading, NavRow, onHotkey, SearchKey, ShellMenuButton, SidebarCard, StatusDot, ThemeSwitch, type Tone, TopbarSlash } from "@stencil-hq/ui";
import { createEffect, createMemo, For, Show } from "solid-js";
import { auth, setAuth } from "../api/auth";
import { api, runAction } from "../api/client";
import { fmtDuration, repoPath } from "../api/format";
import { type Connection, connection } from "../api/health";
import { createNow } from "../api/poll";
import { RobompMark } from "./brand";
import { PAGES, pageAt, pageTrail, REPO_ICON } from "./pages";
import { useApp } from "./state";

const DOCS_URL = "https://github.com/stencil-hq/roboomp#readme";

/** Id of the element the pages render into: the target of the bar's skip link. */
export const MAIN_ID = "console-main";

/** Ends this browser's console session (DELETE /api/session) and returns to the gate. */
export async function lockConsole(): Promise<void> {
  const result = await runAction(() => api.lock(), "Console locked");
  if (result) setAuth("locked");
}

const LINK: Record<Connection, { tone: Tone; label: string }> = {
  live: { tone: "purple", label: "Live" },
  reconnecting: { tone: "red", label: "Reconnecting" },
  idle: { tone: "neutral", label: "Connecting" },
};

/** The lockup: roboomp's tile and the console's name (`ROBOMP_BRAND_NAME`, `roboomp` unless an operator set it), leading home. */
export function Brand(props: { name: string }) {
  return (
    <a class="console-brand" href="/" aria-label={`${props.name} overview`}>
      <RobompMark />
      <b class="console-brand-word">{props.name}</b>
    </a>
  );
}

export function Topbar() {
  const app = useApp();
  const location = useLocation();
  const page = createMemo(() => pageAt(location.pathname));
  const trail = () => {
    const current = page();
    return current ? pageTrail(location.pathname, current) : "";
  };
  const openSearch = () => app.setCommandOpen(true);
  // The Runs list keeps `/` for its own filter field; ⌘K still opens the palette there.
  const slashIsFree = () => location.pathname !== "/runs";
  createEffect(() => {
    if (slashIsFree()) return;
    onHotkey("mod+k", () => {
      if (!app.commandOpen()) openSearch();
    });
  });

  return (
    <div class="console-bar">
      {/* The router owns link clicks and would only rewrite the hash: the skip moves focus itself. */}
      <a
        class="console-skip"
        href={`#${MAIN_ID}`}
        on:click={(event) => {
          event.preventDefault();
          document.getElementById(MAIN_ID)?.focus();
        }}
      >
        Skip to content
      </a>
      <ShellMenuButton />
      <Brand name={app.brand()} />
      <nav class="console-crumbs" aria-label="Location">
        <Show when={page()}>
          {(current) => (
            <>
              <TopbarSlash />
              <a class="console-crumb console-crumb--page" href={current().path} aria-current={trail() ? undefined : "page"}>
                {current().label}
              </a>
            </>
          )}
        </Show>
        <Show when={trail()}>
          <TopbarSlash />
          <span class="console-crumb console-crumb--trail mono" aria-current="page" title={trail()}>
            {trail()}
          </span>
        </Show>
      </nav>
      <div class="console-bar-end">
        <span class="console-link" role="status" aria-live="polite">
          <StatusDot tone={LINK[connection()].tone} ping={connection() === "live"} label={LINK[connection()].label} />
        </span>
        <SearchKey open={app.commandOpen()} onOpen={openSearch} label="Search runs, repositories and pages" hotkeys={slashIsFree()} />
        <ThemeSwitch />
        <Show when={auth() === "unlocked"}>
          <button type="button" class="console-key" aria-label="Lock console" title="Lock console" onClick={() => void lockConsole()}>
            <Icon name="lock" size={14} aria-hidden="true" />
          </button>
        </Show>
        <a class="console-key" href={DOCS_URL} target="_blank" rel="noopener noreferrer" aria-label="Documentation" title="Documentation">
          <Icon name="book" size={14} aria-hidden="true" />
        </a>
      </div>
    </div>
  );
}

export function Sidebar() {
  const app = useApp();
  const location = useLocation();
  const now = createNow(30_000);
  const path = () => location.pathname;
  const current = createMemo(() => pageAt(path()));
  const counts = () => app.overview.data()?.counts;
  const repoCounts = createMemo(() => {
    const out = new Map<string, number>();
    for (const repo of app.overview.data()?.repos ?? []) out.set(repo.repo, repo.running + repo.queued);
    return out;
  });
  const repos = () => app.config()?.repos ?? app.overview.data()?.repos.map((r) => r.repo) ?? [];
  const lanes = () => app.overview.data()?.lanes ?? app.config()?.lanes ?? [];
  // A count is shown only when there is something to count: an idle sidebar stays quiet.
  const pageCount = (pagePath: string) => {
    const now = counts();
    const byPage: Record<string, number | undefined> = {
      "/queue": now?.queued,
      "/runs": now?.running,
      "/intake": now?.intake_active,
      "/notes": now?.notes,
    };
    return byPage[pagePath] || undefined;
  };
  const facts = () => {
    const instance = app.config()?.instance;
    const items: { label: string; value: string; mono: boolean }[] = [];
    if (instance?.bot_login) items.push({ label: "Bot", value: `@${instance.bot_login}`, mono: true });
    if (instance?.started_at) items.push({ label: "Uptime", value: fmtDuration((now() - Date.parse(instance.started_at)) / 1000), mono: true });
    for (const lane of lanes()) {
      items.push({ label: lane.name, value: `${lane.running}/${lane.capacity}${lane.queued ? ` · ${lane.queued} queued` : ""}`, mono: true });
    }
    return items;
  };

  return (
    <>
      <NavGroup>
        <NavHeading>Operate</NavHeading>
        <For each={PAGES.filter((page) => page.path !== "/repos" && page.path !== "/setup")}>
          {(page) => (
            <NavRow href={page.path} active={current() === page} icon={page.icon} count={pageCount(page.path)}>
              {page.label}
            </NavRow>
          )}
        </For>
      </NavGroup>

      <NavGroup>
        <NavHeading>Repositories</NavHeading>
        <NavRow href="/repos" active={path() === "/repos"} icon="grid">
          All repositories
        </NavRow>
        <For each={repos()}>
          {(repo) => (
            <NavRow
              class="mono"
              href={repoPath(repo)}
              active={path() === repoPath(repo) || path().startsWith(`${repoPath(repo)}/`)}
              icon={REPO_ICON}
              count={repoCounts().get(repo) || undefined}
              title={repo}
            >
              {repo}
            </NavRow>
          )}
        </For>
      </NavGroup>

      <NavGroup>
        <NavHeading>Configure</NavHeading>
        <NavRow href="/setup" active={current()?.path === "/setup"} icon="settings">
          Setup
        </NavRow>
      </NavGroup>

      <SidebarCard class="console-instance" title={app.config() ? `roboomp ${app.config()?.instance.version}` : "roboomp"} icon="server">
        <Show when={facts().length} fallback="Reading the instance…">
          <Facts items={facts()} />
        </Show>
      </SidebarCard>
    </>
  );
}
