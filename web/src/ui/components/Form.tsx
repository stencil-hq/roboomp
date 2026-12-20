import { createSignal, For, type JSX, Show, splitProps } from "solid-js";
import { createSlidingIndicator, cx } from "../util";

// ─── Text inputs ───

export interface InputProps extends Omit<JSX.InputHTMLAttributes<HTMLInputElement>, "prefix"> {
  prefix?: JSX.Element;
  suffix?: JSX.Element;
  /** Keycap hint shown at the right edge (e.g. "/"). */
  kbd?: string;
  error?: boolean;
  size?: "sm" | "md";
}

/** Bare `input.rb-input`, or a decorated `.rb-input-wrap` when it has affixes. */
export function Input(props: InputProps) {
  const [local, rest] = splitProps(props, ["prefix", "suffix", "kbd", "error", "size", "class"]);
  const decorated = () => local.prefix != null || local.suffix != null || local.kbd != null;
  return (
    <Show
      when={decorated()}
      fallback={
        <input
          class={cx("rb-input", local.size === "sm" && "rb-input--sm", local.error && "rb-input--error", local.class)}
          aria-invalid={local.error ? "true" : undefined}
          {...rest}
        />
      }
    >
      <div class={cx("rb-input-wrap", local.size === "sm" && "rb-input-wrap--sm", local.error && "rb-input-wrap--error", local.class)}>
        <Show when={local.prefix != null}>
          <span class="rb-input-affix">{local.prefix}</span>
        </Show>
        <input class="rb-input" aria-invalid={local.error ? "true" : undefined} {...rest} />
        <Show when={local.suffix != null}>
          <span class="rb-input-affix">{local.suffix}</span>
        </Show>
        <Show when={local.kbd}>
          <Kbd>{local.kbd}</Kbd>
        </Show>
      </div>
    </Show>
  );
}

export interface TextareaProps extends JSX.TextareaHTMLAttributes<HTMLTextAreaElement> {
  error?: boolean;
}

export function Textarea(props: TextareaProps) {
  const [local, rest] = splitProps(props, ["error", "class"]);
  return <textarea class={cx("rb-input", local.error && "rb-input--error", local.class)} {...rest} />;
}

export interface SelectOption {
  value: string;
  label: string;
}

export interface SelectProps extends Omit<JSX.SelectHTMLAttributes<HTMLSelectElement>, "onChange"> {
  options: SelectOption[];
  value: string;
  onChange: (value: string) => void;
  error?: boolean;
  size?: "sm" | "md";
}

/** Native select with the tertiary chevron. */
export function Select(props: SelectProps) {
  const [local, rest] = splitProps(props, ["options", "value", "onChange", "error", "size", "class"]);
  return (
    <select
      class={cx("rb-select", local.size === "sm" && "rb-select--sm", local.error && "rb-select--error", local.class)}
      value={local.value}
      onChange={(event) => local.onChange(event.currentTarget.value)}
      {...rest}
    >
      <For each={local.options}>
        {(option) => (
          <option value={option.value} selected={option.value === local.value}>
            {option.label}
          </option>
        )}
      </For>
    </select>
  );
}

export interface FieldProps {
  label: JSX.Element;
  /** Id of the control the label names. */
  for?: string;
  helper?: JSX.Element;
  error?: JSX.Element;
  class?: string;
  children: JSX.Element;
}

/** Label over control over helper (or error) text. */
export function Field(props: FieldProps) {
  return (
    <div class={cx("rb-field", props.class)}>
      <label class="rb-label" for={props.for}>
        {props.label}
      </label>
      {props.children}
      <Show
        when={props.error}
        fallback={
          <Show when={props.helper}>
            <span class="rb-helper">{props.helper}</span>
          </Show>
        }
      >
        <span class="rb-helper rb-helper--error" role="alert">
          {props.error}
        </span>
      </Show>
    </div>
  );
}

export function Kbd(props: { children: JSX.Element }) {
  return <kbd class="rb-kbd">{props.children}</kbd>;
}

// ─── Switch ───

export interface SwitchProps extends Omit<JSX.ButtonHTMLAttributes<HTMLButtonElement>, "onChange"> {
  checked: boolean;
  onChange: (checked: boolean) => void;
  /** Visible label rendered beside the switch (also its accessible name). */
  label?: JSX.Element;
}

/** Immediate-apply toggle (`role="switch"`). */
export function Switch(props: SwitchProps) {
  const [local, rest] = splitProps(props, ["checked", "onChange", "label", "class"]);
  const button = (
    <button
      type="button"
      role="switch"
      class={cx("rb-switch", local.class)}
      aria-checked={local.checked}
      onClick={() => local.onChange(!local.checked)}
      {...rest}
    >
      <span class="rb-switch-thumb" />
    </button>
  );
  return (
    <Show when={local.label} fallback={button}>
      <label class="rb-switch-row">
        {button}
        <span>{local.label}</span>
      </label>
    </Show>
  );
}

