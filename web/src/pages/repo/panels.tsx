// Repo detail tabs that are thin views over shared endpoints: Queue (this
// repo's slice of GET /api/queue) and Releases (the release sentinel's rows).

import { createMemo, createSignal, Index, type JSX, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import { elapsedSeconds, fmtDuration, fmtRelative, fmtTimestamp, shortId } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { ReleaseRow, RunSummary } from "../../api/types";
import { KindBadge, RunTarget } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Callout, Card, CardHeader, CodeBlock, EmptyState, Icon, StatusDot, Table, Td, Th, Tr } from "../../ui";

/** A tab's section heading (title + one-line explanation) above its content. */
export function Panel(props: { title: JSX.Element; sub?: JSX.Element; actions?: JSX.Element; children: JSX.Element }) {
  return (
    <section class="rd-panel rb-rise rb-stagger-1">
      <header class="rd-panel-head">
        <div>
          <h2 class="rd-panel-title">{props.title}</h2>
          <Show when={props.sub}>
            <p class="rd-panel-sub">{props.sub}</p>
          </Show>
        </div>
        <Show when={props.actions}>
          <div class="rb-row">{props.actions}</div>
        </Show>
      </header>
      {props.children}
    </section>
  );
}

/** Unreachable-backend body shared by every tab. */
export function Unreachable(props: { what: string; onRetry: () => void }) {
  return (
    <EmptyState
      compact
      icon="alert"
      title="The roboomp server is unreachable"
      action={
        <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => props.onRetry()}>
          Retry now
        </Button>
      }
    >
      {props.what} will load as soon as it answers; retrying automatically.
    </EmptyState>
  );
}

// ─── Queue ───

interface QueuedRow {
  run: RunSummary;
  /** 1-based claim position within the lane. */
  position: number;
}

