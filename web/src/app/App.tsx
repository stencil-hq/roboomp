// Root: router (history mode), auth gate, app state, the chassis, ⌘K, toasts.

import { Route, Router, type RouteSectionProps } from "@solidjs/router";
import { LinkButton, Shell, StatusPage, Toaster, theme } from "@stencil-hq/ui";
import { createEffect, lazy } from "solid-js";
import OverviewPage from "../pages/overview";
import { AuthGate } from "./AuthGate";
import { MAIN_ID, Sidebar, Topbar } from "./Chrome";
import { CommandPalette, TriageDialog } from "./Commands";
import { useTitle } from "./kit";
import { AppProvider } from "./state";
import "./console.css";

const QueuePage = lazy(() => import("../pages/queue"));
const RunsPage = lazy(() => import("../pages/runs"));
const RunPage = lazy(() => import("../pages/run"));
const IntakePage = lazy(() => import("../pages/intake"));
const LogsPage = lazy(() => import("../pages/logs"));
const NotesPage = lazy(() => import("../pages/notes"));
const ReposPage = lazy(() => import("../pages/repos"));
const RepoPage = lazy(() => import("../pages/repo"));
const SetupPage = lazy(() => import("../pages/setup"));

function Root(props: RouteSectionProps) {
  // The browser's own chrome follows the wall: the flip has already swapped the tokens when `theme` changes.
  createEffect(() => {
    theme();
    const wall = getComputedStyle(document.documentElement).getPropertyValue("--wall").trim();
    if (wall) document.querySelector('meta[name="theme-color"]')?.setAttribute("content", wall);
  });
  return (
    <>
      <AuthGate>
        <AppProvider>
          <Shell topbar={<Topbar />} sidebar={<Sidebar />}>
            <div id={MAIN_ID} class="console-main" tabIndex={-1}>
              {props.children}
            </div>
          </Shell>
          <CommandPalette />
          <TriageDialog />
        </AppProvider>
      </AuthGate>
      <Toaster />
    </>
  );
}

function NotFound() {
  useTitle(() => "Not found");
  return (
    <StatusPage
      code="404"
      title="Not found"
      actions={
        <LinkButton href="/" icon="home">
          Back to overview
        </LinkButton>
      }
    >
      Nothing lives at this address.
    </StatusPage>
  );
}

/** Route table (contract §2). Each page lives in `pages/<name>/index.tsx`. */
export function App() {
  return (
    <Router root={Root}>
      <Route path="/" component={OverviewPage} />
      <Route path="/queue" component={QueuePage} />
      <Route path="/runs" component={RunsPage} />
      <Route path="/runs/:delivery" component={RunPage} />
      <Route path="/intake" component={IntakePage} />
      <Route path="/notes" component={NotesPage} />
      <Route path="/logs" component={LogsPage} />
      <Route path="/repos" component={ReposPage} />
      <Route path="/repos/:owner/:name" component={RepoPage} />
      <Route path="/setup" component={SetupPage} />
      <Route path="*404" component={NotFound} />
    </Router>
  );
}