// ─── Segmented control ───

export interface SegmentItem<T extends string> {
  id: T;
  label: JSX.Element;
  count?: number | null;
  icon?: JSX.Element;
}

export interface SegmentedControlProps<T extends string> {
  items: SegmentItem<T>[];
  value: T;
  onChange: (value: T) => void;
  size?: "sm" | "md";
  class?: string;
  "aria-label"?: string;
}

function moveSelection<T extends string>(items: SegmentItem<T>[], current: T, key: string): T | null {
  const index = items.findIndex((item) => item.id === current);
  if (key === "ArrowRight" || key === "ArrowDown") return items[(index + 1) % items.length].id;
  if (key === "ArrowLeft" || key === "ArrowUp") return items[(index - 1 + items.length) % items.length].id;
  if (key === "Home") return items[0].id;
  if (key === "End") return items[items.length - 1].id;
  return null;
}

/** Radio group with a measured sliding thumb. Arrows/Home/End move and select. */
export function SegmentedControl<T extends string>(props: SegmentedControlProps<T>) {
  const [root, setRoot] = createSignal<HTMLDivElement>();
  const box = createSlidingIndicator(root, ".rb-seg-option[aria-checked='true']", () => [props.value, props.items.length]);
  const onKeyDown = (event: KeyboardEvent) => {
    const next = moveSelection(props.items, props.value, event.key);
    if (next === null) return;
    event.preventDefault();
    props.onChange(next);
    queueMicrotask(() => root()?.querySelector<HTMLElement>("[aria-checked='true']")?.focus());
  };
  return (
    <div
      ref={setRoot}
      class={cx("rb-seg", props.size === "sm" && "rb-seg--sm", props.class)}
      role="radiogroup"
      aria-label={props["aria-label"]}
      onKeyDown={onKeyDown}
    >
      <Show when={box()}>
        {(b) => <span class="rb-seg-thumb" style={{ "--rb-ind-x": `${b().x}px`, "--rb-ind-w": `${b().w}px` }} />}
      </Show>
      <For each={props.items}>
        {(item) => (
          <button
            type="button"
            role="radio"
            class="rb-seg-option"
            aria-checked={item.id === props.value}
            tabIndex={item.id === props.value ? 0 : -1}
            onClick={() => props.onChange(item.id)}
          >
            {item.icon}
            {item.label}
            <Show when={item.count != null}>
              <span class="rb-seg-count">{item.count}</span>
            </Show>
          </button>
        )}
      </For>
    </div>
  );
}

// ─── Tabs ───

export interface TabItem<T extends string> {
  id: T;
  label: JSX.Element;
  count?: number | null;
}

export interface TabsProps<T extends string> {
  items: TabItem<T>[];
  value: T;
  onChange: (value: T) => void;
  class?: string;
  "aria-label"?: string;
  /** Id prefix linking tabs to panels: tab `${idPrefix}-tab-${id}`, panel `${idPrefix}-panel-${id}`. */
  idPrefix?: string;
}

/**
 * Tab rail with a measured, sliding app-gradient underline. Put it inside a
 * `.rb-sticky-bar` on resource pages; give the panel `role="tabpanel"` and
 * `id={`${idPrefix}-panel-${value}`}`.
 */
export function Tabs<T extends string>(props: TabsProps<T>) {
  const [root, setRoot] = createSignal<HTMLDivElement>();
  const box = createSlidingIndicator(root, ".rb-tab[aria-selected='true']", () => [props.value, props.items.length]);
  const prefix = () => props.idPrefix ?? "rb-tabs";
  const onKeyDown = (event: KeyboardEvent) => {
    const next = moveSelection(props.items, props.value, event.key);
    if (next === null) return;
    event.preventDefault();
    props.onChange(next);
    queueMicrotask(() => root()?.querySelector<HTMLElement>("[aria-selected='true']")?.focus());
  };
  return (
    <div ref={setRoot} class={cx("rb-tabs", props.class)} role="tablist" aria-label={props["aria-label"]} onKeyDown={onKeyDown}>
      <For each={props.items}>
        {(item) => (
          <button
            type="button"
            role="tab"
            class="rb-tab"
            id={`${prefix()}-tab-${item.id}`}
            aria-controls={`${prefix()}-panel-${item.id}`}
            aria-selected={item.id === props.value}
            tabIndex={item.id === props.value ? 0 : -1}
            onClick={() => props.onChange(item.id)}
          >
            {item.label}
            <Show when={item.count != null}>
              <span class="rb-tab-count">{item.count}</span>
            </Show>
          </button>
        )}
      </For>
      <Show when={box()}>
        {(b) => <span class="rb-tabs-indicator" style={{ "--rb-ind-x": `${b().x}px`, "--rb-ind-w": `${b().w}px` }} />}
      </Show>
    </div>
  );
}