export function QueueTab(props: { repo: string }) {
  const app = useApp();
  const now = createNow(1000);
  const queue = createPoll((signal) => api.queue({ signal, silent: true }), 3000, { name: "Queue" });
  const [busy, setBusy] = createSignal<string | null>(null);

  const slice = createMemo(() => {
    const lanes = queue.data()?.lanes.filter((l) => l.lane.repos.includes(props.repo) || l.running.some((r) => r.repo === props.repo) || l.queued.some((r) => r.repo === props.repo)) ?? [];
    const running = lanes.flatMap((l) => l.running.filter((r) => r.repo === props.repo));
    const queued: QueuedRow[] = lanes.flatMap((l) => l.queued.flatMap((run, i) => (run.repo === props.repo ? [{ run, position: i + 1 }] : [])));
    // /api/queue lists at most 200 queued runs per lane; LaneInfo.queued has the full count.
    const truncated = lanes.some((l) => l.lane.queued > l.queued.length);
    return { lanes, running, queued, truncated };
  });

  const act = async (run: RunSummary, action: "promote" | "cancel") => {
    setBusy(`${action}:${run.delivery_id}`);
    const target = run.issue_key ?? shortId(run.delivery_id);
    const result =
      action === "promote"
        ? await runAction(() => api.promote(run.delivery_id), `Moved ${target} to the front`)
        : await runAction(() => api.cancel(run.delivery_id), `Cancelled ${target}`);
    setBusy(null);
    if (result) void queue.refresh();
  };

  return (
    <Show when={queue.data()} fallback={<Card>{queue.error() ? <Unreachable what="The queue" onRetry={() => void queue.refresh()} /> : <EmptyState compact title="Loading…" />}</Card>}>
      <div class="rb-stack">
        <Card flush class="rb-rise rb-stagger-1">
          <CardHeader
            title={
              <>
                Running
                <Show when={slice().running.length}>
                  <Badge tone="live">{slice().running.length} live</Badge>
                </Show>
              </>
            }
            sub={slice().lanes.map((l) => `${l.lane.name}: ${l.lane.running}/${l.lane.capacity} slots busy`).join(" · ") || undefined}
            actions={
              <Button href="/queue" variant="ghost" size="sm">
                All lanes
              </Button>
            }
          />
          <Show when={slice().running.length} fallback={<EmptyState compact icon="cpu" title="Nothing running for this repository" />}>
            <Table dense>
              <thead>
                <tr>
                  <Th>Target</Th>
                  <Th>Kind</Th>
                  <Th>Model</Th>
                  <Th num>Elapsed</Th>
                  <Th>
                    <span class="rb-sr-only">Actions</span>
                  </Th>
                </tr>
              </thead>
              <tbody>
                <Index each={slice().running}>
                  {(run) => (
                    <Tr linked>
                      <Td class="rd-cell-target">
                        <span class="rb-row rd-nowrap">
                          <StatusDot tone="live" />
                          <RunTarget run={run()} />
                        </span>
                      </Td>
                      <Td>
                        <KindBadge kind={run().kind} />
                      </Td>
                      <Td mono class="rb-muted">
                        {run().model ?? "—"}
                      </Td>
                      <Td num>{fmtDuration(elapsedSeconds(run().started_at, now()) ?? run().duration_seconds)}</Td>
                      <Td class="rb-num">
                        <Show when={app.canMutate()}>
                          <Button size="sm" variant="ghost" busy={busy() === `cancel:${run().delivery_id}`} onClick={() => void act(run(), "cancel")}>
                            Cancel
                          </Button>
                        </Show>
                      </Td>
                    </Tr>
                  )}
                </Index>
              </tbody>
            </Table>
          </Show>
        </Card>

        <Card flush class="rb-rise rb-stagger-2">
          <CardHeader title="Queued" sub="Claim order within the lane; higher priority first, then oldest." />
          <Show when={slice().truncated}>
            <div class="rd-card-note">
              <Callout tone="info">The queue lists the first 200 queued runs per lane; this repository may have more further back.</Callout>
            </div>
          </Show>
          <Show when={slice().queued.length} fallback={<EmptyState compact icon="queue" title="Nothing queued for this repository" />}>
            <Table dense>
              <thead>
                <tr>
                  <Th num>#</Th>
                  <Th>Target</Th>
                  <Th>Kind</Th>
                  <Th num>Waiting</Th>
                  <Th>
                    <span class="rb-sr-only">Actions</span>
                  </Th>
                </tr>
              </thead>
              <tbody>
                <Index each={slice().queued}>
                  {(row) => (
                    <Tr linked>
                      <Td num class="rb-muted">
                        {row().position}
                      </Td>
                      <Td class="rd-cell-target">
                        <RunTarget run={row().run} />
                      </Td>
                      <Td>
                        <KindBadge kind={row().run.kind} />
                      </Td>
                      <Td num title={fmtTimestamp(row().run.received_at)}>
                        {fmtDuration(elapsedSeconds(row().run.received_at, now()))}
                      </Td>
                      <Td class="rb-num">
                        <Show when={app.canMutate()}>
                          <span class="rb-row rd-nowrap rd-actions">
                            <Show when={row().position > 1}>
                              <Button size="sm" variant="ghost" icon={<Icon name="arrow-up" size={14} />} busy={busy() === `promote:${row().run.delivery_id}`} onClick={() => void act(row().run, "promote")}>
                                Promote
                              </Button>
                            </Show>
                            <Button size="sm" variant="ghost" busy={busy() === `cancel:${row().run.delivery_id}`} onClick={() => void act(row().run, "cancel")}>
                              Cancel
                            </Button>
                          </span>
                        </Show>
                      </Td>
                    </Tr>
                  )}
                </Index>
              </tbody>
            </Table>
          </Show>
        </Card>
      </div>
    </Show>
  );
}

// ─── Releases ───

const RELEASE_TONE: Record<string, "accent" | "success" | "danger" | "neutral"> = {
  awaiting_ci: "accent",
  fixing: "accent",
  green: "success",
  failed: "danger",
  superseded: "neutral",
};

