// Repo detail tabs that are thin views over shared endpoints: Queue (this
// repo's slice of GET /api/queue) and Releases (the release sentinel's rows).

import { Badge, Callout, CodeBlock, EmptyState, IconButton, LinkButton, Pane, StatusDot, Table, TableGroup, Td, Th, type Tone } from "@stencil-hq/ui";
import { createMemo, createSignal, Index, Show } from "solid-js";
import { api, runAction } from "../../api/client";
import { elapsedSeconds, fmtDuration, fmtRelative, fmtTimestamp, runTarget, shortId, shortModel } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { ReleaseRow, RunSummary } from "../../api/types";
import { cancelRunRequest, createConfirm } from "../../app/confirm";
import { followRow, KindBadge, Loading, RunKey, RunTitleCell, Unreachable } from "../../app/kit";
import { useApp } from "../../app/state";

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

  const confirm = createConfirm();
  const act = async (run: RunSummary, action: "promote" | "cancel") => {
    if (action === "cancel" && !(await confirm.ask(cancelRunRequest(run)))) return;
    setBusy(`${action}:${run.delivery_id}`);
    const target = run.issue_key ?? shortId(run.delivery_id);
    const result =
      action === "promote"
        ? await runAction(() => api.promote(run.delivery_id), `Moved ${target} to the front`)
        : await runAction(() => api.cancel(run.delivery_id), `Cancelled ${target}`);
    setBusy(null);
    if (result) void queue.refresh();
  };
  const columns = () => (app.canMutate() ? 7 : 6);

  return (
    <Pane
      code="QUE"
      title="Queue"
      bleed
      tools={
        <>
          <Show when={slice().running.length}>
            <Badge tone="purple" dot>
              {slice().running.length} live
            </Badge>
          </Show>
          <LinkButton href="/queue" variant="ghost" size="sm" trailingIcon="arrow-right">
            All lanes
          </LinkButton>
        </>
      }
      foot={slice().lanes.map((l) => `${l.lane.name}: ${l.lane.running}/${l.lane.capacity} slots busy`).join(" · ") || undefined}
    >
      <Show
        when={queue.data()}
        fallback={
          <Show when={queue.error()} fallback={<Loading lines={5} />}>
            {(error) => <Unreachable what="the queue" detail={error().detail} onRetry={() => void queue.refresh()} />}
          </Show>
        }
      >
        <Show when={slice().truncated}>
          <div class="re-note-strip">
            <Callout>The queue lists the first 200 queued runs per lane; this repository may have more further back.</Callout>
          </div>
        </Show>
        <Table dense aria-label="Running and queued runs of this repository">
          <thead>
            <tr>
              <Th num>#</Th>
              <Th class="console-col-key">Target</Th>
              <Th class="console-cell-title">Title</Th>
              <Th class="console-narrow">Kind</Th>
              <Th class="console-wide">Model</Th>
              <Th num title="How long a running run has taken; how long a queued run has waited">
                Time
              </Th>
              <Show when={app.canMutate()}>
                <Th>
                  <span class="sr-only">Actions</span>
                </Th>
              </Show>
            </tr>
          </thead>
          <tbody>
            <TableGroup label="Running" count={slice().running.length} />
            <Show
              when={slice().running.length}
              fallback={
                <tr>
                  <td class="re-none" colSpan={columns()}>
                    Nothing running for this repository.
                  </td>
                </tr>
              }
            >
              <Index each={slice().running}>
                {(run) => (
                  <tr class="console-row-link" onClick={followRow}>
                    <Td num>
                      <StatusDot tone="purple" />
                      <span class="sr-only">Running</span>
                    </Td>
                    <Td class="console-col-key">
                      <RunKey run={run()} />
                    </Td>
                    <RunTitleCell run={run()} />
                    <Td class="console-narrow">
                      <KindBadge kind={run().kind} />
                    </Td>
                    <Td mono class="console-wide console-clip console-quiet" title={run().model ?? undefined}>
                      {shortModel(run().model)}
                    </Td>
                    <Td num>{fmtDuration(elapsedSeconds(run().started_at, now()) ?? run().duration_seconds)}</Td>
                    <Show when={app.canMutate()}>
                      <Td class="console-cell-keys">
                        <IconButton size="sm" icon="x" label={`Cancel ${runTarget(run())}`} disabled={busy() === `cancel:${run().delivery_id}`} onClick={() => void act(run(), "cancel")} />
                      </Td>
                    </Show>
                  </tr>
                )}
              </Index>
            </Show>
          </tbody>
          <tbody>
            <TableGroup label="Queued, in claim order within the lane" count={slice().queued.length} />
            <Show
              when={slice().queued.length}
              fallback={
                <tr>
                  <td class="re-none" colSpan={columns()}>
                    Nothing queued for this repository.
                  </td>
                </tr>
              }
            >
              <Index each={slice().queued}>
                {(row) => (
                  <tr class="console-row-link" onClick={followRow}>
                    <Td idx aria-label={`Lane position ${row().position}`}>
                      {row().position}
                    </Td>
                    <Td class="console-col-key">
                      <RunKey run={row().run} />
                    </Td>
                    <RunTitleCell run={row().run} />
                    <Td class="console-narrow">
                      <KindBadge kind={row().run.kind} />
                    </Td>
                    <Td class="console-wide console-quiet">—</Td>
                    <Td num title={fmtTimestamp(row().run.received_at)}>
                      {fmtDuration(elapsedSeconds(row().run.received_at, now()))}
                    </Td>
                    <Show when={app.canMutate()}>
                      <Td class="console-cell-keys">
                        <IconButton
                          size="sm"
                          icon="arrow-up"
                          label={row().position === 1 ? "Already first in its lane" : `Promote ${runTarget(row().run)} to the front`}
                          disabled={row().position === 1 || busy() === `promote:${row().run.delivery_id}`}
                          onClick={() => void act(row().run, "promote")}
                        />
                        <IconButton
                          size="sm"
                          icon="x"
                          label={`Drop ${runTarget(row().run)} from the queue`}
                          disabled={busy() === `cancel:${row().run.delivery_id}`}
                          onClick={() => void act(row().run, "cancel")}
                        />
                      </Td>
                    </Show>
                  </tr>
                )}
              </Index>
            </Show>
          </tbody>
        </Table>
      </Show>
      {confirm.view()}
    </Pane>
  );
}

