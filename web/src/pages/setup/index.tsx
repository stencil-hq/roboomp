// Setup: an install-guide checklist. Offline checks (GET /api/setup) load on
// arrival; "Run online checks" (POST /api/setup/check) replaces them with the
// forge-backed result. Per-repo fixes run inline. Config itself is
// operator-owned, so the page shows snippets and commands, never edits files.
// Deep link: /setup?online=1 runs the online checks on arrival.

import { useSearchParams } from "@solidjs/router";
import { createEffect, createMemo, createSignal, For, type JSX, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtRelative, repoPath } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { Check, SetupResponse } from "../../api/types";
import { PageHeader, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Callout, Card, CardHeader, Chip, CodeBlock, CopyButton, EmptyState, Hero, Icon, StatusLine, toast } from "../../ui";
import { LabelSyncModal } from "./labels";
import { type CheckSummary, fixCopyText, fixParts, type SectionId, sectionOf, statusTone, summarize } from "./model";
import "./setup.css";

interface ActionState {
  busy?: boolean;
  /** Result line under the check (success or neutral outcome). */
  note?: string;
  /** 501 from ensure-webhook: the server cannot do it; show the operator instruction. */
  unsupported?: string;
}

const SECTIONS: { id: SectionId; title: string; sub: string }[] = [
  { id: "config", title: "Configuration", sub: "Manifests, lanes and the repositories they serve" },
  { id: "runtime", title: "Runtime", sub: "The omp CLI, toolchains and the model gateway on this host" },
  { id: "forge", title: "Forge", sub: "Credentials and the bot account, verified against the forge" },
];

