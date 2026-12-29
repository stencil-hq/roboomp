// Setup: an install-guide checklist. Offline checks (GET /api/setup) load on
// arrival; "Run online checks" (POST /api/setup/check) replaces them with the
// forge-backed result. Per-repo fixes run inline. Config itself is
// operator-owned, so the page shows snippets and commands, never edits files.
// Deep link: /setup?online=1 runs the online checks on arrival.

import { useSearchParams } from "@solidjs/router";
import { Button, Callout, Chip, CodeBlock, CopyButton, Facts, Icon, LinkButton, Masthead, Pane, Stat, StatGroup, StatusDot, toast, Wall } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, type JSX, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtCount, fmtRelative, repoPath } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { Check, SetupResponse } from "../../api/types";
import { Loading, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import { LabelSyncModal } from "./labels";
import { type CheckSummary, fixCopyText, fixParts, type SectionId, sectionOf, statusTone, summarize } from "./model";
import { IntakeSetupSection } from "./intake";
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

/** Columns of the checklist and of the guide beside it. */
const MAIN = 11;
const SIDE = 5;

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
  const backToOffline = () => {
    setOnline(null);
    setOnlineError(null);
    setSearch({ online: undefined }, { replace: true });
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
      toast(`Webhook ensured on ${repo}`, { tone: "blue" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (error.status === 501) return patch(key, { unsupported: error.detail });
      patch(key, {});
      toast("Could not ensure the webhook", { tone: "red", description: `${error.status ? `${error.status} · ` : ""}${error.detail}` });
    }
  };

  const acceptInvitation = async (repo: string) => {
    const key = `${repo}:accept_invitation`;
    patch(key, { busy: true });
    try {
      const { accepted } = await api.acceptInvitation(repo);
      patch(key, { note: accepted ? "Invitation accepted. Re-run online checks to confirm access." : "No pending invitation was found for this repository." });
      toast(accepted ? `Accepted the invitation to ${repo}` : `No pending invitation for ${repo}`, { tone: accepted ? "blue" : "neutral" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      patch(key, {});
    }
  };

  const sections = createMemo(() => {
    const checks = data()?.checks ?? [];
    return SECTIONS.map((section) => ({ ...section, checks: checks.filter((check) => sectionOf(check) === section.id) }));
  });
  const overall = createMemo(() => summarize([...(data()?.checks ?? []), ...(data()?.repos ?? []).flatMap((repo) => repo.checks)]));

  const renderAction = (repo: string | null, check: Check): JSX.Element => {
    if (!check.action) return null;
    if (check.action === "sweep_backlog" && repo) {
      return (
        <LinkButton size="sm" href={`${repoPath(repo)}?tab=backlog`} icon="layers">
          Sweep backlog
        </LinkButton>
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
          <Button size="sm" icon="tag" onClick={() => setLabelsRepo(repo)}>
            Sync labels…
          </Button>
        ) : null;
      case "ensure_webhook":
        return repo ? (
          <Button size="sm" icon="zap" busy={state().busy} onClick={() => void ensureWebhook(repo)}>
            Ensure webhook
          </Button>
        ) : null;
      case "accept_invitation":
        return repo ? (
          <Button size="sm" icon="check" busy={state().busy} onClick={() => void acceptInvitation(repo)}>
            Accept invitation
          </Button>
        ) : null;
      default:
        return null;
    }
  };

  return (
    <Wall>
      <Masthead
        cols={7}
        rows={4}
        eyebrow="Install checklist"
        title="Setup"
        lede="Work through it top to bottom. Every failing check names a concrete fix; configuration stays in your manifests."
        actions={
          <Show when={app.canMutate()}>
            <Button variant="primary" busy={checking()} icon="globe" onClick={() => void runOnline()}>
              {online() ? "Re-run online checks" : "Run online checks"}
            </Button>
            <Show when={online()}>
              <Button variant="ghost" icon="history" onClick={backToOffline}>
                Back to offline
              </Button>
            </Show>
          </Show>
        }
      />
      <Pane class="su-vitals" cols={9} rows={4} bleed>
        <StatGroup aria-label="Checks">
          <Stat
            label="Checks"
            value={
              <em class="console-stat-word" role="status">
                <StatusDot tone={online() ? "blue" : "neutral"} ping={checking()} />
                {online() ? "Online" : "Offline"}
              </em>
            }
            detail={
              <Show when={online()} fallback={checking() ? "Calling the forge…" : "Local checks only; forge access, webhooks and labels need the online checks"}>
                {(o) => (
                  <>
                    Checked {fmtRelative(new Date(o().at).toISOString(), now())}
                    {checking() ? " · re-running…" : ""}
                  </>
                )}
              </Show>
            }
          />
          <Stat label="Passing" value={fmtCount(data() ? overall().ok : undefined)} detail={data() ? `${fmtCount(overall().skip)} skipped` : undefined} />
          <Stat label="Warnings" value={fmtCount(data() ? overall().warn : undefined)} delta={overall().warn ? "review" : undefined} tone="purple" />
          <Stat label="Failing" value={fmtCount(data() ? overall().fail : undefined)} delta={overall().fail ? "fix" : undefined} tone="red" />
        </StatGroup>
      </Pane>

      <Show when={onlineError()}>
        <Pane>
          <Callout tone="red" lead="Online checks failed.">
            {onlineError()} <span class="console-quiet">The offline results below are still current.</span>
          </Callout>
        </Pane>
      </Show>

      <Show
        when={data()}
        fallback={
          <Pane code="CHK" title="Checklist">
            <Show when={offline.error()} fallback={<Loading lines={8} />}>
              {(error) => <Unreachable what="the checklist" detail={error().detail} onRetry={() => void offline.refresh()} />}
            </Show>
          </Pane>
        }
      >
        {(setup) => (
          <>
            <Show when={setup().config.problems.length}>
              <Pane code="CFG" title="Configuration problems" cols={MAIN} col={1}>
                <ul class="su-problems">
                  <For each={setup().config.problems}>
                    {(problem) => (
                      <li>
                        <Callout tone={problem.severity === "error" ? "red" : "purple"} lead={problem.severity === "error" ? "Error:" : "Warning:"}>
                          <Show when={problem.repo}>
                            {(repo) => (
                              <>
                                <a class="link mono" href={repoPath(repo())}>
                                  {repo()}
                                </a>{" "}
                              </>
                            )}
                          </Show>
                          {problem.message}
                        </Callout>
                      </li>
                    )}
                  </For>
                </ul>
              </Pane>
            </Show>

            <For each={sections()}>
              {(section, i) => (
                <Section
                  number={i() + 1}
                  title={section.title}
                  sub={section.sub}
                  summary={section.id === "forge" && !section.checks.length ? { ...summarize([]), text: "not checked yet" } : summarize(section.checks)}
                >
                  <Show when={section.id === "config"}>
                    <div class="su-facts">
                      <Facts
                        items={[
                          {
                            label: "Manifests",
                            mono: true,
                            value: (
                              <Show when={setup().config.files.length} fallback={<span class="console-quiet">none (environment only)</span>}>
                                <For each={setup().config.files}>{(file) => <span class="su-file">{file}</span>}</For>
                              </Show>
                            ),
                          },
                          { label: "GitHub mode", mono: true, value: <>{setup().config.github_mode === "proxy" ? "proxy (gh-proxy holds the token)" : "pat (direct token)"}</> },
                          { label: "Forge", mono: true, value: <>{setup().config.forge_web_url}</> },
                          {
                            label: "Lanes",
                            value: (
                              <span class="su-lanes">
                                <For each={setup().config.lanes} fallback={<span class="console-quiet">none</span>}>
                                  {(lane) => (
                                    <Chip title={lane.repos.join(", ")}>
                                      {lane.name} · {lane.capacity} slot{lane.capacity === 1 ? "" : "s"} · {lane.repos.length} repo{lane.repos.length === 1 ? "" : "s"}
                                    </Chip>
                                  )}
                                </For>
                              </span>
                            ),
                          },
                        ]}
                      />
                    </div>
                  </Show>
                  <Show
                    when={section.checks.length}
                    fallback={
                      <Show when={section.id === "forge"} fallback={<p class="su-none">No checks reported.</p>}>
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
            >
              <Show when={setup().repos.length} fallback={<p class="su-none">No repositories are served yet. See “Add a repository”.</p>}>
                <For each={setup().repos}>
                  {(repo) => {
                    const summary = () => summarize(repo.checks);
                    return (
                      <section class="su-repo" aria-label={repo.repo}>
                        <header class="su-repo-head">
                          <a class="console-ref mono" href={repoPath(repo.repo)}>
                            {repo.repo}
                          </a>
                          <StatusDot tone={summary().tone} label={summary().text} />
                        </header>
                        <ul class="su-checks">
                          <For each={repo.checks}>
                            {(check) => {
                              const state = () => actions()[`${repo.repo}:${check.action}`] ?? {};
                              return (
                                <CheckRow check={check} action={renderAction(repo.repo, check)} note={state().note}>
                                  <Show when={state().unsupported}>{(detail) => <WebhookInstruction detail={detail()} repo={repo.repo} />}</Show>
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

            <IntakeSetupSection number={5} cols={MAIN} now={now()} />

            <AddRepoPane />
          </>
        )}
      </Show>

      <LabelSyncModal repo={labelsRepo()} onClose={() => setLabelsRepo(null)} />
    </Wall>
  );
}

function Section(props: { number: number; title: string; sub: string; summary: CheckSummary; children: JSX.Element }) {
  return (
    <Pane
      code={String(props.number).padStart(2, "0")}
      title={props.title}
      cols={MAIN}
      col={1}
      bleed
      tools={<StatusDot tone={props.summary.tone} label={props.summary.text} />}
      foot={props.sub}
    >
      {props.children}
    </Pane>
  );
}

function CheckRow(props: { check: Check; action?: JSX.Element; note?: string; children?: JSX.Element }) {
  return (
    <li class="su-check" data-status={props.check.status}>
      <span class="su-check-status">
        <StatusDot tone={statusTone(props.check.status)} label={props.check.status} />
      </span>
      <div class="su-check-main">
        <div class="su-check-title">{props.check.title}</div>
        <div class="su-check-detail">{props.check.detail}</div>
        <Show when={props.check.status !== "ok" && props.check.fix}>{(fix) => <Fix fix={fix()} />}</Show>
        <Show when={props.note}>
          <div class="su-check-note">
            <Icon name="check" size={12} aria-hidden="true" />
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
      <Icon name="wrench" size={12} aria-hidden="true" />
      <span class="su-fix-text">
        <For each={fixParts(props.fix)}>{(part) => (part.code ? <code class="console-code">{part.text}</code> : <span>{part.text}</span>)}</For>
      </span>
      <CopyButton text={fixCopyText(props.fix)} label="Copy fix" size="sm" />
    </div>
  );
}

const WEBHOOK_SNIPPET = "# .env\nROBOMP_PUBLIC_URL=https://<public host>\n\n# or create the hook interactively\nrobomp setup";

function WebhookInstruction(props: { detail: string; repo: string }) {
  return (
    <div class="su-instruction">
      <Callout lead="This server cannot manage webhooks.">
        <span class="console-quiet">{props.detail}.</span> Set the public URL on roboomp (and on gh-proxy in proxy mode), restart, then ensure the webhook again, or
        let the setup wizard create it. <span class="console-quiet">The webhook for {props.repo} must deliver JSON to</span>{" "}
        <span class="mono">&lt;public URL&gt;/webhook/github</span> <span class="console-quiet">with the shared GITHUB_WEBHOOK_SECRET.</span>
      </Callout>
      <CodeBlock filename=".env" copy={WEBHOOK_SNIPPET}>
        {WEBHOOK_SNIPPET}
      </CodeBlock>
    </div>
  );
}

const ADD_REPO_SNIPPET = `[repos."owner/name"]\nprofile = "builtin:node-bun"`;
const VALIDATE_SNIPPET = "robomp config check\nrobomp setup";

function AddRepoPane() {
  return (
    <Pane code="DOC" title="Add a repository" cols={SIDE} col={MAIN + 1} class="su-add" foot="The console never writes configuration">
      <p>
        Add a table for the repository to the manifest that should serve it. <span class="mono">profile</span> picks a stack preset (
        <span class="mono">builtin:node-bun</span>, <span class="mono">python-uv</span>, <span class="mono">rust-cargo</span>, <span class="mono">go</span>) or one of your
        own <span class="mono">[profiles.*]</span>.
      </p>
      <CodeBlock filename="robomp.toml" copy={ADD_REPO_SNIPPET}>
        {ADD_REPO_SNIPPET}
      </CodeBlock>
      <p>Validate the manifests, then let the wizard grant access, add the webhook and sync labels:</p>
      <CodeBlock filename="shell" copy={VALIDATE_SNIPPET}>
        {VALIDATE_SNIPPET}
      </CodeBlock>
      <p class="console-quiet">Restart roboomp to pick up the change; the repository then appears in the sidebar and in section 04.</p>
    </Pane>
  );
}
