import { createSignal, For, type JSX, onCleanup, Show, splitProps } from "solid-js";
import { cx } from "../util";
import { IconButton } from "./Button";
import { Icon, type IconName } from "./Icon";

// ─── Card ───

export interface CardProps extends JSX.HTMLAttributes<HTMLDivElement> {
  variant?: "solid" | "glass";
  /** Pointer glow on hover. */
  spotlight?: boolean;
  /** Pointer cursor, 2px lift, focus ring. */
  interactive?: boolean;
  /** No padding/gap; for CardHeader + rows or a Table edge to edge. */
  flush?: boolean;
}

/** 12px card with the top-lit gradient hairline (`.rb-gb`). */
export function Card(props: CardProps) {
  const [local, rest] = splitProps(props, ["variant", "spotlight", "interactive", "flush", "class"]);
  return (
    <div
      class={cx(
        "rb-card rb-gb",
        local.variant === "glass" && "rb-card--glass",
        local.spotlight && "rb-spot",
        local.interactive && "rb-card--interactive",
        local.flush && "rb-card--flush",
        local.class,
      )}
      {...rest}
    />
  );
}

export interface CardHeaderProps {
  title: JSX.Element;
  /** Secondary line under the title. */
  sub?: JSX.Element;
  actions?: JSX.Element;
  /** Heading level for the title (default 2). */
  level?: 2 | 3;
  class?: string;
}

export function CardHeader(props: CardHeaderProps) {
  return (
    <div class={cx("rb-card-head", props.class)}>
      <div class="rb-card-head-main">
        <Show when={props.level === 3} fallback={<h2 class="rb-card-head-title">{props.title}</h2>}>
          <h3 class="rb-card-head-title">{props.title}</h3>
        </Show>
        <Show when={props.sub}>
          <div class="rb-card-head-sub">{props.sub}</div>
        </Show>
      </div>
      <Show when={props.actions}>
        <div class="rb-card-head-actions">{props.actions}</div>
      </Show>
    </div>
  );
}

// ─── Stat ───

export interface StatProps {
  label: JSX.Element;
  value: JSX.Element;
  /** Small unit after the value ("%", "/ 6"). */
  unit?: JSX.Element;
  /** Mono line under the value; `<b>` inside is app-gradient text. */
  delta?: JSX.Element;
  /** Right column, e.g. a Sparkline. */
  trend?: JSX.Element;
}

export function Stat(props: StatProps) {
  return (
    <div class="rb-stat">
      <div class="rb-stat-label">{props.label}</div>
      <div class="rb-stat-value">
        {props.value}
        <Show when={props.unit}>
          <span class="rb-stat-unit">{props.unit}</span>
        </Show>
      </div>
      <Show when={props.delta}>
        <div class="rb-stat-delta">{props.delta}</div>
      </Show>
      <Show when={props.trend}>
        <div class="rb-stat-trend">{props.trend}</div>
      </Show>
    </div>
  );
}

/** Flush card laying Stats out in auto-fit columns with inset hairlines. */
export function StatGroup(props: CardProps) {
  const [local, rest] = splitProps(props, ["class"]);
  return <Card flush class={cx("rb-stat-group", local.class)} {...rest} />;
}

// ─── Badge / status ───

export type Tone = "neutral" | "accent" | "success" | "warning" | "danger" | "live";
export type DotTone = "live" | "success" | "warning" | "danger" | "accent" | "idle";

export interface BadgeProps extends JSX.HTMLAttributes<HTMLSpanElement> {
  tone?: Tone;
  /** Leading 6px dot (live breathes). */
  dot?: boolean;
  /** Mono 11.5px (versions, codes). */
  mono?: boolean;
}

/** 20px pill with a sentence-case word. */
export function Badge(props: BadgeProps) {
  const [local, rest] = splitProps(props, ["tone", "dot", "mono", "class", "children"]);
  return (
    <span class={cx("rb-badge", `rb-badge--${local.tone ?? "neutral"}`, local.mono && "rb-badge--mono", local.class)} {...rest}>
      <Show when={local.dot ?? local.tone === "live"}>
        <span class="rb-badge-dot" aria-hidden="true" />
      </Show>
      {local.children}
    </span>
  );
}

