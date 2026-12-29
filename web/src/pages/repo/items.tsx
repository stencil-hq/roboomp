// Items tab: open (or all) issues and PRs from the issue index joined with
// robomp's own state and latest run. The first page is polled; "Load more"
// appends cursor pages that stay until the filters change.

import { useSearchParams } from "@solidjs/router";
import { Badge, Button, Chip, EmptyState, Icon, Input, Pane, SegmentedControl, Table, Td, Th } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, Index, on, onCleanup, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtCount, fmtRelative, fmtTimestamp, runPath } from "../../api/format";
import { createPoll } from "../../api/poll";
import type { RepoItem } from "../../api/types";
import { Loading, StateMark, Toolbar, Unreachable } from "../../app/kit";
import { type ItemFilters, itemsQuery, labelsView, mergeItems, parseItemFilters, robompBadge } from "./model";

const PAGE = 100;

export function ItemsTab(props: { repo: string; now: number }) {
  const [search, setSearch] = useSearchParams<{ state?: string; kind?: string; q?: string }>();
  const filters = createMemo(() => parseItemFilters(search), undefined, {
    equals: (a: ItemFilters, b: ItemFilters) => a.state === b.state && a.kind === b.kind && a.q === b.q,
  });
  const key = () => [props.repo, filters()] as const;

  const first = createPoll((signal) => api.repoItems(props.repo, itemsQuery(filters(), undefined, PAGE), { signal, silent: true }), 15000, { key, name: "Items" });
  const [more, setMore] = createSignal<RepoItem[]>([]);
  // undefined: continue from the first page's cursor; null: no more pages.
  const [moreCursor, setMoreCursor] = createSignal<string | null | undefined>(undefined);
  const [loadingMore, setLoadingMore] = createSignal(false);
  let moreCtrl: AbortController | null = null;
  createEffect(
    on(key, () => {
      moreCtrl?.abort();
      setMore([]);
      setMoreCursor(undefined);
      setLoadingMore(false);
    }),
  );
  onCleanup(() => moreCtrl?.abort());

  const items = createMemo(() => mergeItems(first.data()?.items ?? [], more()));
  const cursor = () => (moreCursor() === undefined ? first.data()?.next_cursor : moreCursor());

  const loadMore = async () => {
    const from = cursor();
    if (!from) return;
    const ctrl = new AbortController();
    moreCtrl = ctrl;
    setLoadingMore(true);
    try {
      const page = await api.repoItems(props.repo, itemsQuery(filters(), from, PAGE), { signal: ctrl.signal });
      setMore((prev) => [...prev, ...page.items]);
      setMoreCursor(page.next_cursor);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    } finally {
      if (moreCtrl === ctrl) setLoadingMore(false);
    }
  };

  // The search box edits a local draft and commits it to the URL after a pause.
  const [draft, setDraft] = createSignal(search.q ?? "");
  let debounce = 0;
  onCleanup(() => window.clearTimeout(debounce));
  const onSearch = (value: string) => {
    setDraft(value);
    window.clearTimeout(debounce);
    debounce = window.setTimeout(() => setSearch({ q: value.trim() || undefined }, { replace: true }), 250);
  };
  createEffect(on(() => search.q, (q) => q !== draft().trim() && setDraft(q ?? ""), { defer: true }));

  return (
    <>
      <Toolbar>
        <SegmentedControl
          aria-label="Item state"
          items={[
            { id: "open", label: "Open" },
            { id: "all", label: "All" },
          ]}
          value={filters().state}
          onChange={(state) => setSearch({ state: state === "open" ? undefined : state }, { replace: true })}
        />
        <SegmentedControl
          aria-label="Item kind"
          items={[
            { id: "all", label: "Issues + PRs" },
            { id: "issue", label: "Issues" },
            { id: "pr", label: "PRs" },
          ]}
          value={filters().kind}
          onChange={(kind) => setSearch({ kind: kind === "all" ? undefined : kind }, { replace: true })}
        />
        <Input
          class="is-wide"
          type="search"
          placeholder="Search title or #number"
          aria-label="Search items"
          prefix={<Icon name="search" size={14} aria-hidden="true" />}
          value={draft()}
          onInput={(event) => onSearch(event.currentTarget.value)}
          spellcheck={false}
          autocomplete="off"
        />
        <span class="console-toolbar-gap" />
        <Show when={first.data()}>
          <span class="console-toolbar-note" role="status">
            {fmtCount(items().length)} shown{cursor() ? " · more available" : ""}
          </span>
        </Show>
      </Toolbar>

      <Pane bleed>
        <Show
          when={items().length}
          fallback={
            <Show when={first.data()} fallback={<Show when={first.error()} fallback={<Loading lines={8} />}>{(error) => <Unreachable what="items" detail={error().detail} onRetry={() => void first.refresh()} />}</Show>}>
              <EmptyState icon="filter" title={filters().q ? "No items match" : filters().state === "open" ? "No open items" : "No items in the index"}>
                <Show when={filters().q} fallback="The issue index is synced from the forge; check the sync time above.">
                  Nothing matches “{filters().q}”. Search covers titles and exact numbers.
                </Show>
              </EmptyState>
            </Show>
          }
        >
          <Table dense class="console-page-table re-items" aria-label="Issues and pull requests">
            <thead>
              <tr>
                <Th num>#</Th>
                <Th>Kind</Th>
                <Th>Title</Th>
                <Th class="console-wide">Author</Th>
                <Th>roboomp</Th>
                <Th>Latest run</Th>
                <Th num class="console-wide">
                  Updated
                </Th>
              </tr>
            </thead>
            <tbody>
              <Index each={items()}>{(item) => <ItemRow item={item()} now={props.now} />}</Index>
            </tbody>
          </Table>
          <Show when={cursor()}>
            <div class="re-more">
              <Button busy={loadingMore()} icon="arrow-down" onClick={() => void loadMore()}>
                Load {PAGE} more
              </Button>
            </div>
          </Show>
        </Show>
      </Pane>
    </>
  );
}

