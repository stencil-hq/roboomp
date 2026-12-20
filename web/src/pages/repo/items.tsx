// Items tab: open (or all) issues and PRs from the issue index joined with
// robomp's own state and latest run. The first page is polled; "Load more"
// appends cursor pages that stay until the filters change.

import { useSearchParams } from "@solidjs/router";
import { createEffect, createMemo, createSignal, Index, on, onCleanup, Show } from "solid-js";
import { ApiError, api } from "../../api/client";
import { fmtCount, fmtRelative, fmtTimestamp, runPath, stateLabel, stateTone } from "../../api/format";
import { createPoll } from "../../api/poll";
import type { RepoItem } from "../../api/types";
import { Badge, Button, Card, Chip, EmptyState, Icon, Input, SegmentedControl, StatusDot, Table, Td, Th, Tr } from "../../ui";
import { type ItemFilters, itemsQuery, labelsView, mergeItems, parseItemFilters, robompBadge } from "./model";
import { Unreachable } from "./panels";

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
    <div class="rb-stack">
      <div class="rd-toolbar rb-rise rb-stagger-1">
        <SegmentedControl
          size="sm"
          aria-label="Item state"
          items={[
            { id: "open", label: "Open" },
            { id: "all", label: "All" },
          ]}
          value={filters().state}
          onChange={(state) => setSearch({ state: state === "open" ? undefined : state }, { replace: true })}
        />
        <SegmentedControl
          size="sm"
          aria-label="Item kind"
          items={[
            { id: "all", label: "Issues + PRs" },
            { id: "issue", label: "Issues", icon: <Icon name="issue" size={14} /> },
            { id: "pr", label: "PRs", icon: <Icon name="git-pr" size={14} /> },
          ]}
          value={filters().kind}
          onChange={(kind) => setSearch({ kind: kind === "all" ? undefined : kind }, { replace: true })}
        />
        <Input
          class="rd-search"
          size="sm"
          type="search"
          placeholder="Search title or #number"
          aria-label="Search items"
          prefix={<Icon name="search" size={14} />}
          value={draft()}
          onInput={(event) => onSearch(event.currentTarget.value)}
        />
        <span class="rd-toolbar-meta rb-muted">
          <Show when={first.data()}>
            {fmtCount(items().length)} shown{cursor() ? " · more available" : ""}
          </Show>
        </span>
      </div>

      <Card flush class="rb-rise rb-stagger-2">
        <Show
          when={items().length}
          fallback={
            first.error() && !first.data() ? (
              <Unreachable what="Items" onRetry={() => void first.refresh()} />
            ) : (
              <EmptyState compact icon="inbox" title={!first.data() ? "Loading…" : filters().q ? "No items match" : filters().state === "open" ? "No open items" : "No items in the index"}>
                <Show when={first.data() && filters().q}>Nothing matches “{filters().q}”. Search covers titles and exact numbers.</Show>
                <Show when={first.data() && !filters().q}>The issue index is synced from the forge; check the sync time above.</Show>
              </EmptyState>
            )
          }
        >
          <Table dense class="rd-items">
            <thead>
              <tr>
                <Th num>#</Th>
                <Th>
                  <span class="rb-sr-only">Kind</span>
                </Th>
                <Th>Title</Th>
                <Th>Author</Th>
                <Th>roboomp</Th>
                <Th>Latest run</Th>
                <Th num>Updated</Th>
              </tr>
            </thead>
            <tbody>
              <Index each={items()}>
                {(item, i) => <ItemRow item={item()} now={props.now} index={i} />}
              </Index>
            </tbody>
          </Table>
          <Show when={cursor()}>
            <div class="rb-load-more">
              <Button size="sm" busy={loadingMore()} icon={<Icon name="chevron-down" size={14} />} onClick={() => void loadMore()}>
                Load {PAGE} more
              </Button>
            </div>
          </Show>
        </Show>
      </Card>
    </div>
  );
}

function ItemRow(props: { item: RepoItem; now: number; index: number }) {
  const labels = () => labelsView(props.item.labels);
  const closed = () => props.item.state !== "open";
  return (
    <Tr class="rb-rise" style={{ "--i": Math.min(props.index, 14) + 2 }}>
      <Td num>
        <a class="rd-num" href={props.item.html_url} target="_blank" rel="noreferrer" title="Open on the forge">
          {props.item.number}
        </a>
      </Td>
      <Td class="rd-kind">
        <span classList={{ "rd-kind--pr": props.item.is_pr, "rd-kind--closed": closed() }} title={`${props.item.is_pr ? "Pull request" : "Issue"}${closed() ? ` · ${props.item.state_reason || props.item.state}` : ""}`}>
          <Icon name={props.item.is_pr ? "git-pr" : "issue"} size={14} label={props.item.is_pr ? "Pull request" : "Issue"} />
        </span>
      </Td>
      <Td class="rd-title-cell">
        <div class="rd-title-line">
          <span class="rd-item-title" classList={{ "rb-muted": closed() }} title={props.item.title}>
            {props.item.title}
          </span>
          <Show when={closed()}>
            <Badge>{props.item.state_reason === "not_planned" ? "Not planned" : "Closed"}</Badge>
          </Show>
          <Index each={labels().shown}>{(label) => <Chip class="rd-label">{label()}</Chip>}</Index>
          <Show when={labels().more}>
            <Chip class="rd-label" title={props.item.labels.slice(3).join(", ")}>
              +{labels().more}
            </Chip>
          </Show>
        </div>
      </Td>
      <Td class="rd-author">{props.item.author ?? "—"}</Td>
      <Td>
        <Show when={props.item.robomp} fallback={<span class="rb-muted">untouched</span>}>
          {(robomp) => (
            <span class="rb-row rd-nowrap">
              <Badge tone={robompBadge(robomp()).tone}>{robompBadge(robomp()).label}</Badge>
              <Show when={robomp().classification}>
                <Chip>{robomp().classification}</Chip>
              </Show>
            </span>
          )}
        </Show>
      </Td>
      <Td>
        <Show when={props.item.latest_run} fallback={<span class="rb-muted">—</span>}>
          {(run) => (
            <a class={`rd-run rb-status rb-status--${stateTone(run().state)}`} href={runPath(run().delivery_id)} title={`${run().kind} · ${fmtTimestamp(run().received_at)}`}>
              <StatusDot tone={stateTone(run().state)} />
              {stateLabel(run().state)}
            </a>
          )}
        </Show>
      </Td>
      <Td num title={fmtTimestamp(props.item.updated_at)}>
        {fmtRelative(props.item.updated_at, props.now)}
      </Td>
    </Tr>
  );
}
