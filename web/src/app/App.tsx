// Root: router (history mode), auth gate, app state, shell chrome, ⌘K, toasts.

import { Route, Router, type RouteSectionProps } from "@solidjs/router";
import { lazy } from "solid-js";
import OverviewPage from "../pages/overview";
import { Button, Shell, Toaster } from "../ui";
import { AuthGate } from "./AuthGate";
import { Sidebar, Topbar } from "./Chrome";
import { CommandPalette, TriageDialog } from "./Commands";
import { Placeholder } from "./Placeholder";
import { AppProvider } from "./state";
import "./app.css";

const QueuePage = lazy(() => import("../pages/queue"));
const RunsPage = lazy(() => import("../pages/runs"));
const RunPage = lazy(() => import("../pages/run"));
const LogsPage = lazy(() => import("../pages/logs"));
const ReposPage = lazy(() => import("../pages/repos"));
const RepoPage = lazy(() => import("../pages/repo"));
const SetupPage = lazy(() => import("../pages/setup"));

function Root(props: RouteSectionProps) {
  return (
    <>
      <AuthGate>
        <AppProvider>
          <Shell topbar={<Topbar />} sidebar={<Sidebar />}>
            {props.children}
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
  return (
    <Placeholder crumb="404" title="Not found" icon="ban">
      <span>Nothing lives at this address.</span>
      <span class="rb-row">
        <Button href="/" variant="secondary" size="sm">
          Back to overview
        </Button>
      </span>
    </Placeholder>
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
      <Route path="/logs" component={LogsPage} />
      <Route path="/repos" component={ReposPage} />
      <Route path="/repos/:owner/:name" component={RepoPage} />
      <Route path="/setup" component={SetupPage} />
      <Route path="*404" component={NotFound} />
    </Router>
  );
}
