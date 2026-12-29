// The console's top-level pages, as the sidebar, the bar's crumb and ⌘K list them.

import type { IconName } from "@stencil-hq/ui";

export interface ConsolePage {
  path: string;
  label: string;
  icon: IconName;
  /** Extra words ⌘K matches but does not show. */
  keywords: string;
}

export const PAGES: readonly ConsolePage[] = [
  { path: "/", label: "Overview", icon: "home", keywords: "dashboard home stats" },
  { path: "/queue", label: "Queue", icon: "layers", keywords: "lanes backlog pending promote" },
  { path: "/runs", label: "Runs", icon: "activity", keywords: "events history deliveries" },
  { path: "/intake", label: "Intake", icon: "radio", keywords: "intake crashes performance profiles pull queue" },
  { path: "/notes", label: "Notes", icon: "book", keywords: "memory lessons regressions retro invariants pitfalls" },
  { path: "/logs", label: "Logs", icon: "terminal", keywords: "tail errors log" },
  { path: "/repos", label: "Repositories", icon: "grid", keywords: "repos projects" },
  { path: "/setup", label: "Setup", icon: "settings", keywords: "doctor checks config webhook labels" },
];

/** Icon of one repository, wherever a row names one. */
export const REPO_ICON: IconName = "branch";

/** The page a location belongs to: the longest path that is the location or an ancestor of it. */
export function pageAt(pathname: string): ConsolePage | undefined {
  let best: ConsolePage | undefined;
  for (const page of PAGES) {
    const under = page.path === "/" ? pathname === "/" : pathname === page.path || pathname.startsWith(`${page.path}/`);
    if (under && (!best || page.path.length > best.path.length)) best = page;
  }
  return best;
}

/** What follows the page in the crumb: the rest of the path, decoded (`owner/name`, a delivery id). */
export function pageTrail(pathname: string, page: ConsolePage): string {
  const rest = pathname.slice(page.path.length).replace(/^\/+|\/+$/g, "");
  if (!rest) return "";
  try {
    return decodeURIComponent(rest);
  } catch {
    return rest;
  }
}
