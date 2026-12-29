// Console auth gate. The app (and every poll/stream in it) mounts while the
// browser holds a session; otherwise the bare chassis shows the unlock plate.
// The router stays mounted around the gate, so the current URL survives a
// lock/unlock round trip.

import { Button, Callout, Field, Masthead, Pane, PasswordInput, Shell, Spinner, ThemeSwitch, Wall } from "@stencil-hq/ui";
import { createEffect, createSignal, type JSX, Match, onMount, Show, Switch } from "solid-js";
import { admitted, auth, registerSessionCheck, setAuth } from "../api/auth";
import { ApiError, api } from "../api/client";
import { INJECTED } from "../api/config";
import { Brand, MAIN_ID } from "./Chrome";

async function checkSession(): Promise<"ok" | "unreachable"> {
  try {
    const session = await api.session({ silent: true });
    setAuth(session.auth_enabled === false ? "open" : session.authenticated ? "unlocked" : "locked");
    return "ok";
  } catch {
    return "unreachable";
  }
}

export function AuthGate(props: { children: JSX.Element }) {
  const [unreachable, setUnreachable] = createSignal(false);
  const check = async () => {
    const result = await checkSession();
    // Only the first check blocks on reachability; later ones (stream errors)
    // leave an unlocked app to its own reconnect handling.
    setUnreachable(result === "unreachable" && auth() === "checking");
  };
  registerSessionCheck(check);
  onMount(() => {
    if (auth() === "checking") void check();
  });
  createEffect(() => {
    if (auth() === "locked") document.title = `Unlock · ${INJECTED.brandName}`;
  });
  return (
    <Show when={admitted()} fallback={<GateFrame locked={auth() === "locked"} unreachable={unreachable()} onRetry={() => void check()} />}>
      {props.children}
    </Show>
  );
}

/** The chassis without its sidebar: the bar carries the brand and the polarity key, the wall carries one plate. */
function GateFrame(props: { locked: boolean; unreachable: boolean; onRetry: () => void }) {
  return (
    <Shell
      topbar={
        <div class="console-bar">
          <Brand name={INJECTED.brandName} />
          <div class="console-bar-end">
            <ThemeSwitch />
          </div>
        </div>
      }
    >
      <div id={MAIN_ID} class="console-gate">
        <Wall>
          <Switch
            fallback={
              <Pane cols={6} col={6} row={3}>
                <div class="console-gate-wait">
                  <Spinner label="Checking session" />
                  <span aria-hidden="true">Checking session…</span>
                </div>
              </Pane>
            }
          >
            <Match when={props.locked}>
              <Masthead
                cols={7}
                rows={4}
                eyebrow="Operator console"
                title="Console locked"
                lede="Runs, queues and traces are behind the replay token. This browser stays unlocked for 30 days, or until the token changes."
              />
              <UnlockPlate />
            </Match>
            <Match when={props.unreachable}>
              <Pane code="ERR" title="Server unreachable" cols={6} col={6} row={3}>
                <div class="console-gate-form">
                  <Callout tone="red" lead="No answer.">
                    The roboomp server did not answer <code class="console-code">GET /api/session</code>.
                  </Callout>
                  <Button icon="refresh" onClick={() => props.onRetry()}>
                    Try again
                  </Button>
                </div>
              </Pane>
            </Match>
          </Switch>
        </Wall>
      </div>
    </Shell>
  );
}

function UnlockPlate() {
  const [token, setToken] = createSignal("");
  const [error, setError] = createSignal<string>();
  const [busy, setBusy] = createSignal(false);
  let input: HTMLInputElement | undefined;
  onMount(() => input?.focus());

  const submit = async (event: Event) => {
    event.preventDefault();
    if (!token() || busy()) return;
    setBusy(true);
    setError(undefined);
    try {
      await api.unlock(token());
      setToken("");
      setAuth("unlocked");
    } catch (cause) {
      const status = cause instanceof ApiError ? cause.status : 0;
      setError(status === 401 ? "That token is not right. Check ROBOMP_REPLAY_TOKEN and try again." : cause instanceof ApiError ? cause.detail : String(cause));
      input?.select();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Pane
      code="KEY"
      title="Unlock console"
      cols={5}
      rows={4}
      col={10}
      row={2}
      foot={
        <span>
          <span class="console-gate-env">ROBOMP_REPLAY_TOKEN</span> in the deployment's <span class="console-gate-env">.env</span>
        </span>
      }
    >
      <form class="console-gate-form" onSubmit={(event) => void submit(event)}>
        {/* Lets password managers file the token under this console. */}
        <input class="sr-only" type="text" name="username" autocomplete="username" value={`robomp@${location.host}`} readOnly tabIndex={-1} aria-hidden="true" />
        <Field label="Replay token" error={error()}>
          <PasswordInput
            ref={input}
            name="password"
            spellcheck={false}
            placeholder="ROBOMP_REPLAY_TOKEN"
            value={token()}
            onInput={(event) => {
              setToken(event.currentTarget.value);
              setError(undefined);
            }}
          />
        </Field>
        <Button type="submit" variant="primary" size="lg" block icon="unlock" busy={busy()} disabled={!token()}>
          Unlock
        </Button>
      </form>
    </Pane>
  );
}
