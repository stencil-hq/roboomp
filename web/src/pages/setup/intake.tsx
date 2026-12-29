// Section 05 of Setup: live configuration for pull-based crash & performance
// intake (RFC 001). Overrides persist in the orchestrator's private
// SQLite store and wake the poller immediately without restarting the container;
// bearer tokens are write-only and never echoed back to the browser.

import { Badge, Button, Callout, CodeBlock, Field, Input, LinkButton, Pane, PasswordInput, StatusDot, Switch, toast } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtRelative } from "../../api/format";
import { createPoll } from "../../api/poll";
import type { IntakeKind, IntakeProbeResponse, IntakeRepoConfig } from "../../api/types";
import { useApp } from "../../app/state";

interface Draft {
  enabled: boolean;
  baseUrl: string;
  clearUrl: boolean;
  token: string;
  clearToken: boolean;
  crash: boolean;
  performance: boolean;
  pollInterval: string;
  heartbeatInterval: string;
  leaseSeconds: string;
  maxInflight: string;
  draftPr: boolean;
  dirty: boolean;
}

function draftFromConfig(cfg: IntakeRepoConfig): Draft {
  return {
    enabled: cfg.enabled,
    baseUrl: cfg.base_url ?? "",
    clearUrl: false,
    token: "",
    clearToken: false,
    crash: cfg.kinds.includes("crash"),
    performance: cfg.kinds.includes("performance"),
    pollInterval: String(Math.round(cfg.poll_interval_seconds)),
    heartbeatInterval: String(Math.round(cfg.heartbeat_interval_seconds)),
    leaseSeconds: String(cfg.lease_seconds),
    maxInflight: String(cfg.max_inflight),
    draftPr: cfg.draft_pr,
    dirty: false,
  };
}

const INTAKE_SNIPPET = `# .env (orchestrator only; stripped after load)
ROBOMP_INTAKE_URL=https://intake.example.com/v1/my-app
ROBOMP_INTAKE_TOKEN=<scoped-bearer-token>

# robomp.toml
[repos."owner/name".intake]
enabled = true
kinds = ["crash", "performance"]
poll_interval_seconds = 300
max_inflight = 1`;

