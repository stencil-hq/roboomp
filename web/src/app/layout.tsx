// Page-level building blocks shared by every page: document titles, the page
// frame, the page header, the robomp mark, the run target cell and a few
// run-state renderers built from the design system.

import { createEffect, type JSX, onCleanup, Show } from "solid-js";
import { kindLabel, runPath, runTarget, stateBadgeTone, stateLabel, stateTone } from "../api/format";
import type { RunState, RunSummary } from "../api/types";
import { Badge, cx, StatusLine } from "../ui";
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

/** Padded page column (28/32/48, 20px gaps). */
export function Page(props: { class?: string; children: JSX.Element }) {
  return <div class={cx("rb-page", props.class)}>{props.children}</div>;
}

export interface PageHeaderProps {
  /** Crumb after the instance name in the eyebrow, e.g. "queue". */
  crumb: string;
  title: JSX.Element;
  children?: JSX.Element;
  actions?: JSX.Element;
}

/** Eyebrow `brand / crumb`, a 28px title, a lede and right-aligned actions. */
export function PageHeader(props: PageHeaderProps) {
  const app = useApp();
  return (
    <header class="rb-ph">
      <div class="rb-ph-main rb-rise rb-stagger-0">
        <div class="rb-eyebrow">
          {app.brand()}
          <span class="rb-sep">/</span>
          {props.crumb}
        </div>
        <h1 class="rb-ph-title">{props.title}</h1>
        <Show when={props.children}>
          <p class="rb-ph-sub">{props.children}</p>
        </Show>
      </div>
      <Show when={props.actions}>
        <div class="rb-ph-actions rb-rise rb-stagger-1">{props.actions}</div>
      </Show>
    </header>
  );
}

/** robomp mark: an orbit ring around a solid core (primary ink, currentColor). */
export function RobompMark(props: { class?: string }) {
  return (
    <svg class={props.class} viewBox="0 0 24 24" aria-hidden="true">
      <circle cx="12" cy="12" r="9.25" fill="none" stroke="currentColor" stroke-width="2.5" />
      <circle cx="12" cy="12" r="4" fill="currentColor" />
      <circle cx="19.2" cy="5.2" r="2.2" fill="currentColor" />
    </svg>
  );
}

/** State as dot + word (never color alone). */
export function RunStateLine(props: { state: RunState }) {
  return <StatusLine tone={stateTone(props.state)}>{stateLabel(props.state)}</StatusLine>;
}

export function RunStateBadge(props: { state: RunState }) {
  return (
    <Badge tone={stateBadgeTone(props.state)} dot>
      {stateLabel(props.state)}
    </Badge>
  );
}

export function KindBadge(props: { kind: string }) {
  return <Badge>{kindLabel(props.kind)}</Badge>;
}

/** Mono `repo#n` linking to the run, then the human title. */
export function RunTarget(props: { run: RunSummary; link?: boolean }) {
  return (
    <span class="rb-target">
      <Show when={props.link !== false} fallback={<span class="rb-target-key">{runTarget(props.run)}</span>}>
        <a class="rb-target-key" href={runPath(props.run.delivery_id)}>
          {runTarget(props.run)}
        </a>
      </Show>
      <Show when={props.run.title}>
        <span class="rb-target-title" title={props.run.title ?? undefined}>
          {props.run.title}
        </span>
      </Show>
    </span>
  );
}
