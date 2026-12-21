// First-paint configuration injected by FastAPI: `dashboard.render_index`
// replaces the `__ROBOMP_CONFIG__` sentinel in index.html with a JSON blob.
// The full instance config (lanes, repos, version) comes from GET /api/config.
// It holds no secret: the browser authenticates with an HttpOnly session cookie
// obtained at POST /api/session (see auth.ts).

export interface InjectedConfig {
  /** A replay token is configured; false means the console is open (no unlock). */
  authEnabled: boolean;
  brandName: string;
  forgeWebUrl: string;
  releaseSentinelEnabled: boolean;
}

// Unknown (raw sentinel, garbage): assume auth and let GET /api/session decide.
const DEFAULTS: InjectedConfig = {
  authEnabled: true,
  brandName: "roboomp",
  forgeWebUrl: "https://github.com",
  releaseSentinelEnabled: false,
};

/** Parses the injected blob; returns defaults for the raw sentinel (vite dev) or garbage. */
export function parseInjectedConfig(text: string | null | undefined): InjectedConfig {
  const raw = text?.trim();
  if (!raw || raw === "__ROBOMP_CONFIG__") return DEFAULTS;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return DEFAULTS;
  }
  if (parsed === null || typeof parsed !== "object") return DEFAULTS;
  const r = parsed as Record<string, unknown>;
  return {
    authEnabled: r.authEnabled !== false,
    brandName: typeof r.brandName === "string" && r.brandName ? r.brandName : DEFAULTS.brandName,
    forgeWebUrl: typeof r.forgeWebUrl === "string" && r.forgeWebUrl ? r.forgeWebUrl.replace(/\/+$/, "") : DEFAULTS.forgeWebUrl,
    releaseSentinelEnabled: r.releaseSentinelEnabled === true,
  };
}

export const INJECTED: InjectedConfig = parseInjectedConfig(
  typeof document === "undefined" ? null : document.getElementById("robomp-config")?.textContent,
);