export function IntakeSetupSection(props: { number: number; cols: number; now: number }) {
  const app = useApp();
  const poll = createPoll((signal) => api.setupIntake({ signal, silent: true }), 60_000, { name: "Intake setup" });
  const repos = () => poll.data()?.repos ?? [];

  const [drafts, setDrafts] = createSignal<Record<string, Draft>>({});
  const [busy, setBusy] = createSignal<Record<string, "save" | "test" | "reset" | undefined>>({});
  const [probe, setProbe] = createSignal<Record<string, IntakeProbeResponse | undefined>>({});

  // Sync non-dirty drafts when server state arrives or refreshes.
  createEffect(() => {
    const list = repos();
    if (!list.length) return;
    setDrafts((prev) => {
      const next = { ...prev };
      for (const cfg of list) {
        if (!next[cfg.repo]?.dirty) next[cfg.repo] = draftFromConfig(cfg);
      }
      return next;
    });
  });

  const patchDraft = (repo: string, update: Partial<Draft>) => {
    setDrafts((prev) => {
      const cur = prev[repo];
      if (!cur) return prev;
      return { ...prev, [repo]: { ...cur, ...update, dirty: true } };
    });
  };

  const summary = createMemo(() => {
    const list = repos();
    const enabled = list.filter((r) => r.enabled);
    if (!list.length) return { tone: "neutral" as const, text: "no repositories" };
    if (!enabled.length) return { tone: "neutral" as const, text: "disabled" };
    const incomplete = enabled.filter((r) => !r.url_configured || !r.token_configured);
    if (incomplete.length) {
      return {
        tone: "purple" as const,
        text: `${enabled.length} enabled · ${incomplete.length} missing credentials`,
      };
    }
    return { tone: "blue" as const, text: `${enabled.length} of ${list.length} active` };
  });

  const validateNumber = (raw: string, min: number, max: number, label: string): number | null => {
    const n = Number(raw);
    if (!Number.isFinite(n) || n < min || n > max) {
      toast(`${label} must be between ${min} and ${max}`, { tone: "red" });
      return null;
    }
    return n;
  };

  const saveRepo = async (cfg: IntakeRepoConfig) => {
    const d = drafts()[cfg.repo];
    if (!d) return;
    const kinds: IntakeKind[] = [];
    if (d.crash) kinds.push("crash");
    if (d.performance) kinds.push("performance");
    if (d.enabled && !kinds.length) {
      toast("Select at least one intake kind (crashes or performance profiles)", { tone: "red" });
      return;
    }
    const pollInterval = validateNumber(d.pollInterval, 5, 86400, "Poll interval");
    const heartbeatInterval = validateNumber(d.heartbeatInterval, 10, 3600, "Heartbeat interval");
    const leaseSeconds = validateNumber(d.leaseSeconds, 60, 7200, "Lease TTL");
    const maxInflight = validateNumber(d.maxInflight, 1, 16, "Max in-flight");
    if (pollInterval == null || heartbeatInterval == null || leaseSeconds == null || maxInflight == null) return;

    setBusy((prev) => ({ ...prev, [cfg.repo]: "save" }));
    try {
      const trimmedUrl = d.baseUrl.trim();
      const res = await api.saveIntakeConfig(cfg.repo, {
        enabled: d.enabled,
        base_url: d.clearUrl ? null : trimmedUrl ? trimmedUrl : cfg.url_source === "ui" ? "" : undefined,
        clear_url: d.clearUrl,
        token: d.token.trim() || undefined,
        clear_token: d.clearToken,
        kinds: kinds.length ? kinds : ["crash", "performance"],
        poll_interval_seconds: pollInterval,
        heartbeat_interval_seconds: heartbeatInterval,
        lease_seconds: Math.round(leaseSeconds),
        max_inflight: Math.round(maxInflight),
        draft_pr: d.draftPr,
      });
      setDrafts((prev) => ({ ...prev, [cfg.repo]: draftFromConfig(res.repo) }));
      poll.refresh();
      toast(`Saved intake configuration for ${cfg.repo}`, { tone: "blue" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    } finally {
      setBusy((prev) => ({ ...prev, [cfg.repo]: undefined }));
    }
  };

  const resetRepo = async (cfg: IntakeRepoConfig) => {
    setBusy((prev) => ({ ...prev, [cfg.repo]: "reset" }));
    try {
      const res = await api.resetIntakeConfig(cfg.repo);
      setDrafts((prev) => ({ ...prev, [cfg.repo]: draftFromConfig(res.repo) }));
      setProbe((prev) => ({ ...prev, [cfg.repo]: undefined }));
      poll.refresh();
      toast(`Reset ${cfg.repo} intake to manifest/env defaults`, { tone: "blue" });
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    } finally {
      setBusy((prev) => ({ ...prev, [cfg.repo]: undefined }));
    }
  };

  const testRepo = async (cfg: IntakeRepoConfig) => {
    const d = drafts()[cfg.repo];
    setBusy((prev) => ({ ...prev, [cfg.repo]: "test" }));
    try {
      const res = await api.testIntakeConfig(
        cfg.repo,
        {
          base_url: d?.baseUrl.trim() || undefined,
          token: d?.token.trim() || undefined,
        },
        { silent: true },
      );
      setProbe((prev) => ({ ...prev, [cfg.repo]: res }));
    } catch (error) {
      const detail = error instanceof ApiError ? error.detail : String(error);
      setProbe((prev) => ({ ...prev, [cfg.repo]: { ok: false, status: error instanceof ApiError ? error.status : null, detail } }));
    } finally {
      setBusy((prev) => ({ ...prev, [cfg.repo]: undefined }));
    }
  };

  return (
    <Pane
      id="intake"
      class="su-in-anchor"
      code={String(props.number).padStart(2, "0")}
      title="Intake"
      cols={props.cols}
      col={1}
      bleed
        tools={
          <div class="su-in-tools">
            <StatusDot tone={summary().tone} label={summary().text} />
            <LinkButton href="/intake" size="sm" variant="ghost" icon="radio">
              Observe
            </LinkButton>
          </div>
        }
        foot="Pull crash diagnostics and Chrome performance profiles from an RFC 001 intake endpoint. Changes take effect live."
      >
        <Show
          when={repos().length}
          fallback={<p class="su-none">No repositories are served yet. Add a repository first to configure intake.</p>}
        >
          <For each={repos()}>
            {(cfg) => {
              const d = () => drafts()[cfg.repo] ?? draftFromConfig(cfg);
              const repoBusy = () => busy()[cfg.repo];
              const result = () => probe()[cfg.repo];
              const urlBadge = () => {
                if (cfg.url_source === "ui") return { tone: "blue" as const, label: "URL · console" };
                if (cfg.url_source === "env") return { tone: "blue" as const, label: `URL · ${cfg.url_env}` };
                return { tone: "neutral" as const, label: "URL · unset" };
              };
              const tokenBadge = () => {
                if (cfg.token_source === "ui") return { tone: "blue" as const, label: "Token · stored" };
                if (cfg.token_source === "env") return { tone: "blue" as const, label: `Token · ${cfg.token_env}` };
                return { tone: "neutral" as const, label: "Token · unset" };
              };
              return (
                <section class="su-in-repo" aria-label={`Intake for ${cfg.repo}`}>
                  <header class="su-repo-head">
                    <div class="su-in-head-left">
                      <span class="mono">{cfg.repo}</span>
                      <Badge tone={cfg.config_source === "ui" ? "purple" : "neutral"} mono>
                        {cfg.config_source === "ui" ? "console override" : "manifest / env"}
                      </Badge>
                    </div>
                    <div class="su-in-badges">
                      <Badge tone={urlBadge().tone} dot mono>
                        {urlBadge().label}
                      </Badge>
                      <Badge tone={tokenBadge().tone} dot mono>
                        {tokenBadge().label}
                      </Badge>
                      <Badge tone={cfg.push_enabled ? "blue" : "neutral"} dot mono>
                        {cfg.push_enabled ? `Push · /intake/${cfg.repo}` : `Push · ${cfg.push_token_env} unset`}
                      </Badge>
                    </div>
                  </header>

                  <div class="su-in-body">
                    <div class="su-in-switches">
                      <Switch
                        checked={d().enabled}
                        onChange={(checked) => patchDraft(cfg.repo, { enabled: checked })}
                        label="Enable pull intake"
                        disabled={!app.canMutate()}
                      />
                      <Switch
                        checked={d().crash}
                        onChange={(checked) => patchDraft(cfg.repo, { crash: checked })}
                        label="Crashes"
                        disabled={!app.canMutate()}
                      />
                      <Switch
                        checked={d().performance}
                        onChange={(checked) => patchDraft(cfg.repo, { performance: checked })}
                        label="Performance profiles"
                        disabled={!app.canMutate()}
                      />
                      <Switch
                        checked={d().draftPr}
                        onChange={(checked) => patchDraft(cfg.repo, { draftPr: checked })}
                        label="Open draft PRs"
                        disabled={!app.canMutate()}
                      />
                    </div>

                    <div class="su-in-grid">
                      <Field
                        label="Intake base URL"
                        helper={
                          cfg.url_source === "env"
                            ? `Inherited from ${cfg.url_env} (leave blank to keep, or enter a URL to override).`
                            : "Opaque RFC 001 endpoint prefix; robomp appends /claim and /items/…."
                        }
                      >
                        <Input
                          type="url"
                          value={d().baseUrl}
                          placeholder={
                            cfg.url_source === "env"
                              ? `Configured via ${cfg.url_env}`
                              : "https://intake.example.com/v1/my-app"
                          }
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { baseUrl: e.currentTarget.value, clearUrl: false })}
                        />
                      </Field>

                      <Field
                        label="Bearer token"
                        helper={
                          cfg.token_configured
                            ? "Write-only (never displayed). Leave blank to keep the active token; a new URL needs its token again."
                            : `Scoped token for this endpoint (or inject via ${cfg.token_env}).`
                        }
                      >
                        <PasswordInput
                          value={d().token}
                          autocomplete="off"
                          placeholder={
                            cfg.token_source === "ui"
                              ? "Stored — leave blank to keep"
                              : cfg.token_source === "env"
                                ? `Inherited from ${cfg.token_env}`
                                : "Paste scoped bearer token"
                          }
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { token: e.currentTarget.value, clearToken: false })}
                        />
                      </Field>
                    </div>

                    <div class="su-in-tuning">
                      <Field label="Max in-flight" helper="1–16 items">
                        <Input
                          type="number"
                          min={1}
                          max={16}
                          value={d().maxInflight}
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { maxInflight: e.currentTarget.value })}
                        />
                      </Field>
                      <Field label="Poll interval" helper="seconds">
                        <Input
                          type="number"
                          min={5}
                          max={86400}
                          value={d().pollInterval}
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { pollInterval: e.currentTarget.value })}
                        />
                      </Field>
                      <Field label="Heartbeat" helper="seconds">
                        <Input
                          type="number"
                          min={10}
                          max={3600}
                          value={d().heartbeatInterval}
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { heartbeatInterval: e.currentTarget.value })}
                        />
                      </Field>
                      <Field label="Lease TTL" helper="seconds">
                        <Input
                          type="number"
                          min={60}
                          max={7200}
                          value={d().leaseSeconds}
                          disabled={!app.canMutate()}
                          onInput={(e) => patchDraft(cfg.repo, { leaseSeconds: e.currentTarget.value })}
                        />
                      </Field>
                    </div>

                    <Show when={result()}>
                      {(probeRes) => (
                        <Callout
                          tone={probeRes().ok ? "blue" : "red"}
                          lead={probeRes().ok ? "Intake endpoint reachable." : "Connection test failed."}
                        >
                          {probeRes().detail}
                        </Callout>
                      )}
                    </Show>

                    <div class="su-in-actions">
                      <Button
                        variant="primary"
                        size="sm"
                        icon="check"
                        busy={repoBusy() === "save"}
                        disabled={!app.canMutate() || Boolean(repoBusy())}
                        onClick={() => void saveRepo(cfg)}
                      >
                        Save
                      </Button>
                      <Button
                        variant="secondary"
                        size="sm"
                        icon="zap"
                        busy={repoBusy() === "test"}
                        disabled={!app.canMutate() || Boolean(repoBusy())}
                        onClick={() => void testRepo(cfg)}
                      >
                        Test connection
                      </Button>
                      <Show when={cfg.config_source === "ui"}>
                        <Button
                          variant="ghost"
                          size="sm"
                          icon="refresh"
                          busy={repoBusy() === "reset"}
                          disabled={!app.canMutate() || Boolean(repoBusy())}
                          onClick={() => void resetRepo(cfg)}
                        >
                          Reset to config/env
                        </Button>
                      </Show>
                      <Show when={cfg.updated_at}>
                        {(at) => <span class="su-in-saved console-quiet">Saved {fmtRelative(at(), props.now)}</span>}
                      </Show>
                    </div>
                  </div>
                </section>
              );
            }}
          </For>
        </Show>

      <details class="su-in-ref">
        <summary>Prefer declarative config (`robomp.toml` + `.env`)?</summary>
        <div class="su-in-ref-body">
          <CodeBlock filename="robomp.toml + .env" copy={INTAKE_SNIPPET}>
            {INTAKE_SNIPPET}
          </CodeBlock>
        </div>
      </details>
    </Pane>
  );
}