/** Mono keyword token (labels, flags). */
export function Chip(props: JSX.HTMLAttributes<HTMLSpanElement>) {
  const [local, rest] = splitProps(props, ["class"]);
  return <span class={cx("rb-chip", local.class)} {...rest} />;
}

export interface StatusDotProps {
  tone: DotTone;
  /** Pinging halo; defaults on for `live`. */
  ping?: boolean;
  /** Accessible name; dots without one are decorative. */
  label?: string;
  class?: string;
}

export function StatusDot(props: StatusDotProps) {
  return (
    <span
      class={cx("rb-dot", `rb-dot--${props.tone}`, (props.ping ?? props.tone === "live") && "rb-dot--ping", props.class)}
      role={props.label ? "img" : undefined}
      aria-label={props.label}
      aria-hidden={props.label ? undefined : "true"}
    />
  );
}

/** Dot + word in the tone color ("color is never the only signal"). */
export function StatusLine(props: { tone: DotTone; ping?: boolean; children: JSX.Element; class?: string }) {
  return (
    <span class={cx("rb-status", `rb-status--${props.tone}`, props.class)}>
      <StatusDot tone={props.tone} ping={props.ping} />
      {props.children}
    </span>
  );
}

// ─── Table ───

export interface TableProps extends JSX.HTMLAttributes<HTMLTableElement> {
  /** Sticky header row at `--rb-table-sticky-top` (default: under the topbar). */
  sticky?: boolean;
  /** 40px rows instead of 52px. */
  dense?: boolean;
}

/**
 * `table.rb-table` inside a horizontal scroller. Sticky heads need the scroller
 * to be visible-overflow, so `sticky` tables skip it.
 */
export function Table(props: TableProps) {
  const [local, rest] = splitProps(props, ["sticky", "dense", "class"]);
  const table = (
    <table class={cx("rb-table", local.sticky && "rb-table--sticky", local.dense && "rb-table--dense", local.class)} {...rest} />
  );
  return local.sticky ? table : <div class="rb-table-scroll">{table}</div>;
}

export function Th(props: JSX.ThHTMLAttributes<HTMLTableCellElement> & { num?: boolean }) {
  const [local, rest] = splitProps(props, ["num", "class"]);
  return <th scope="col" class={cx(local.num && "rb-num", local.class)} {...rest} />;
}

export interface TdProps extends JSX.TdHTMLAttributes<HTMLTableCellElement> {
  mono?: boolean;
  num?: boolean;
  primary?: boolean;
}

export function Td(props: TdProps) {
  const [local, rest] = splitProps(props, ["mono", "num", "primary", "class"]);
  return <td class={cx(local.mono && "rb-mono", local.num && "rb-num", local.primary && "rb-primary-cell", local.class)} {...rest} />;
}

const INTERACTIVE = "a, button, input, select, textarea, label, summary";

export interface TrProps extends JSX.HTMLAttributes<HTMLTableRowElement> {
  selected?: boolean;
  /**
   * Makes the whole row follow the first link inside it on click (the link
   * itself stays the keyboard/AT target).
   */
  linked?: boolean;
}

export function Tr(props: TrProps) {
  const [local, rest] = splitProps(props, ["selected", "linked", "class", "onClick"]);
  const onClick: JSX.EventHandler<HTMLTableRowElement, MouseEvent> = (event) => {
    if (typeof local.onClick === "function") local.onClick(event);
    if (!local.linked || event.defaultPrevented) return;
    const target = event.target as Element;
    if (target.closest(INTERACTIVE) || window.getSelection()?.toString()) return;
    event.currentTarget.querySelector<HTMLAnchorElement>("a[href]")?.click();
  };
  return (
    <tr
      class={cx(local.selected && "rb-row--selected", local.class)}
      data-href={local.linked ? "" : undefined}
      aria-selected={local.selected ? "true" : undefined}
      onClick={onClick}
      {...rest}
    />
  );
}

export function TableGroup(props: { label: JSX.Element; count?: number }) {
  return (
    <tr class="rb-table-group">
      <th colSpan={99} scope="colgroup">
        {props.label}
        <Show when={props.count != null}>
          <span class="rb-table-group-count">{props.count}</span>
        </Show>
      </th>
    </tr>
  );
}

// ─── Empty / callout ───

export interface EmptyStateProps {
  icon?: IconName;
  title: JSX.Element;
  action?: JSX.Element;
  compact?: boolean;
  children?: JSX.Element;
}

