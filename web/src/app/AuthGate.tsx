// Console auth gate. The app (and every poll/stream in it) mounts only while
// the browser holds a session; otherwise a chrome-only frame shows the unlock
// form or the "console disabled" notice. The router stays mounted around the
// gate, so the current URL survives a lock/unlock round trip.

import { createEffect, createSignal, type JSX, onMount, Show } from "solid-js";
import { auth, registerSessionCheck, setAuth } from "../api/auth";
import { ApiError, api } from "../api/client";
import { INJECTED } from "../api/config";
import { Button, Callout, Card, CodeBlock, EmptyState, Field, Icon, Input, installSpotlight } from "../ui";
import { RobompMark } from "./layout";

async function checkSession(): Promise<"ok" | "unreachable"> {
  try {
    const session = await api.session({ silent: true });
    if (session.auth_enabled === false) setAuth("disabled");
    else setAuth(session.authenticated ? "unlocked" : "locked");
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
    const state = auth();
    if (state === "locked") document.title = `Unlock · ${INJECTED.brandName}`;
    else if (state === "disabled") document.title = `Console disabled · ${INJECTED.brandName}`;
  });
  return (
    <Show when={auth() === "unlocked"} fallback={<GateFrame state={auth()} unreachable={unreachable()} onRetry={() => void check()} />}>
      {props.children}
    </Show>
  );
}

function GateFrame(props: { state: string; unreachable: boolean; onRetry: () => void }) {
  onMount(installSpotlight);
  return (
    <div class="rb-gate">
      <div class="rb-ambient" aria-hidden="true" />
      <header class="rb-gate-top">
        <span class="rb-brand">
          <RobompMark class="rb-brand-mark" />
          roboomp
        </span>
        <span class="rb-topbar-slash" aria-hidden="true">
          /
        </span>
        <span class="rb-crumb">{INJECTED.brandName}</span>
      </header>
      <main class="rb-gate-panel" id="rb-main">
        <Show when={props.state === "locked"}>
          <UnlockCard />
        </Show>
        <Show when={props.state === "disabled"}>
          <DisabledNotice />
        </Show>
        <Show when={props.state === "checking"}>
          <Show when={props.unreachable} fallback={<p class="rb-gate-checking rb-muted">Checking session…</p>}>
            <div class="rb-gate-card rb-rise">
              <Callout tone="danger" lead="Server unreachable.">
                The roboomp server did not answer GET /api/session.
              </Callout>
              <Button onClick={() => props.onRetry()} icon={<Icon name="refresh" size={14} />}>
                Try again
              </Button>
            </div>
          </Show>
        </Show>
      </main>
    </div>
  );
}

function UnlockCard() {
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
    <Card class="rb-gate-card rb-rise" spotlight>
      <form class="rb-gate-form" onSubmit={(event) => void submit(event)}>
        <div class="rb-empty-icon rb-gate-icon" aria-hidden="true">
          <Icon name="lock" size={20} />
        </div>
        <div class="rb-gate-head">
          <h1 class="rb-gate-title">Unlock console</h1>
          <p class="rb-gate-sub">
            Enter the replay token for <b>{INJECTED.brandName}</b>.
          </p>
        </div>
        {/* Lets password managers file the token under this console. */}
        <input class="rb-sr-only" type="text" name="username" autocomplete="username" value={`robomp@${location.host}`} readOnly tabIndex={-1} aria-hidden="true" />
        <Field label="Replay token" for="rb-unlock-token" error={error()}>
          <Input
            ref={input}
            id="rb-unlock-token"
            type="password"
            name="password"
            autocomplete="current-password"
            spellcheck={false}
            placeholder="ROBOMP_REPLAY_TOKEN"
            value={token()}
            error={Boolean(error())}
            onInput={(event) => {
              setToken(event.currentTarget.value);
              setError(undefined);
            }}
          />
        </Field>
        <Button type="submit" variant="primary" size="lg" class="rb-gate-submit" busy={busy()} disabled={!token()}>
          Unlock
        </Button>
        <p class="rb-gate-help">
          The token is <code class="rb-inline-code">ROBOMP_REPLAY_TOKEN</code> in the deployment's <code class="rb-inline-code">.env</code>.
          This browser stays unlocked for 30 days, or until the token changes.
        </p>
      </form>
    </Card>
  );
}

function DisabledNotice() {
  return (
    <Card class="rb-gate-wide rb-rise">
      <EmptyState icon="lock" title="Console disabled">
        No replay token is configured, so the console API is switched off. Set <code class="rb-inline-code">ROBOMP_REPLAY_TOKEN</code> in the
        deployment's <code class="rb-inline-code">.env</code> and restart roboomp, then unlock this page with that token.
      </EmptyState>
      <CodeBlock filename=".env" copy>
        {"# generate a value with: openssl rand -hex 32\nROBOMP_REPLAY_TOKEN="}
      </CodeBlock>
    </Card>
  );
}
