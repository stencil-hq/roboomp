// Console session state. Without a replay token the console is open. With
// one, the browser authenticates with the HttpOnly `robomp_console` cookie
// (POST /api/session exchanges the token for it); JS never sees or sends the
// token, and any 401 from the API drops the app back to the unlock gate.

import { createSignal } from "solid-js";
import { INJECTED } from "./config";

export type AuthState =
  /** Waiting for GET /api/session. */
  | "checking"
  /** No replay token configured: the console needs no unlock. */
  | "open"
  /** Unauthenticated: show the unlock gate. */
  | "locked"
  | "unlocked";

const [auth, setAuth] = createSignal<AuthState>(INJECTED.authEnabled ? "checking" : "open");

/** Current session state (reactive) and its setter (used by the gate). */
export { auth, setAuth };

/** The console app may mount: it is open, or this browser unlocked it. */
export const admitted = (): boolean => auth() === "open" || auth() === "unlocked";

/** A request came back 401 "unauthenticated" (cookie missing, expired, token rotated or newly configured). */
export function reportUnauthenticated(): void {
  setAuth("locked");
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
  if (!checker || !admitted() || now - lastCheck < 5000) return;
  lastCheck = now;
  void checker();
}
