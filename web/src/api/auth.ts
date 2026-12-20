// Console session state. The browser authenticates with the HttpOnly
// `robomp_console` cookie (POST /api/session exchanges the replay token for
// it); JS never sees or sends the token. Any 401 from the API drops the app
// back to the unlock gate, any 503 "console disabled" to the disabled notice.

import { createSignal } from "solid-js";
import { INJECTED } from "./config";

export type AuthState =
  /** Waiting for GET /api/session. */
  | "checking"
  /** No replay token configured: the console API answers 503. */
  | "disabled"
  /** Unauthenticated: show the unlock gate. */
  | "locked"
  | "unlocked";

const [auth, setAuth] = createSignal<AuthState>(INJECTED.authEnabled ? "checking" : "disabled");

/** Current session state (reactive) and its setter (used by the gate). */
export { auth, setAuth };

/** A request came back 401 "unauthenticated" (cookie missing, expired or token rotated). */
export function reportUnauthenticated(): void {
  if (auth() !== "disabled") setAuth("locked");
}

/** A request came back 503 "console disabled". */
export function reportDisabled(): void {
  setAuth("disabled");
}

let checker: (() => Promise<void>) | null = null;
let lastCheck = 0;

/** The gate registers how to re-check the session (GET /api/session). */
export function registerSessionCheck(fn: () => Promise<void>): void {
  checker = fn;
}

/**
 * Re-checks the session after an opaque failure (an EventSource error carries
 * no status). Throttled so a flapping stream cannot hammer the endpoint.
 */
export function requestSessionCheck(): void {
  const now = Date.now();
  if (!checker || auth() !== "unlocked" || now - lastCheck < 5000) return;
  lastCheck = now;
  void checker();
}