function releaseLabel(state: string): string {
  return state === "awaiting_ci" ? "Awaiting CI" : state[0].toUpperCase() + state.slice(1).replaceAll("_", " ");
}

export function ReleasesTab(props: { repo: string; enabled: boolean | undefined; manifest: string | null; now: number }) {
  return (
    <Show when={props.enabled !== undefined} fallback={<Card><EmptyState compact title="Loading…" /></Card>}>
      <Show when={props.enabled} fallback={<ReleasesDisabled repo={props.repo} manifest={props.manifest} />}>
        <ReleasesTable repo={props.repo} now={props.now} />
      </Show>
    </Show>
  );
}

function ReleasesDisabled(props: { repo: string; manifest: string | null }) {
  return (
    <Card class="rb-rise rb-stagger-1">
      <EmptyState icon="tag" title="The release sentinel is off for this repository">
        <p class="rd-empty-p">
          When enabled, roboomp watches CI on version-bump commits, fixes red runs and retags until the release is green. Turn it on in{" "}
          <span class="rb-mono">{props.manifest ?? "the repository's manifest"}</span> (or under <span class="rb-mono">[repos."{props.repo}".release]</span> for
          this repository only), run <span class="rb-mono">robomp config check</span>, then restart roboomp:
        </p>
        <CodeBlock copy class="rd-empty-code">
          {"[release]\nenabled = true"}
        </CodeBlock>
      </EmptyState>
    </Card>
  );
}

function ReleasesTable(props: { repo: string; now: number }) {
  const releases = createPoll((signal) => api.releases(props.repo, { signal, silent: true }), 15000, { key: () => props.repo, name: "Releases" });
  return (
    <Card flush class="rb-rise rb-stagger-1">
      <CardHeader title="Releases" sub="Tags the release sentinel is shepherding, newest first." />
      <Show
        when={releases.data()?.releases.length}
        fallback={
          releases.error() && !releases.data() ? (
            <Unreachable what="Releases" onRetry={() => void releases.refresh()} />
          ) : (
            <EmptyState compact icon="tag" title={releases.data() ? "No releases tracked yet" : "Loading…"}>
              <Show when={releases.data()}>A release appears here once a version-bump commit lands on the default branch.</Show>
            </EmptyState>
          )
        }
      >
        <Table>
          <thead>
            <tr>
              <Th>Tag</Th>
              <Th>State</Th>
              <Th>Commit</Th>
              <Th num>Rounds</Th>
              <Th>Last error</Th>
              <Th num>Created</Th>
              <Th num>Updated</Th>
            </tr>
          </thead>
          <tbody>
            <Index each={releases.data()!.releases}>
              {(release: () => ReleaseRow) => (
                <tr>
                  <Td primary mono title={release().version}>
                    {release().tag}
                  </Td>
                  <Td>
                    <Badge tone={RELEASE_TONE[release().state] ?? "neutral"} dot>
                      {releaseLabel(release().state)}
                    </Badge>
                  </Td>
                  <Td mono class="rb-muted" title={release().current_sha ?? undefined}>
                    {release().current_sha?.slice(0, 10) ?? "—"}
                  </Td>
                  <Td num>{release().rounds}</Td>
                  <Td>
                    <Show when={release().last_error} fallback={<span class="rb-muted">—</span>}>
                      <span class="rd-error rb-mono" title={release().last_error!}>
                        {release().last_error}
                      </span>
                    </Show>
                  </Td>
                  <Td num title={fmtTimestamp(release().created_at)}>
                    {fmtRelative(release().created_at, props.now)}
                  </Td>
                  <Td num title={fmtTimestamp(release().updated_at)}>
                    {fmtRelative(release().updated_at, props.now)}
                  </Td>
                </tr>
              )}
            </Index>
          </tbody>
        </Table>
      </Show>
    </Card>
  );
}
