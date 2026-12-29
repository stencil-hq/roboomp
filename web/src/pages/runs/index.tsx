// Runs: every webhook-driven run, newest first. Filters (repo, states, kind,
// search, include skipped) live in the URL; the first page refreshes every 5s
// and "Load more" pages older runs by cursor without losing them on refresh.

import { useSearchParams } from "@solidjs/router";
import { Button, EmptyState, Icon, Input, Masthead, onHotkey, Pane, Select, Switch, Table, Td, Th, Wall } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, Index, on, Show } from "solid-js";
import { api } from "../../api/client";
import { elapsedSeconds, fmtCount, fmtDuration, fmtRelative, fmtTimestamp, kindLabel, shortModel, stateLabel } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { RunState, RunSummary } from "../../api/types";
import { Bays, followRow, Loading, RunKey, RunTitleCell, StateMark, Toolbar, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
import {
  appendPage,
  hasRunFilters,
  mergeFirstPage,
  parseRunFilters,
  RUN_KINDS,
  type RunFilters,
  runFiltersToQuery,
  runFiltersToSearch,
} from "./filters";
import "./runs.css";

const PAGE = 50;

export default function RunsPage() {
  const app = useApp();
  const now = createNow(1000);
  const [search, setSearch] = useSearchParams();
  const filters = createMemo(() => parseRunFilters(search), undefined, {
    equals: (a, b) => JSON.stringify(a) === JSON.stringify(b),
  });
  const update = (patch: Partial<RunFilters>) => setSearch(runFiltersToSearch({ ...filters(), ...patch }));
  useTitle(() => (filters().states.length === 1 ? `${stateLabel(filters().states[0])} runs` : "Runs"));

  // ─── Data: polled first page + cursor-loaded older pages ───
  const key = createMemo(() => JSON.stringify(runFiltersToQuery(filters())));
  const [rows, setRows] = createSignal<RunSummary[]>([]);
  const [cursor, setCursor] = createSignal<string | null>(null);
  const [loadingMore, setLoadingMore] = createSignal(false);
  let extended = false;
  let rowsKey = "";
  // New filters: drop the old rows so the table shows loading, not stale matches.
  createEffect(
    on(
      key,
      () => {
        setRows([]);
        setCursor(null);
      },
      { defer: true },
    ),
  );

  const poll = createPoll(
    async (signal) => {
      const k = key();
      const res = await api.runs({ ...runFiltersToQuery(filters()), limit: PAGE }, { signal, silent: true });
      if (k !== rowsKey) {
        rowsKey = k;
        extended = false;
      }
      setRows((current) => mergeFirstPage(current, res, extended));
      if (!extended) setCursor(res.next_cursor);
      return res;
    },
    5000,
    { key, name: "Runs" },
  );

  const loadMore = async () => {
    const from = cursor();
    if (!from || loadingMore()) return;
    const k = key();
    setLoadingMore(true);
    try {
      const res = await api.runs({ ...runFiltersToQuery(filters()), cursor: from, limit: PAGE });
      if (k !== key()) return;
      extended = true;
      setRows((current) => appendPage(current, res.runs));
      setCursor(res.next_cursor);
    } catch {
      // Already toasted by the client.
    } finally {
      setLoadingMore(false);
    }
  };

  // ─── Search draft (Enter applies) ───
  const [draft, setDraft] = createSignal(filters().q);
  createEffect(on(() => filters().q, (q) => setDraft(q)));
  let searchInput: HTMLInputElement | undefined;
  onHotkey("/", () => searchInput?.focus());

  // The table head docks under the filter strip, whatever height that has wrapped to.
  const [dock, setDock] = createSignal(0);

  const clearFilters = () => setSearch({ repo: undefined, state: undefined, kind: undefined, q: undefined, skipped: undefined });
  const toggleState = (state: RunState) => {
    const states = filters().states;
    update({ states: states.includes(state) ? states.filter((s) => s !== state) : [...states, state] });
  };
  const counts = () => app.overview.data()?.counts;
  const scanFilter = () => Boolean(filters().kind || (filters().q && !/^[\w.-]+\/[\w.-]+#\d+$/.test(filters().q)));

  return (
    <div class="console-page" style={{ "--console-dock": `${dock()}px` }}>
      <Wall>
        <Masthead cols={4} rows={2} eyebrow="Every delivery" title="Runs" />
        <Bays
          label="Filter by state"
          cols={12}
          rows={2}
          selected={filters().states}
          onToggle={toggleState}
          items={[
            { id: "queued", label: "Queued", value: fmtCount(counts()?.queued), note: "waiting now", state: "queued" },
            { id: "running", label: "Running", value: fmtCount(counts()?.running), note: "live now", state: "running" },
            { id: "done", label: "Done", value: fmtCount(counts()?.done_24h), note: "in the last 24h", state: "done" },
            { id: "failed", label: "Failed", value: fmtCount(counts()?.failed_24h), note: "in the last 24h", state: "failed" },
          ]}
        />

        <Toolbar sticky onHeight={setDock}>
          <form
            role="search"
            onSubmit={(event) => {
              event.preventDefault();
              update({ q: draft().trim() });
            }}
          >
            <Select aria-label="Repository" value={filters().repo} onChange={(event) => update({ repo: event.currentTarget.value })}>
              <option value="">All repos</option>
              <For each={app.config()?.repos ?? []}>
                {(repo) => (
                  <option value={repo} selected={filters().repo === repo}>
                    {repo}
                  </option>
                )}
              </For>
            </Select>
            <Select aria-label="Kind" value={filters().kind} onChange={(event) => update({ kind: event.currentTarget.value })}>
              <option value="">All kinds</option>
              <For each={RUN_KINDS}>
                {(kind) => (
                  <option value={kind} selected={filters().kind === kind}>
                    {kindLabel(kind)}
                  </option>
                )}
              </For>
            </Select>
            <Input
              ref={searchInput}
              class="is-wide"
              type="search"
              placeholder="repo#123, delivery id or title"
              aria-label="Search runs (Enter applies)"
              prefix={<Icon name="search" size={14} aria-hidden="true" />}
              kbd={draft() !== filters().q ? "↵" : "/"}
              value={draft()}
              onInput={(event) => setDraft(event.currentTarget.value)}
              onKeyDown={(event) => {
                if (event.key === "Escape" && draft() !== filters().q) {
                  event.preventDefault();
                  setDraft(filters().q);
                }
              }}
              spellcheck={false}
              autocomplete="off"
            />
            <Switch checked={filters().skipped} onChange={(skipped) => update({ skipped })} label="Include skipped" />
            <span class="console-toolbar-gap" />
            <Show when={hasRunFilters(filters())}>
              <Button type="button" variant="ghost" size="sm" icon="x" onClick={() => clearFilters()}>
                Clear filters
              </Button>
            </Show>
          </form>
        </Toolbar>

        <Pane
          bleed
          foot={
            rows().length ? (
              <>
                <span>
                  {fmtCount(rows().length)} shown{cursor() ? "" : " · end of list"}
                </span>
                <Show when={scanFilter()}>
                  <span>Kind and title filters scan 1,000 runs per request</span>
                </Show>
              </>
            ) : undefined
          }
        >
          <Show
            when={rows().length}
            fallback={
              <Show when={!poll.loading()} fallback={<Loading lines={8} />}>
                <Show when={!poll.error()} fallback={<Unreachable what="runs" detail={poll.error()?.detail} onRetry={() => void poll.refresh()} />}>
                  <EmptyState
                    icon="filter"
                    title={hasRunFilters(filters()) ? "No runs match these filters" : "No runs yet"}
                    action={
                      <Show when={hasRunFilters(filters())}>
                        <Button size="sm" onClick={() => clearFilters()}>
                          Clear filters
                        </Button>
                      </Show>
                    }
                  >
                    <Show when={hasRunFilters(filters())} fallback="Runs appear here as soon as a webhook is accepted.">
                      <Show when={scanFilter() && cursor()} fallback="Try another state or repository.">
                        Kind and title filters scan 1,000 runs per request; older runs may still match.
                      </Show>
                    </Show>
                  </EmptyState>
                </Show>
              </Show>
            }
          >
            <Table dense class="console-page-table rn-table" aria-label="Runs" aria-busy={loadingMore() ? "true" : undefined}>
              <thead>
                <tr>
                  <Th>State</Th>
                  <Th class="console-col-key">Target</Th>
                  <Th>Title</Th>
                  <Th class="console-narrow">Kind</Th>
                  <Th class="console-wide">Model</Th>
                  <Th num class="console-wide">
                    Tries
                  </Th>
                  <Th num class="console-narrow">
                    Received
                  </Th>
                  <Th num>Duration</Th>
                </tr>
              </thead>
              <tbody>
                <Index each={rows()}>
                  {(run) => (
                    <tr class="console-row-link" classList={{ "tone-red": run().state === "failed" }} onClick={followRow}>
                      <Td>
                        <StateMark state={run().state} />
                      </Td>
                      <Td class="console-col-key">
                        <RunKey run={run()} />
                      </Td>
                      <RunTitleCell run={run()}>
                        <Show when={run().state === "failed" && run().error_summary}>
                          <span class="console-fault" title={run().error_summary ?? undefined}>
                            {run().error_summary}
                          </span>
                        </Show>
                      </RunTitleCell>
                      <Td class="console-narrow">{kindLabel(run().kind)}</Td>
                      <Td mono class="console-wide console-clip console-quiet" title={run().model ?? undefined}>
                        {shortModel(run().model)}
                      </Td>
                      <Td num class="console-wide">
                        {run().attempts}
                      </Td>
                      <Td num class="console-narrow" title={`${fmtTimestamp(run().received_at)} UTC`}>
                        {fmtRelative(run().received_at, now())}
                      </Td>
                      <Td num class={run().state === "running" ? "rn-live" : undefined}>
                        {fmtDuration(run().state === "running" ? (elapsedSeconds(run().started_at, now()) ?? run().duration_seconds) : run().duration_seconds)}
                      </Td>
                    </tr>
                  )}
                </Index>
              </tbody>
            </Table>
            <Show when={cursor()}>
              <div class="rn-more">
                <Button busy={loadingMore()} icon="arrow-down" onClick={() => void loadMore()}>
                  Load {PAGE} more
                </Button>
              </div>
            </Show>
          </Show>
        </Pane>
      </Wall>
    </div>
  );
}
