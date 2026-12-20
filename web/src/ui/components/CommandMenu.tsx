import { createEffect, createMemo, createSignal, createUniqueId, For, type JSX, on, Show, splitProps } from "solid-js";
import { Portal } from "solid-js/web";
import { type FuzzyMatch, fuzzyMatch, highlightSegments } from "../fuzzy";
import { createOverlay } from "../overlay";
import { cx, isMacPlatform } from "../util";
import { Kbd } from "./Form";
import { Icon, type IconName } from "./Icon";

export interface CommandItem {
  id: string;
  label: string;
  sub?: string;
  icon?: IconName;
  /** Right-aligned mono hint (e.g. a shortcut or a state). */
  hint?: JSX.Element;
  /** Extra text matched by the fuzzy filter but not shown. */
  keywords?: string;
  onSelect: () => void;
}

export interface CommandGroup {
  label: string;
  items: CommandItem[];
  /** `false` for server-filtered groups (shown as-is). Default true. */
  filter?: boolean;
  /** Cap on rendered items after filtering. */
  limit?: number;
}

export interface CommandMenuProps {
  open: boolean;
  onClose: () => void;
  query: string;
  onQueryChange: (query: string) => void;
  groups: CommandGroup[];
  loading?: boolean;
  placeholder?: string;
  /** Chip at the left of the input row. */
  context?: JSX.Element;
  emptyText?: JSX.Element;
}

interface Row {
  item: CommandItem;
  match: FuzzyMatch | null;
  domId: string;
}

/**
 * ⌘K palette: fuzzy-filters items client-side (best match first per group),
 * Arrow/Home/End move, Enter runs `onSelect` then closes.
 */
export function CommandMenu(props: CommandMenuProps) {
  const [panel, setPanel] = createSignal<HTMLDivElement>();
  const overlay = createOverlay({ open: () => props.open, onClose: () => props.onClose(), duration: 220, dim: true, panel });
  const [active, setActive] = createSignal(0);
  const listId = createUniqueId();
  let list: HTMLDivElement | undefined;

  const groups = createMemo(() => {
    const query = props.query.trim();
    let n = 0;
    const out: { label: string; rows: Row[] }[] = [];
    for (const group of props.groups) {
      let rows: Row[] = [];
      if (group.filter === false || !query) {
        rows = group.items.map((item) => ({ item, match: null, domId: "" }));
      } else {
        for (const item of group.items) {
          const label = fuzzyMatch(query, item.label);
          const extra = label ? null : fuzzyMatch(query, `${item.sub ?? ""} ${item.keywords ?? ""}`);
          const best = label ?? (extra ? { score: extra.score - 50, positions: [] } : null);
          if (best) rows.push({ item, match: best, domId: "" });
        }
        rows.sort((a, b) => (b.match?.score ?? 0) - (a.match?.score ?? 0));
      }
      if (group.limit) rows = rows.slice(0, group.limit);
      if (rows.length === 0) continue;
      for (const row of rows) row.domId = `${listId}-${n++}`;
      out.push({ label: group.label, rows });
    }
    return out;
  });

  const flat = createMemo(() => groups().flatMap((group) => group.rows));

  createEffect(on(() => [props.query, props.groups], () => setActive(0)));
  createEffect(
    on(active, (index) => {
      const row = flat()[index];
      if (row) list?.querySelector(`#${CSS.escape(row.domId)}`)?.scrollIntoView({ block: "nearest" });
    }),
  );

  const run = (row: Row | undefined) => {
    if (!row) return;
    props.onClose();
    row.item.onSelect();
  };

  const onKeyDown = (event: KeyboardEvent) => {
    const count = flat().length;
    if (event.key === "ArrowDown" || (event.key === "n" && event.ctrlKey)) {
      event.preventDefault();
      if (count) setActive((active() + 1) % count);
    } else if (event.key === "ArrowUp" || (event.key === "p" && event.ctrlKey)) {
      event.preventDefault();
      if (count) setActive((active() - 1 + count) % count);
    } else if (event.key === "Home" && event.ctrlKey) {
      setActive(0);
    } else if (event.key === "End" && event.ctrlKey) {
      setActive(Math.max(0, count - 1));
    } else if (event.key === "Enter") {
      event.preventDefault();
      run(flat()[active()]);
    } else if (event.key === "Tab") {
      event.preventDefault();
    }
  };

  return (
    <Show when={overlay.mounted()}>
      <Portal>
        <div class="rb-scrim" data-state={overlay.state()} onClick={() => props.onClose()} aria-hidden="true" />
        <div
          ref={setPanel}
          class="rb-cmdk"
          role="dialog"
          aria-modal="true"
          aria-label="Command menu"
          data-state={overlay.state()}
          data-loading={props.loading ? "" : undefined}
          onKeyDown={onKeyDown}
        >
          <div class="rb-cmdk-top">
            <Icon name="search" />
            <Show when={props.context}>
              <span class="rb-cmdk-context">{props.context}</span>
            </Show>
            <input
              class="rb-cmdk-input"
              data-autofocus
              role="combobox"
              aria-expanded="true"
              aria-controls={listId}
              aria-activedescendant={flat()[active()]?.domId}
              aria-autocomplete="list"
              autocomplete="off"
              spellcheck={false}
              placeholder={props.placeholder ?? "Search or jump to…"}
              value={props.query}
              onInput={(event) => props.onQueryChange(event.currentTarget.value)}
            />
          </div>
          <div class="rb-cmdk-list" id={listId} role="listbox" ref={list}>
            <Show when={flat().length > 0} fallback={<div class="rb-cmdk-empty">{props.emptyText ?? "No results"}</div>}>
              <For each={groups()}>
                {(group) => (
                  <div role="group" aria-label={group.label}>
                    <div class="rb-cmdk-group-label" aria-hidden="true">
                      {group.label}
                    </div>
                    <For each={group.rows}>
                      {(row) => <CommandRow row={row} active={flat()[active()] === row} onHover={() => setActive(flat().indexOf(row))} onRun={() => run(row)} />}
                    </For>
                  </div>
                )}
              </For>
            </Show>
          </div>
          <div class="rb-cmdk-foot" aria-hidden="true">
            <span>
              <Kbd>↑</Kbd>
              <Kbd>↓</Kbd>
              to navigate
            </span>
            <span>
              <Kbd>↵</Kbd>
              to select
            </span>
            <span class="rb-cmdk-foot-end">
              <Kbd>esc</Kbd>
              to close
            </span>
          </div>
        </div>
      </Portal>
    </Show>
  );
}

