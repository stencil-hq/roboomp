// Runs: every webhook-driven run, newest first. Filters (repo, states, kind,
// search, include skipped) live in the URL; the first page refreshes every 5s
// and "Load more" pages older runs by cursor without losing them on refresh.

import { useSearchParams } from "@solidjs/router";
import { createEffect, createMemo, createSignal, For, Index, on, onCleanup, onMount, Show } from "solid-js";
import { api } from "../../api/client";
import { elapsedSeconds, fmtDuration, fmtRelative, fmtTimestamp, kindLabel, stateLabel } from "../../api/format";
import { createNow, createPoll } from "../../api/poll";
import type { RunState, RunSummary } from "../../api/types";
import { PageHeader, RunStateLine, RunTarget, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Button, Card, EmptyState, Icon, Input, onHotkey, Select, Switch, Table, Td, Th, Tr } from "../../ui";
import {
  appendPage,
  CHIP_STATES,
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

  // ─── Sticky geometry: table head docks under the filter bar ───
  const [barHeight, setBarHeight] = createSignal(0);
  let bar: HTMLDivElement | undefined;
  onMount(() => {
    if (!bar) return;
    const observer = new ResizeObserver(() => setBarHeight(bar?.offsetHeight ?? 0));
    observer.observe(bar);
    onCleanup(() => observer.disconnect());
  });

  const clearFilters = () => setSearch({ repo: undefined, state: undefined, kind: undefined, q: undefined, skipped: undefined });
  const toggleState = (state: RunState) => {
    const states = filters().states;
    update({ states: states.includes(state) ? states.filter((s) => s !== state) : [...states, state] });
  };

  const repoOptions = () => [{ value: "", label: "All repos" }, ...(app.config()?.repos ?? []).map((r) => ({ value: r, label: r }))];
  const kindOptions = [{ value: "", label: "All kinds" }, ...RUN_KINDS.map((k) => ({ value: k, label: kindLabel(k) }))];
  const scanFilter = () => Boolean(filters().kind || (filters().q && !/^[\w.-]+\/[\w.-]+#\d+$/.test(filters().q)));

  return (
    <div class="rn" style={{ "--rn-bar-h": `${barHeight()}px` }}>
      <div class="rb-page-hero rn-head">
        <PageHeader crumb="runs" title="Runs">
          Every webhook-driven run, newest first. Skipped deliveries (filtered by policy) are hidden unless you include them.
        </PageHeader>
      </div>

      <div ref={bar} class="rb-sticky-bar rn-bar rb-rise rb-stagger-1">
        <form
          class="rn-filters"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            update({ q: draft().trim() });
          }}
        >
          <Select
            size="sm"
            class="rn-select"
            aria-label="Repository"
            options={repoOptions()}
            value={filters().repo}
            onChange={(repo) => update({ repo })}
          />
          <div class="rn-states" role="group" aria-label="States">
            <For each={CHIP_STATES}>
              {(state) => (
                <button
                  type="button"
                  class="rn-state"
                  data-state={state}
                  aria-pressed={filters().states.includes(state)}
                  onClick={() => toggleState(state)}
                >
                  <span class="rn-state-dot" aria-hidden="true" />
                  {stateLabel(state)}
                </button>
              )}
            </For>
          </div>
          <Select size="sm" class="rn-select" aria-label="Kind" options={kindOptions} value={filters().kind} onChange={(kind) => update({ kind })} />
          <Input
            ref={searchInput}
            size="sm"
            class="rn-search"
            type="search"
            placeholder="repo#123, delivery id or title"
            aria-label="Search runs (Enter applies)"
            prefix={<Icon name="search" size={14} />}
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
          <Show when={hasRunFilters(filters())}>
            <Button type="button" variant="ghost" size="sm" onClick={() => clearFilters()}>
              Clear
            </Button>
          </Show>
        </form>
      </div>

      <div class="rb-page rn-body">
        <Card flush class="rn-card rb-rise rb-stagger-2">
          <Show
            when={rows().length}
            fallback={
              <Show
                when={!poll.loading()}
                fallback={<EmptyState compact icon="activity" title="Loading runs…" />}
              >
                <Show
                  when={!poll.error()}
                  fallback={
                    <EmptyState
                      icon="alert"
                      title="Can't load runs"
                      action={
                        <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => void poll.refresh()}>
                          Retry now
                        </Button>
                      }
                    >
                      <span class="rb-mono">{poll.error()?.detail}</span>
                    </EmptyState>
                  }
                >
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
            <Table sticky dense class="rn-table" aria-label="Runs" aria-busy={loadingMore() ? "true" : undefined}>
              <thead>
                <tr>
                  <Th class="rn-col-state">State</Th>
                  <Th>Target</Th>
                  <Th class="rn-col-kind">Kind</Th>
                  <Th class="rn-col-model">Model</Th>
                  <Th num class="rn-col-attempts">Attempts</Th>
                  <Th class="rn-col-received">Received</Th>
                  <Th num class="rn-col-duration">Duration</Th>
                </tr>
              </thead>
              <tbody>
                <Index each={rows()}>
                  {(run) => (
                    <Tr linked>
                      <Td class="rn-col-state" title={run().error_summary ?? undefined}>
                        <RunStateLine state={run().state} />
                      </Td>
                      <Td class="rn-col-target">
                        <RunTarget run={run()} />
                      </Td>
                      <Td class="rn-col-kind">{kindLabel(run().kind)}</Td>
                      <Td mono class="rn-col-model">
                        <span class="rn-model" title={run().model ?? undefined}>
                          {run().model ?? "—"}
                        </span>
                      </Td>
                      <Td num class="rn-col-attempts">
                        {run().attempts}
                      </Td>
                      <Td mono class="rn-col-received">
                        <span title={`${fmtTimestamp(run().received_at)} UTC`}>{fmtRelative(run().received_at, now())}</span>
                      </Td>
                      <Td num class="rn-col-duration" classList={{ "rn-live": run().state === "running" }}>
                        {fmtDuration(
                          run().state === "running" ? (elapsedSeconds(run().started_at, now()) ?? run().duration_seconds) : run().duration_seconds,
                        )}
                      </Td>
                    </Tr>
                  )}
                </Index>
              </tbody>
            </Table>
            <div class="rn-foot">
              <span class="rb-muted rn-count">
                {rows().length} shown{cursor() ? "" : " · end of list"}
                <Show when={scanFilter()}> · kind and title filters scan 1,000 runs per request</Show>
              </span>
              <Show when={cursor()}>
                <Button size="sm" busy={loadingMore()} onClick={() => void loadMore()}>
                  Load more
                </Button>
              </Show>
            </div>
          </Show>
        </Card>
      </div>
    </div>
  );
}