// ─── Releases ───

const RELEASE_TONE: Record<string, Tone> = {
  awaiting_ci: "purple",
  fixing: "purple",
  green: "blue",
  failed: "red",
  superseded: "neutral",
};

function releaseLabel(state: string): string {
  return state === "awaiting_ci" ? "Awaiting CI" : state[0].toUpperCase() + state.slice(1).replaceAll("_", " ");
}

export function ReleasesTab(props: { repo: string; enabled: boolean | undefined; manifest: string | null; now: number }) {
  return (
    <Show
      when={props.enabled !== undefined}
      fallback={
        <Pane code="REL" title="Releases">
          <Loading lines={4} />
        </Pane>
      }
    >
      <Show when={props.enabled} fallback={<ReleasesDisabled repo={props.repo} manifest={props.manifest} />}>
        <ReleasesTable repo={props.repo} now={props.now} />
      </Show>
    </Show>
  );
}

function ReleasesDisabled(props: { repo: string; manifest: string | null }) {
  return (
    <Pane code="REL" title="Releases">
      <EmptyState icon="tag" title="The release sentinel is off for this repository">
        <p class="re-empty-p">
          When enabled, roboomp watches CI on version-bump commits, fixes red runs and retags until the release is green. Turn it on in{" "}
          <span class="mono">{props.manifest ?? "the repository's manifest"}</span> (or under <span class="mono">[repos."{props.repo}".release]</span> for this
          repository only), run <span class="mono">robomp config check</span>, then restart roboomp:
        </p>
        <CodeBlock class="re-empty-code" filename="robomp.toml" copy={"[release]\nenabled = true"}>
          {"[release]\nenabled = true"}
        </CodeBlock>
      </EmptyState>
    </Pane>
  );
}

function ReleasesTable(props: { repo: string; now: number }) {
  const releases = createPoll((signal) => api.releases(props.repo, { signal, silent: true }), 15000, { key: () => props.repo, name: "Releases" });
  return (
    <Pane code="REL" title="Releases" bleed foot="Tags the release sentinel is shepherding · newest first">
      <Show
        when={releases.data()?.releases.length}
        fallback={
          <Show when={releases.data()} fallback={<Show when={releases.error()} fallback={<Loading lines={4} />}>{(error) => <Unreachable what="releases" detail={error().detail} onRetry={() => void releases.refresh()} />}</Show>}>
            <EmptyState icon="tag" title="No releases tracked yet">
              A release appears here once a version-bump commit lands on the default branch.
            </EmptyState>
          </Show>
        }
      >
        <Table aria-label="Releases">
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
                <tr classList={{ "tone-red": release().state === "failed" }}>
                  <Td primary mono title={release().version}>
                    {release().tag}
                  </Td>
                  <Td>
                    <Badge tone={RELEASE_TONE[release().state] ?? "neutral"} dot>
                      {releaseLabel(release().state)}
                    </Badge>
                  </Td>
                  <Td mono class="console-quiet" title={release().current_sha ?? undefined}>
                    {release().current_sha?.slice(0, 10) ?? "—"}
                  </Td>
                  <Td num>{release().rounds}</Td>
                  <Td class="console-cell-title">
                    <Show when={release().last_error} fallback={<span class="console-quiet">—</span>}>
                      <span class="console-fault" title={release().last_error!}>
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
    </Pane>
  );
}
