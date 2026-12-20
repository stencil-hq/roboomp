// App-wide state: the instance config (GET /api/config, once per page load),
// the shared 3s overview poll (sidebar counts + Overview page), and global
// dialogs (⌘K, triage). Pages read it with `useApp()`.

import { type Accessor, createContext, createEffect, createResource, createSignal, type JSX, useContext } from "solid-js";
import { auth } from "../api/auth";
import { api } from "../api/client";
import { INJECTED } from "../api/config";
import { createPoll, type Poll } from "../api/poll";
import type { ConfigResponse, OverviewResponse } from "../api/types";

export interface AppState {
  /** GET /api/config; undefined until loaded. */
  config: Accessor<ConfigResponse | undefined>;
  /** Shared GET /api/overview poll (3s). Reuse it instead of polling overview again. */
  overview: Poll<OverviewResponse>;
  /** Instance display name (injected first, then /api/config). */
  brand: Accessor<string>;
  /** Forge web root for issue/PR links. */
  forgeUrl: Accessor<string>;
  /** True when mutations are possible (the browser holds a console session). */
  canMutate: Accessor<boolean>;
  commandOpen: Accessor<boolean>;
  setCommandOpen: (open: boolean) => void;
  /** Opens the global "Triage issue" dialog, optionally prefilled. */
  openTriage: (prefill?: string) => void;
  triage: Accessor<{ open: boolean; prefill: string }>;
  closeTriage: () => void;
}

const AppContext = createContext<AppState>();

export function useApp(): AppState {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error("useApp: no <AppProvider> above");
  return ctx;
}

export function AppProvider(props: { children: JSX.Element }) {
  // A failed load (already toasted) resolves to undefined and is retried
  // once the overview poll sees the backend again.
  const [config, { refetch }] = createResource(() => api.config().catch(() => undefined));
  const overview = createPoll((signal) => api.overview({ signal, silent: true }), 3000, { name: "Overview" });
  createEffect(() => {
    if (overview.updatedAt() && !config.loading && !config()) void refetch();
  });
  const [commandOpen, setCommandOpen] = createSignal(false);
  const [triage, setTriage] = createSignal({ open: false, prefill: "" });
  const state: AppState = {
    config: () => config.latest,
    overview,
    brand: () => config.latest?.instance.brand_name || INJECTED.brandName,
    forgeUrl: () => config.latest?.instance.forge_web_url || INJECTED.forgeWebUrl,
    canMutate: () => auth() === "unlocked",
    commandOpen,
    setCommandOpen,
    openTriage: (prefill = "") => setTriage({ open: true, prefill }),
    triage,
    closeTriage: () => setTriage((t) => ({ ...t, open: false })),
  };
  return <AppContext.Provider value={state}>{props.children}</AppContext.Provider>;
}