function ItemRow(props: { item: RepoItem; now: number }) {
  const labels = () => labelsView(props.item.labels);
  const closed = () => props.item.state !== "open";
  return (
    <tr>
      <Td num mono>
        <a class="console-ref" href={props.item.html_url} target="_blank" rel="noreferrer" title="Open on the forge">
          {props.item.number}
        </a>
      </Td>
      <Td class={props.item.is_pr ? "re-kind is-pr" : "re-kind"} title={`${props.item.is_pr ? "Pull request" : "Issue"}${closed() ? ` · ${props.item.state_reason || props.item.state}` : ""}`}>
        {props.item.is_pr ? "PR" : "Issue"}
      </Td>
      <Td class="console-cell-title">
        <span class="re-title-line">
          <span class="re-item-title" classList={{ "console-quiet": closed() }} title={props.item.title}>
            {props.item.title}
          </span>
          <Show when={closed()}>
            <Badge>{props.item.state_reason === "not_planned" ? "Not planned" : "Closed"}</Badge>
          </Show>
          <span class="re-labels" title={props.item.labels.join(", ")}>
            <Index each={labels().shown}>{(label) => <Chip>{label()}</Chip>}</Index>
            <Show when={labels().more}>
              <Chip>+{labels().more}</Chip>
            </Show>
          </span>
        </span>
      </Td>
      <Td mono class="console-wide console-clip console-quiet" title={props.item.author ?? undefined}>
        {props.item.author ?? "—"}
      </Td>
      <Td>
        <Show when={props.item.robomp} fallback={<span class="console-quiet">untouched</span>}>
          {(robomp) => (
            <span class="re-inline is-row">
              <Badge tone={robompBadge(robomp()).tone} dot={robompBadge(robomp()).tone === "purple"}>
                {robompBadge(robomp()).label}
              </Badge>
              <Show when={robomp().classification}>
                <Chip>{robomp().classification}</Chip>
              </Show>
            </span>
          )}
        </Show>
      </Td>
      <Td>
        <Show when={props.item.latest_run} fallback={<span class="console-quiet">—</span>}>
          {(run) => (
            <a class="re-run" href={runPath(run().delivery_id)} title={`${run().kind} · ${fmtTimestamp(run().received_at)}`}>
              <StateMark state={run().state} />
            </a>
          )}
        </Show>
      </Td>
      <Td num class="console-wide" title={fmtTimestamp(props.item.updated_at)}>
        {fmtRelative(props.item.updated_at, props.now)}
      </Td>
    </tr>
  );
}