export default function SetupPage() {
  const app = useApp();
  const now = createNow(1000);
  const [search, setSearch] = useSearchParams<{ online?: string }>();
  useTitle(() => "Setup");

  const offline = createPoll((signal) => api.setup({ signal, silent: true }), 60000, { name: "Setup" });
  const [online, setOnline] = createSignal<{ data: SetupResponse; at: number } | null>(null);
  const [checking, setChecking] = createSignal(false);
  const [onlineError, setOnlineError] = createSignal<string | null>(null);
  const [actions, setActions] = createSignal<Record<string, ActionState>>({});
  const [labelsRepo, setLabelsRepo] = createSignal<string | null>(null);

  const data = () => online()?.data ?? offline.data();
  const patch = (key: string, state: ActionState) => setActions((prev) => ({ ...prev, [key]: state }));

  const runOnline = async () => {
    if (checking()) return;
    if (search.online !== "1") setSearch({ online: "1" }, { replace: true });
    setChecking(true);
    setOnlineError(null);
    try {
      const result = await api.setupCheck({ silent: true });
      setOnline({ data: result, at: Date.now() });
      setActions({});
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      setOnlineError(`${error.status ? `${error.status} · ` : ""}${error.detail}`);
    } finally {
      setChecking(false);
    }
  };

  // /setup?online=1 runs the checks once on arrival (they need the replay token).
  let autoRan = false;
  createEffect(() => {
    if (autoRan || search.online !== "1" || !app.canMutate()) return;
    autoRan = true;
    void runOnline();
  });

  const ensureWebhook = async (repo: string) => {
    const key = `${repo}:ensure_webhook`;
    patch(key, { busy: true });
    try {
      const { hook } = await api.ensureWebhook(repo, { silent: true });
      patch(key, { note: `Webhook ${hook.id} ${hook.active ? "active" : "inactive"} → ${hook.url} (${hook.events.length} events). Re-run online checks to confirm.` });
      toast(`Webhook ensured on ${repo}`, { tone: "success" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 501) return patch(key, { unsupported: error.detail });
      patch(key, {});
      toast("Could not ensure the webhook", { tone: "danger", description: `${error.status ? `${error.status} · ` : ""}${error.detail}` });
    }
  };

  const acceptInvitation = async (repo: string) => {
    const key = `${repo}:accept_invitation`;
    patch(key, { busy: true });
    try {
      const { accepted } = await api.acceptInvitation(repo);
      patch(key, { note: accepted ? "Invitation accepted. Re-run online checks to confirm access." : "No pending invitation was found for this repository." });
      toast(accepted ? `Accepted the invitation to ${repo}` : `No pending invitation for ${repo}`, { tone: accepted ? "success" : "neutral" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      patch(key, {});
    }
  };

  const sections = createMemo(() => {
    const checks = data()?.checks ?? [];
    return SECTIONS.map((section) => ({ ...section, checks: checks.filter((check) => sectionOf(check) === section.id) }));
  });

  const renderAction = (repo: string | null, check: Check): JSX.Element => {
    if (!check.action) return null;
    if (check.action === "sweep_backlog" && repo) {
      return (
        <Button size="sm" href={`${repoPath(repo)}?tab=backlog`} icon={<Icon name="inbox" size={14} />}>
          Sweep backlog
        </Button>
      );
    }
    if (!app.canMutate()) return null;
    const state = () => actions()[`${repo}:${check.action}`] ?? {};
    switch (check.action) {
      case "run_online_checks":
        return (
          <Button size="sm" busy={checking()} onClick={() => void runOnline()}>
            Run online checks
          </Button>
        );
      case "sync_labels":
        return repo ? (
          <Button size="sm" icon={<Icon name="tag" size={14} />} onClick={() => setLabelsRepo(repo)}>
            Sync labels…
          </Button>
        ) : null;
      case "ensure_webhook":
        return repo ? (
          <Button size="sm" icon={<Icon name="zap" size={14} />} busy={state().busy} onClick={() => void ensureWebhook(repo)}>
            Ensure webhook
          </Button>
        ) : null;
      case "accept_invitation":
        return repo ? (
          <Button size="sm" icon={<Icon name="check" size={14} />} busy={state().busy} onClick={() => void acceptInvitation(repo)}>
            Accept invitation
          </Button>
        ) : null;
      default:
        return null;
    }
  };

  return (
    <>
      <Hero>
        <div class="rb-page-hero">
          <PageHeader
            crumb="setup"
            title="Setup"
            actions={
              <Show
                when={app.canMutate()}
                fallback={
                  <span class="su-readonly rb-muted">
                    <Icon name="shield" size={14} />
                    Read-only: set ROBOMP_REPLAY_TOKEN to run online checks and fixes
                  </span>
                }
              >
                <Show when={online()}>
                  <Button variant="ghost" icon={<Icon name="history" size={14} />} onClick={() => { setOnline(null); setOnlineError(null); setSearch({ online: undefined }, { replace: true }); }}>
                    Back to offline
                  </Button>
                </Show>
                <Button variant="accent" busy={checking()} icon={<Icon name="globe" size={14} />} onClick={() => void runOnline()}>
                  {online() ? "Re-run online checks" : "Run online checks"}
                </Button>
              </Show>
            }
          >
            Work through it top to bottom, like an install guide. Every failing check names a concrete fix; configuration stays in your manifests.
          </PageHeader>
          <div class="su-mode rb-rise rb-stagger-2">
            <Show
              when={online()}
              fallback={
                <>
                  <Badge>Offline checks</Badge>
                  <span class="rb-muted">{checking() ? "Running online checks against the forge…" : "Local checks only. Forge access, webhooks and labels need the online checks."}</span>
                </>
              }
            >
              {(o) => (
                <>
                  <Badge tone="success" dot>
                    Online checks
                  </Badge>
                  <span class="rb-muted">
                    Checked <span class="rb-mono">{fmtRelative(new Date(o().at).toISOString(), now())}</span>
                    {checking() ? " · re-running…" : ""}
                  </span>
                </>
              )}
            </Show>
          </div>
        </div>
      </Hero>

      <div class="rb-page">
        <Show when={onlineError()}>
          <Callout tone="danger" lead="Online checks failed.">
            {onlineError()} <span class="rb-muted">The offline results below are still current.</span>
          </Callout>
        </Show>

        <Show
          when={data()}
          fallback={
            <Card>
              <Show when={offline.error()} fallback={<EmptyState compact title="Loading…" />}>
                <EmptyState
                  icon="alert"
                  title="The roboomp server is unreachable"
                  action={
                    <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => void offline.refresh()}>
                      Retry now
                    </Button>
                  }
                >
                  The checklist loads as soon as it answers.
                </EmptyState>
              </Show>
            </Card>
          }
        >
          {(setup) => (
            <div class="su-layout">
              <div class="su-main">
                <Show when={setup().config.problems.length}>
                  <ul class="su-problems rb-rise rb-stagger-1" aria-label="Configuration problems">
                    <For each={setup().config.problems}>
                      {(problem) => (
                        <li>
                          <Callout tone={problem.severity === "error" ? "danger" : "warning"} lead={problem.severity === "error" ? "Error:" : "Warning:"}>
                            <Show when={problem.repo}>
                              <a class="su-problem-repo rb-mono" href={repoPath(problem.repo!)}>
                                {problem.repo}
                              </a>{" "}
                            </Show>
                            {problem.message}
                          </Callout>
                        </li>
                      )}
                    </For>
                  </ul>
                </Show>

                <For each={sections()}>
                  {(section, i) => (
                    <Section
                      number={i() + 1}
                      title={section.title}
                      sub={section.sub}
                      summary={section.id === "forge" && !section.checks.length ? { ...summarize([]), text: "not checked yet" } : summarize(section.checks)}
                      stagger={i() + 2}
                    >
                      <Show when={section.id === "config"}>
                        <dl class="su-facts">
                          <div class="su-fact--wide">
                            <dt>Manifests</dt>
                            <dd>
                              <Show when={setup().config.files.length} fallback={<span class="rb-muted">none (environment only)</span>}>
                                <For each={setup().config.files}>{(file) => <span class="rb-mono su-file">{file}</span>}</For>
                              </Show>
                            </dd>
                          </div>
                          <div>
                            <dt>GitHub mode</dt>
                            <dd class="rb-mono">{setup().config.github_mode === "proxy" ? "proxy (gh-proxy holds the token)" : "pat (direct token)"}</dd>
                          </div>
                          <div>
                            <dt>Forge</dt>
                            <dd class="rb-mono">{setup().config.forge_web_url}</dd>
                          </div>
                          <div class="su-fact--wide">
                            <dt>Lanes</dt>
                            <dd class="su-lanes">
                              <For each={setup().config.lanes} fallback={<span class="rb-muted">none</span>}>
                                {(lane) => (
                                  <Chip title={lane.repos.join(", ")}>
                                    {lane.name} · {lane.capacity} slot{lane.capacity === 1 ? "" : "s"} · {lane.repos.length} repo{lane.repos.length === 1 ? "" : "s"}
                                  </Chip>
                                )}
                              </For>
                            </dd>
                          </div>
                        </dl>
                      </Show>
                      <Show
                        when={section.checks.length}
                        fallback={
                          <Show when={section.id === "forge"} fallback={<p class="su-none rb-muted">No checks reported.</p>}>
                            <ul class="su-checks">
                            <CheckRow
                              check={{ id: "forge", title: "Forge auth and bot login", status: "skip", detail: "Verified by the online checks, which call the forge with roboomp's credentials." }}
                              action={
                                app.canMutate() ? (
                                  <Button size="sm" busy={checking()} onClick={() => void runOnline()}>
                                    Run online checks
                                  </Button>
                                ) : undefined
                              }
                            />
                            </ul>
                          </Show>
                        }
                      >
                        <ul class="su-checks">
                          <For each={section.checks}>{(check) => <CheckRow check={check} action={renderAction(null, check)} />}</For>
                        </ul>
                      </Show>
                    </Section>
                  )}
                </For>

                <Section
                  number={4}
                  title="Repositories"
                  sub={online() ? "Profile, access, webhook, labels, invitation and backlog for each repository" : "Profile and commands per repository; run the online checks for access, webhook, labels and backlog"}
                  summary={summarize(setup().repos.flatMap((r) => r.checks))}
                  stagger={5}
                >
                  <Show when={setup().repos.length} fallback={<p class="su-none rb-muted">No repositories are served yet. See “Add a repository”.</p>}>
                    <For each={setup().repos}>
                      {(repo) => {
                        const summary = () => summarize(repo.checks);
                        return (
                          <section class="su-repo" aria-label={repo.repo}>
                            <header class="su-repo-head">
                              <a class="su-repo-name rb-mono" href={repoPath(repo.repo)}>
                                {repo.repo}
                              </a>
                              <StatusLine tone={summary().tone}>{summary().text}</StatusLine>
                            </header>
                            <ul class="su-checks">
                              <For each={repo.checks}>
                                {(check) => {
                                  const state = () => actions()[`${repo.repo}:${check.action}`] ?? {};
                                  return (
                                    <CheckRow check={check} action={renderAction(repo.repo, check)} note={state().note}>
                                      <Show when={state().unsupported}>
                                        <WebhookInstruction detail={state().unsupported!} repo={repo.repo} />
                                      </Show>
                                    </CheckRow>
                                  );
                                }}
                              </For>
                            </ul>
                          </section>
                        );
                      }}
                    </For>
                  </Show>
                </Section>
              </div>

              <aside class="su-side">
                <AddRepoCard />
              </aside>
            </div>
          )}
        </Show>
      </div>

      <LabelSyncModal repo={labelsRepo()} onClose={() => setLabelsRepo(null)} />
    </>
  );
}

function Section(props: { number: number; title: string; sub: string; summary: CheckSummary; stagger: number; children: JSX.Element }) {
  return (
    <Card flush class="su-section rb-rise" style={{ "--i": props.stagger }}>
      <CardHeader
        title={
          <span class="su-section-title">
            <span class="su-step" aria-hidden="true">
              {props.number}
            </span>
            <span>
              <span class="rb-sr-only">Step {props.number}: </span>
              {props.title}
            </span>
          </span>
        }
        sub={props.sub}
        actions={<StatusLine tone={props.summary.tone}>{props.summary.text}</StatusLine>}
      />
      <div class="su-section-body">{props.children}</div>
    </Card>
  );
}

function CheckRow(props: { check: Check; action?: JSX.Element; note?: string; children?: JSX.Element }) {
  return (
    <li class="su-check" data-status={props.check.status}>
      <StatusLine tone={statusTone(props.check.status)} class="su-check-status">
        {props.check.status}
      </StatusLine>
      <div class="su-check-main">
        <div class="su-check-title">{props.check.title}</div>
        <div class="su-check-detail rb-muted">{props.check.detail}</div>
        <Show when={props.check.fix && props.check.status !== "ok"}>
          <Fix fix={props.check.fix!} />
        </Show>
        <Show when={props.note}>
          <div class="su-check-note">
            <Icon name="check" size={12} />
            {props.note}
          </div>
        </Show>
        {props.children}
      </div>
      <Show when={props.action}>
        <div class="su-check-action">{props.action}</div>
      </Show>
    </li>
  );
}

function Fix(props: { fix: string }) {
  return (
    <div class="su-fix">
      <Icon name="wrench" size={12} />
      <span class="su-fix-text">
        <For each={fixParts(props.fix)}>{(part) => (part.code ? <code class="su-code">{part.text}</code> : <span>{part.text}</span>)}</For>
      </span>
      <CopyButton text={fixCopyText(props.fix)} label="Copy fix" />
    </div>
  );
}

function WebhookInstruction(props: { detail: string; repo: string }) {
  return (
    <Callout tone="info" lead="This server cannot manage webhooks." class="su-instruction">
      <span class="rb-muted">{props.detail}.</span> Set the public URL on roboomp (and on gh-proxy in proxy mode), restart, then ensure the webhook again — or let
      the setup wizard create it:
      <CodeBlock copy class="su-instruction-code">
        {`# .env\nROBOMP_PUBLIC_URL=https://<public host>\n\n# or create the hook interactively\nrobomp setup`}
      </CodeBlock>
      <span class="rb-muted">The webhook for {props.repo} must deliver JSON to</span> <span class="rb-mono">&lt;public URL&gt;/webhook/github</span>{" "}
      <span class="rb-muted">with the shared GITHUB_WEBHOOK_SECRET.</span>
    </Callout>
  );
}

function AddRepoCard() {
  return (
    <Card flush class="su-add rb-rise rb-stagger-3">
      <CardHeader title="Add a repository" sub="Configuration is operator-owned: roboomp reads it, the console never writes it." />
      <div class="su-add-body">
      <p class="su-add-p">
        Add a table for the repository to the manifest that should serve it. <span class="rb-mono">profile</span> picks a stack preset (
        <span class="rb-mono">builtin:node-bun</span>, <span class="rb-mono">python-uv</span>, <span class="rb-mono">rust-cargo</span>,{" "}
        <span class="rb-mono">go</span>) or one of your own <span class="rb-mono">[profiles.*]</span>.
      </p>
      <CodeBlock filename="robomp.toml" copy>
        {`[repos."owner/name"]\nprofile = "builtin:node-bun"`}
      </CodeBlock>
      <p class="su-add-p">Validate the manifests, then let the wizard grant access, add the webhook and sync labels:</p>
      <CodeBlock copy>{"robomp config check\nrobomp setup"}</CodeBlock>
      <p class="su-add-p rb-muted">Restart roboomp to pick up the change; the repository then appears in the sidebar and in section 4.</p>
      </div>
    </Card>
  );
}