export function EmptyState(props: EmptyStateProps) {
  return (
    <div class={cx("rb-empty", props.compact && "rb-empty--compact")}>
      <Show when={props.icon}>
        {(name) => (
          <div class="rb-empty-icon" aria-hidden="true">
            <Icon name={name()} size={20} />
          </div>
        )}
      </Show>
      <div class="rb-empty-title">{props.title}</div>
      <Show when={props.children}>
        <div class="rb-empty-body">{props.children}</div>
      </Show>
      <Show when={props.action}>
        <div class="rb-empty-action">{props.action}</div>
      </Show>
    </div>
  );
}

export type CalloutTone = "info" | "warning" | "danger" | "success";

const CALLOUT_ICON: Record<CalloutTone, IconName> = {
  info: "info",
  warning: "alert",
  danger: "alert",
  success: "check-circle",
};

export function Callout(props: { tone?: CalloutTone; lead?: JSX.Element; children?: JSX.Element; class?: string }) {
  const tone = () => props.tone ?? "info";
  return (
    <div class={cx("rb-callout", `rb-callout--${tone()}`, props.class)} role="note">
      <Icon name={CALLOUT_ICON[tone()]} />
      <div>
        <Show when={props.lead}>
          <b class="rb-callout-lead">{props.lead} </b>
        </Show>
        {props.children}
      </div>
    </div>
  );
}

// ─── Code ───

export interface CopyButtonProps {
  text: string | (() => string);
  label?: string;
  size?: "sm" | "md";
  class?: string;
}

/** Copies `text`; shows a success check for 1.5s. */
export function CopyButton(props: CopyButtonProps) {
  const [copied, setCopied] = createSignal(false);
  let timer = 0;
  onCleanup(() => window.clearTimeout(timer));
  const copy = async () => {
    const text = typeof props.text === "function" ? props.text() : props.text;
    await navigator.clipboard.writeText(text);
    setCopied(true);
    window.clearTimeout(timer);
    timer = window.setTimeout(() => setCopied(false), 1500);
  };
  return (
    <IconButton
      label={copied() ? "Copied" : (props.label ?? "Copy")}
      size={props.size ?? "sm"}
      class={cx("rb-copy", copied() && "rb-copy--copied", props.class)}
      onClick={() => void copy()}
    >
      <Icon name={copied() ? "check" : "copy"} size={14} />
    </IconButton>
  );
}

export interface CodeBlockProps {
  filename?: JSX.Element;
  actions?: JSX.Element;
  /** `true` copies the children's text; a string copies that string. */
  copy?: boolean | string;
  /** Cap the height and scroll vertically (long payloads/tracebacks). */
  scroll?: boolean;
  class?: string;
  children: JSX.Element;
}

/** Mono 13/1.7 block that wraps (never scrolls sideways). */
export function CodeBlock(props: CodeBlockProps) {
  let pre: HTMLPreElement | undefined;
  const copyText = () => (typeof props.copy === "string" ? props.copy : (pre?.textContent ?? ""));
  const controls = () => (
    <>
      {props.actions}
      <Show when={props.copy}>
        <CopyButton text={copyText} />
      </Show>
    </>
  );
  return (
    <div class={cx("rb-code rb-gb", !props.filename && "rb-code--compact", props.scroll && "rb-code--scroll", props.class)}>
      <Show when={props.filename} fallback={<div class="rb-code-corner">{controls()}</div>}>
        <div class="rb-code-header">
          <span class="rb-code-filename">{props.filename}</span>
          <div class="rb-code-actions">{controls()}</div>
        </div>
      </Show>
      <pre ref={pre} class="rb-code-body">
        {props.children}
      </pre>
    </div>
  );
}

// ─── Hero ───

/** Page-top band: masked grid, two app glows and sweeping beams (admin style). */
export function Hero(props: { class?: string; children: JSX.Element }) {
  return (
    <section class={cx("rb-hero", props.class)}>
      <div class="rb-hero-pattern" aria-hidden="true" />
      <div class="rb-hero-glow" aria-hidden="true" />
      <For each={[0, 1, 2]}>{() => <i class="rb-hero-beam" aria-hidden="true" />}</For>
      <div class="rb-hero-glow rb-hero-glow--b" aria-hidden="true" />
      {props.children}
    </section>
  );
}
