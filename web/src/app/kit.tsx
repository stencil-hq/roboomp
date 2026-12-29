// Console parts built from `@stencil-hq/ui` that more than one page shows.

import { Badge, Button, createTileRows, EmptyState, Skeleton, StatusDot, Tabs, Td } from "@stencil-hq/ui";
import { createEffect, createMemo, Index, type JSX, onCleanup, onMount, Show } from "solid-js";
import { kindLabel, runPath, runTarget, runTone, stateLabel } from "../api/format";
import type { RunState, RunSummary } from "../api/types";
import { useApp } from "./state";

/** Sets `document.title` to "<title> · <brand>" while the page is mounted. */
export function useTitle(title: () => string | undefined) {
  const app = useApp();
  createEffect(() => {
    const t = title();
    document.title = t ? `${t} · ${app.brand()}` : app.brand();
  });
  onCleanup(() => {
    document.title = app.brand();
  });
}

/** Where a wall child sits, in whole tiles: the custom properties the wall grid reads. */
export function tile(place: { cols?: number; rows?: number; col?: number; row?: number }): JSX.CSSProperties {
  return { "--tile-cols": place.cols, "--tile-rows": place.rows, "--tile-col": place.col, "--tile-row": place.row };
}

// ─── Runs ───

/** A run's handle: mono `owner/repo#n` (or its repo, or its short delivery id) leading to the run. */
export function RunKey(props: { run: RunSummary }) {
  return (
    <a class="console-run-key mono" href={runPath(props.run.delivery_id)}>
      {runTarget(props.run)}
    </a>
  );
}

/**
 * The cell a run is read by: its title, and under it whatever the table adds
 * (an error, a trace tail). At phone width the table drops its Target column
 * (`console-col-key`) and the handle is set here, above the title, so title
 * and error get the row's width.
 */
export function RunTitleCell(props: { run: RunSummary; children?: JSX.Element }) {
  return (
    <Td primary class="console-cell-title">
      <a class="console-run-key is-stacked mono" href={runPath(props.run.delivery_id)}>
        {runTarget(props.run)}
      </a>
      <span class="console-run-title" title={props.run.title ?? undefined}>
        {props.run.title ?? "—"}
      </span>
      {props.children}
    </Td>
  );
}

/** The kind of work a run does, as a plate. */
export function KindBadge(props: { kind: string }) {
  return <Badge>{kindLabel(props.kind)}</Badge>;
}

/** A run's state as light and word (never colour alone). */
export function StateMark(props: { state: RunState | string }) {
  return (
    <span class="console-state">
      <StatusDot tone={runTone(props.state)} label={stateLabel(props.state)} />
    </span>
  );
}

const INTERACTIVE = "a, button, input, select, textarea, label, summary";

/**
 * `onClick` of a table row that leads somewhere: a press anywhere on it
 * follows the row's first link, which stays the keyboard and screen-reader
 * target. Presses on controls and text selections are left alone.
 */
export function followRow(event: MouseEvent & { currentTarget: HTMLTableRowElement }): void {
  if (event.defaultPrevented) return;
  if ((event.target as Element).closest(INTERACTIVE) || window.getSelection()?.toString()) return;
  event.currentTarget.querySelector<HTMLAnchorElement>("a[href]")?.click();
}

/** Square disclosure marker: a plus when folded, a filled minus when open. The package draws the same mark inside its own tree and disclosure. */
export function FoldMark(props: { open: boolean }) {
  return <span class={props.open ? "console-fold is-open" : "console-fold"} aria-hidden="true" />;
}

// ─── Pane states ───

/** Rows of checker standing in for a pane's content until its first response lands. */
export function Loading(props: { lines?: number; label?: string }) {
  return (
    <div class="console-loading" role="status" aria-label={props.label ?? "Loading"}>
      <Skeleton lines={props.lines ?? 4} />
    </div>
  );
}

/** A pane whose request failed: what is missing, the server's own words, and a key to ask again. */
export function Unreachable(props: { what: string; detail?: string | undefined; onRetry: () => void }) {
  return (
    <EmptyState
      icon="alert"
      title={`Can't load ${props.what}`}
      action={
        <Button size="sm" icon="refresh" onClick={() => props.onRetry()}>
          Retry now
        </Button>
      }
    >
      <Show when={props.detail} fallback="The roboomp server did not answer. Retrying automatically.">
        <span class="mono">{props.detail}</span>
      </Show>
    </EmptyState>
  );
}

