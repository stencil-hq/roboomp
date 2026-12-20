// Configuration injected by FastAPI at request time. The server replaces the
// `__ROBOMP_CONFIG__` sentinel in `static/index.html` with a JSON blob so the
// SPA never needs to make an extra round-trip just to learn whether the
// trigger surface is enabled, what to call itself, or where the forge lives.

export interface AppConfig {
  replayEnabled: boolean;
  replayToken: string;
  brandName: string;
  forgeWebUrl: string;
  releaseSentinelEnabled: boolean;
}

const DEFAULT_CONFIG: AppConfig = {
  replayEnabled: false,
  replayToken: "",
  brandName: "roboomp",
  forgeWebUrl: "https://github.com",
  releaseSentinelEnabled: false,
};

function readConfig(): AppConfig {
  // Unit tests import modules (e.g. `format.ts`) without a DOM; fall back to
  // defaults so link builders still produce github.com URLs there.
  if (typeof document === "undefined") return DEFAULT_CONFIG;
  const text = document.getElementById("robomp-config")?.textContent?.trim();
  if (!text || text === "__ROBOMP_CONFIG__") return DEFAULT_CONFIG;
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed === null || typeof parsed !== "object") return DEFAULT_CONFIG;
    const record = parsed as Record<string, unknown>;
    return {
      replayEnabled: Boolean(record.replayEnabled),
      replayToken: typeof record.replayToken === "string" ? record.replayToken : "",
      brandName:
        typeof record.brandName === "string" && record.brandName ? record.brandName : DEFAULT_CONFIG.brandName,
      forgeWebUrl:
        typeof record.forgeWebUrl === "string" && record.forgeWebUrl
          ? record.forgeWebUrl.replace(/\/+$/, "")
          : DEFAULT_CONFIG.forgeWebUrl,
      releaseSentinelEnabled: Boolean(record.releaseSentinelEnabled),
    };
  } catch {
    return DEFAULT_CONFIG;
  }
}

export const CONFIG: AppConfig = readConfig();

export const AUTH_HEADERS: Readonly<Record<string, string>> = CONFIG.replayEnabled
  ? Object.freeze({ "X-Robomp-Replay-Token": CONFIG.replayToken })
  : Object.freeze({});

export const POLL_INTERVAL_MS = 3000;