function CommandRow(props: { row: Row; active: boolean; onHover: () => void; onRun: () => void }) {
  const segments = () => highlightSegments(props.row.item.label, props.row.match?.positions ?? []);
  return (
    <div
      id={props.row.domId}
      class="rb-cmdk-item"
      role="option"
      aria-selected={props.active}
      onPointerMove={() => !props.active && props.onHover()}
      onClick={() => props.onRun()}
    >
      <span class="rb-cmdk-icon" aria-hidden="true">
        <Icon name={props.row.item.icon ?? "arrow-right"} size={14} />
      </span>
      <span class="rb-cmdk-label">
        <For each={segments()}>{(seg) => (seg.mark ? <mark>{seg.text}</mark> : seg.text)}</For>
        <Show when={props.row.item.sub}>
          <span class="rb-cmdk-sub">{props.row.item.sub}</span>
        </Show>
      </span>
      <Show when={props.row.item.hint}>
        <span class="rb-cmdk-hint">{props.row.item.hint}</span>
      </Show>
    </div>
  );
}

export interface SearchTriggerProps extends JSX.ButtonHTMLAttributes<HTMLButtonElement> {
  placeholder?: string;
}

/** Topbar field that opens the CommandMenu; shows ⌘ K (Ctrl K off Mac). */
export function SearchTrigger(props: SearchTriggerProps) {
  const [local, rest] = splitProps(props, ["placeholder", "class"]);
  return (
    <button type="button" class={cx("rb-search-trigger", local.class)} aria-haspopup="dialog" aria-label={local.placeholder ?? "Search"} {...rest}>
      <Icon name="search" size={14} />
      <span class="rb-search-trigger-label">{local.placeholder ?? "Search…"}</span>
      <span class="rb-search-trigger-keys" aria-hidden="true">
        <Kbd>{isMacPlatform() ? "⌘" : "Ctrl"}</Kbd>
        <Kbd>K</Kbd>
      </span>
    </button>
  );
}
