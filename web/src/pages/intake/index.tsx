// Intake: live progress view for pulled crash diagnostics and performance
// profiles (RFC 001) and pushed profile digests (RFC 002). Shows per-repo poller status, active leases, linked
// agent runs, opened PRs, and dismissal reasons — without exposing PII or
// internal backend keys.

import {
  Badge,
  Button,
  Callout,
  Chip,
  EmptyState,
  LinkButton,
  Masthead,
  Pane,
  SegmentedControl,
  Select,
  Stat,
  StatGroup,
  StatusDot,
  Table,
  Td,
  Th,
  type Tone,
  Wall,
  toast,
} from "@stencil-hq/ui";
import { createMemo, createSignal, For, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtCount, fmtDuration, fmtRelative, repoPath, runPath } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { IntakeItem, IntakeItemKind, IntakeState } from "../../api/types";
import { Loading, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import "./intake.css";

type StateFilter = "all" | "active" | "done" | "dismissed" | "pending_ack" | "released";
type KindFilter = "all" | IntakeItemKind;

const STATE_TONE: Record<IntakeState, Tone> = {
  queued: "neutral",
  running: "purple",
  pending_ack: "purple",
  done: "blue",
  dismissed: "neutral",
  released: "red",
};

const STATE_LABEL: Record<IntakeState, string> = {
  queued: "Queued",
  running: "Running",
  pending_ack: "Pending ack",
  done: "Done",
  dismissed: "Dismissed",
  released: "Released",
};

const RESOLUTION_LABEL: Record<string, string> = {
  pr_opened: "PR opened",
  already_fixed: "Already fixed",
  duplicate: "Duplicate",
  unreproducible: "Unreproducible",
  not_actionable: "Not actionable",
  failed: "Failed",
};

function fmtLease(leaseUntil: number, nowMs: number): string {
  const remaining = Math.round(leaseUntil - nowMs / 1000);
  if (remaining <= 0) return "lease expired";
  return `${fmtDuration(remaining)} lease left`;
}

export default function IntakePage() {
  const app = useApp();
  const now = createNow(5_000);
  useTitle(() => "Intake");

  const [repoFilter, setRepoFilter] = createSignal("");
  const [kindFilter, setKindFilter] = createSignal<KindFilter>("all");
  const [stateFilter, setStateFilter] = createSignal<StateFilter>("all");
  const [polling, setPolling] = createSignal<string | null>(null);

  const poll = createPoll(
    (signal) => {
      const kind = kindFilter();
      const state = stateFilter();
      return api.intake(
        {
          repo: repoFilter() || undefined,
          kind: kind === "all" ? undefined : kind,
          state: state === "all" ? undefined : state,
          limit: 200,
        },
        { signal, silent: true },
      );
    },
    10_000,
    { name: "Intake" },
  );

  const data = () => poll.data();
  const summary = () => data()?.summary;
  const repos = () => data()?.repos ?? [];
  const items = () => data()?.items ?? [];
  const anyEnabled = createMemo(() => repos().some((r) => r.enabled));

  const triggerPoll = async (repo?: string) => {
    const key = repo ?? "__all__";
    setPolling(key);
    try {
      const res = await api.intakePoll(repo);
      poll.refresh();
      toast(
        res.queued > 0
          ? `Claimed and queued ${res.queued} intake ${res.queued === 1 ? "item" : "items"}`
          : "Polled intake — no new ready items",
        { tone: "blue" },
      );
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    } finally {
      setPolling(null);
    }
  };

  return (
    <Wall>
      <Masthead
        cols={7}
        rows={3}
        eyebrow="Autonomous crash & profile fixes"
        title="Intake"
        actions={
          <>
            <Button
              variant="primary"
              size="sm"
              icon="refresh"
              busy={polling() === "__all__"}
              disabled={!app.canMutate() || !anyEnabled() || polling() !== null}
              onClick={() => void triggerPoll()}
            >
              Poll now
            </Button>
            <LinkButton href="/setup#intake" size="sm" variant="secondary" icon="settings">
              Configure
            </LinkButton>
          </>
        }
      />

      <Pane class="in-vitals" cols={9} col={8} rows={3} bleed>
        <StatGroup aria-label="Intake progress totals">
          <Stat
            label="Active"
            value={fmtCount(summary()?.active)}
            detail={summary() ? `${summary()!.running} running · ${summary()!.queued} queued` : "queued + running"}
          />
          <Stat label="PRs opened" value={fmtCount(summary()?.prs_opened)} detail="automated fixes & optimizations" />
          <Stat label="Dismissed" value={fmtCount(summary()?.dismissed)} detail="already fixed, dup, or non-actionable" />
          <Stat
            label="Pending ack"
            value={fmtCount(summary()?.pending_ack)}
            detail={summary()?.pending_ack ? "retrying backend completion" : "all synced with backend"}
          />
        </StatGroup>
      </Pane>

      <Show
        when={data()}
        fallback={
          <Pane cols={16}>
            <Show when={poll.error()} fallback={<Loading label="Loading intake progress…" />}>
              {(err) => <Unreachable what="Intake" detail={err().detail} onRetry={() => void poll.refresh()} />}
            </Show>
          </Pane>
        }
      >
        <Pane
          code="POL"
          title="Sources"
          cols={16}
          bleed
          tools={
            <LinkButton href="/setup#intake" size="sm" variant="ghost" icon="settings">
              Edit in Setup
            </LinkButton>
          }
        >
          <Show
            when={repos().length}
            fallback={
              <div class="in-empty-pad">
                <EmptyState icon="radio" title="No repositories served">
                  Add a repository to this instance before configuring intake.
                </EmptyState>
              </div>
            }
          >
            <Show when={!anyEnabled()}>
              <div class="in-callout-pad">
                <Callout
                  tone="neutral"
                  lead="Intake is not enabled for any repository yet."
                  actions={
                    <LinkButton href="/setup#intake" size="sm" variant="primary" icon="settings">
                      Configure in Setup
                    </LinkButton>
                  }
                >
                  Point a repository at your RFC 001 intake base URL and scoped bearer token in Setup to start pulling crash
                  diagnostics and performance profiles.
                </Callout>
              </div>
            </Show>

            <ul class="in-sources">
              <For each={repos()}>
                {(repo) => {
                  const ready = () => repo.enabled && repo.url_configured && repo.token_configured;
                  const tone = (): Tone => {
                    if (!repo.enabled) return "neutral";
                    if (!repo.url_configured || !repo.token_configured || repo.last_error) return "red";
                    return repo.active > 0 ? "purple" : "blue";
                  };
                  const statusLabel = () => {
                    if (!repo.enabled) return "disabled";
                    if (!repo.url_configured || !repo.token_configured) return "missing credentials";
                    if (repo.last_error) return "poll error";
                    return repo.active > 0 ? `${repo.active}/${repo.max_inflight} active` : `idle · cap ${repo.max_inflight}`;
                  };
                  return (
                    <li class="in-source">
                      <div class="in-source-main">
                        <a class="console-ref mono" href={repoPath(repo.repo)}>
                          {repo.repo}
                        </a>
                        <StatusDot tone={tone()} ping={ready() && repo.active > 0} label={statusLabel()} />
                        <Show when={repo.enabled}>
                          <div class="in-source-chips">
                            <For each={repo.kinds}>
                              {(kind) => (
                                <Badge tone={kind === "crash" ? "purple" : "blue"} mono>
                                  {kind}
                                </Badge>
                              )}
                            </For>
                            <Badge tone="neutral" mono>
                              every {fmtDuration(repo.poll_interval_seconds)}
                            </Badge>
                          </div>
                        </Show>
                        <Show when={repo.last_error}>
                          {(err) => <span class="in-source-err">{err()}</span>}
                        </Show>
                      </div>
                      <div class="in-source-end">
                        <Show when={repo.last_poll_at}>
                          {(at) => <span class="console-quiet">Polled {fmtRelative(at(), now())}</span>}
                        </Show>
                        <Show when={ready()}>
                          <Button
                            size="sm"
                            variant="ghost"
                            icon="refresh"
                            busy={polling() === repo.repo}
                            disabled={!app.canMutate() || polling() !== null}
                            onClick={() => void triggerPoll(repo.repo)}
                          >
                            Poll
                          </Button>
                        </Show>
                      </div>
                    </li>
                  );
                }}
              </For>
            </ul>
          </Show>
        </Pane>

        <Pane
          code="WRK"
          title="Intake progress"
          cols={16}
          bleed
          tools={
            <div class="in-filters">
              <Select
                aria-label="Filter by repository"
                value={repoFilter()}
                onChange={(e) => {
                  setRepoFilter(e.currentTarget.value);
                  poll.refresh();
                }}
              >
                <option value="">All repositories</option>
                <For each={repos()}>{(r) => <option value={r.repo}>{r.repo}</option>}</For>
              </Select>
              <SegmentedControl<KindFilter>
                size="sm"
                aria-label="Filter by diagnostic kind"
                value={kindFilter()}
                onChange={(v) => {
                  setKindFilter(v);
                  poll.refresh();
                }}
                items={[
                  { id: "all", label: "All" },
                  { id: "crash", label: "Crashes" },
                  { id: "performance", label: "Profiles" },
                  { id: "digest", label: "Digests" },
                ]}
              />
              <Select
                aria-label="Filter by state"
                value={stateFilter()}
                onChange={(e) => {
                  setStateFilter(e.currentTarget.value as StateFilter);
                  poll.refresh();
                }}
              >
                <option value="all">All states</option>
                <option value="active">Active (queued / running)</option>
                <option value="done">Done</option>
                <option value="dismissed">Dismissed</option>
                <option value="pending_ack">Pending ack</option>
                <option value="released">Released</option>
              </Select>
            </div>
          }
          foot="Click any run to watch the live agent trace, tool calls, and test verification."
        >
          <Show
            when={items().length}
            fallback={
              <div class="in-empty-pad">
                <EmptyState icon="radio" title="No intake work recorded yet">
                  {anyEnabled()
                    ? "Claimed crash diagnostics and performance profiles will appear here as soon as the poller receives ready items."
                    : "Enable intake in Setup to start pulling crashes and performance profiles."}
                </EmptyState>
              </div>
            }
          >
            <Table dense>
              <thead>
                <tr>
                  <Th>Kind</Th>
                  <Th>Repository</Th>
                  <Th>Diagnostic</Th>
                  <Th>State</Th>
                  <Th>Outcome</Th>
                  <Th>Run</Th>
                  <Th num>Updated</Th>
                </tr>
              </thead>
              <tbody>
                <For each={items()}>
                  {(item) => <IntakeRow item={item} now={now()} />}
                </For>
              </tbody>
            </Table>
          </Show>
        </Pane>
      </Show>
    </Wall>
  );
}

function IntakeRow(props: { item: IntakeItem; now: number }) {
  const item = () => props.item;
  const active = () => item().state === "queued" || item().state === "running";
  const meta = () => {
    const version = item().version;
    return [item().target, version ? `v${version.replace(/^v/i, "")}` : null].filter(Boolean).join(" · ");
  };

  return (
    <tr>
      <Td>
        <Badge tone={item().kind === "crash" ? "purple" : "blue"} mono>
          {item().kind === "performance" ? "profile" : item().kind}
        </Badge>
      </Td>
      <Td mono>
        <a class="console-ref" href={repoPath(item().repo)}>
          {item().repo}
        </a>
      </Td>
      <Td wrap primary>
        <div class="in-diag-cell">
          <span class="in-diag-summary">{item().summary ?? (item().kind === "crash" ? "Crash diagnostic" : "Performance profile")}</span>
          <Show when={meta()}>
            <span class="in-diag-meta mono">{meta()}</span>
          </Show>
        </div>
      </Td>
      <Td>
        <div class="in-state-cell">
          <StatusDot
            tone={STATE_TONE[item().state]}
            ping={item().state === "running"}
            label={STATE_LABEL[item().state]}
          />
          <Show when={active() && item().lease_until > 0}>
            <span class="in-lease mono">{fmtLease(item().lease_until, props.now)}</span>
          </Show>
        </div>
      </Td>
      <Td wrap>
        <Show
          when={item().pr_url}
          fallback={
            <Show
              when={item().ack_resolution}
              fallback={
                <Show when={item().last_error} fallback={<span class="console-quiet">—</span>}>
                  {(err) => <span class="in-err">{err()}</span>}
                </Show>
              }
            >
              {(res) => (
                <div class="in-outcome">
                  <Chip>{RESOLUTION_LABEL[res()] ?? res()}</Chip>
                  <Show when={item().ack_note}>
                    {(note) => <span class="in-note">{note()}</span>}
                  </Show>
                </div>
              )}
            </Show>
          }
        >
          {(url) => (
            <a class="console-ref mono" href={url()} target="_blank" rel="noopener noreferrer">
              PR #{item().pr_number ?? "open"} ↗
            </a>
          )}
        </Show>
      </Td>
      <Td mono>
        <a class="console-ref" href={runPath(item().delivery_id)}>
          View trace
        </a>
      </Td>
      <Td mono num>
        {fmtRelative(item().updated_at, props.now)}
      </Td>
    </tr>
  );
}