// ─── Toolbar ───

/**
 * The strip of filters and keys over a page's data: one tile high (more when
 * its controls wrap), across the wall. `sticky` docks it under the bar while
 * the data scrolls; `onHeight` reports its height in px so a table head can
 * dock under it in turn.
 */
export function Toolbar(props: { sticky?: boolean; onHeight?: (px: number) => void; children: JSX.Element }) {
  let plate: HTMLDivElement | undefined;
  const rows = createTileRows(() => plate);
  onMount(() => {
    if (!plate || !props.onHeight) return;
    const observer = new ResizeObserver(() => props.onHeight?.(plate?.offsetHeight ?? 0));
    observer.observe(plate);
    onCleanup(() => observer.disconnect());
  });
  return (
    <div ref={plate} class={props.sticky ? "console-toolbar is-sticky" : "console-toolbar"} style={tile({ rows: rows() })}>
      <div class="console-toolbar-row">{props.children}</div>
    </div>
  );
}

/**
 * A page's tabs on a docked strip. The rail scrolls sideways where it does not
 * fit (a phone shows three or four of six), so the chosen tab is brought into
 * view whenever it changes, a deep link's included.
 */
export function TabStrip<T extends string>(props: {
  label: string;
  items: { id: T; label: string; count?: number }[];
  value: T;
  onChange: (id: T) => void;
  onHeight?: (px: number) => void;
}) {
  let host: HTMLDivElement | undefined;
  // Counts arrive after the first paint and widen the tabs, so they move the chosen one too.
  const widths = createMemo(() => props.items.map((item) => item.count ?? "").join());
  createEffect(() => {
    props.value;
    widths();
    requestAnimationFrame(() => {
      const chosen = host?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]');
      const rail = chosen?.parentElement;
      if (!chosen || !rail) return;
      const left = chosen.offsetLeft;
      const right = left + chosen.offsetWidth;
      if (left < rail.scrollLeft) rail.scrollLeft = left;
      else if (right > rail.scrollLeft + rail.clientWidth) rail.scrollLeft = right - rail.clientWidth;
    });
  });
  return (
    <Toolbar sticky onHeight={props.onHeight}>
      <div ref={host} class="console-tabstrip">
        <Tabs aria-label={props.label} items={props.items} value={props.value} onChange={props.onChange} />
      </div>
    </Toolbar>
  );
}

// ─── Bays ───

/** One readout of a {@link Bays} plate. */
export interface Bay<T extends string> {
  id: T;
  /** Stencilled name of the readout. */
  label: string;
  /** The figure, already formatted. */
  value: string;
  /** Quiet line under the figure: what it counts, or over what window. */
  note?: string;
  /** Run state whose tone lights the bay's square. */
  state?: RunState;
}

/**
 * A plate of readouts that are also keys: each bay shows a figure and, pressed,
 * filters the page to it. Several can be down at once.
 */
export function Bays<T extends string>(props: {
  label: string;
  items: Bay<T>[];
  selected: readonly T[];
  onToggle: (id: T) => void;
  cols: number;
  rows: number;
}) {
  return (
    <div class="console-bays" role="group" aria-label={props.label} style={tile({ cols: props.cols, rows: props.rows })}>
      {/* By position: the figures change with every poll, the keys (and the focus on them) stay. */}
      <Index each={props.items}>
        {(bay) => (
          <button type="button" class="console-bay" aria-pressed={props.selected.includes(bay().id)} onClick={() => props.onToggle(bay().id)}>
            <span class="console-bay-head">
              <span class="stencil">{bay().label}</span>
              <Show when={bay().state}>{(state) => <StatusDot tone={runTone(state())} />}</Show>
            </span>
            <b class="console-bay-value">{bay().value}</b>
            <Show when={bay().note}>
              <span class="console-bay-note">{bay().note}</span>
            </Show>
          </button>
        )}
      </Index>
    </div>
  );
}
