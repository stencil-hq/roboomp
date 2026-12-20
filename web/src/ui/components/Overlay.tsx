import { createEffect, createSignal, createUniqueId, type JSX, onCleanup, Show, splitProps } from "solid-js";
import { Portal } from "solid-js/web";
import { createOverlay, focusFirst, trapTab } from "../overlay";
import { cx } from "../util";
import { IconButton } from "./Button";
import { Icon, type IconName } from "./Icon";

// ─── Modal ───

export interface ModalProps {
  open: boolean;
  onClose: () => void;
  title: JSX.Element;
  /** `.rb-micro` line above the title. */
  eyebrow?: JSX.Element;
  /** Footer buttons, right-aligned (lead action last). */
  actions?: JSX.Element;
  /** `lg` widens to 820px for tables/previews. */
  size?: "md" | "lg";
  class?: string;
  children: JSX.Element;
}

/** Centered glass dialog; recedes the shell panel; Esc/scrim close; focus trapped. */
export function Modal(props: ModalProps) {
  const [panel, setPanel] = createSignal<HTMLDivElement>();
  const overlay = createOverlay({ open: () => props.open, onClose: () => props.onClose(), duration: 220, dim: true, panel });
  const titleId = createUniqueId();
  return (
    <Show when={overlay.mounted()}>
      <Portal>
        <div class="rb-scrim" data-state={overlay.state()} onClick={() => props.onClose()} aria-hidden="true" />
        <div
          ref={setPanel}
          class={cx("rb-modal", props.size === "lg" && "rb-modal--lg", props.class)}
          data-state={overlay.state()}
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          tabIndex={-1}
          onKeyDown={(event) => trapTab(event, event.currentTarget)}
        >
          <div class="rb-modal-head">
            <div class="rb-modal-heading">
              <Show when={props.eyebrow}>
                <span class="rb-micro">{props.eyebrow}</span>
              </Show>
              <h2 class="rb-modal-title" id={titleId}>
                {props.title}
              </h2>
            </div>
            <IconButton label="Close" size="sm" class="rb-overlay-close" onClick={() => props.onClose()}>
              <Icon name="x" />
            </IconButton>
          </div>
          <div class="rb-modal-body">{props.children}</div>
          <Show when={props.actions}>
            <div class="rb-modal-actions">{props.actions}</div>
          </Show>
        </div>
      </Portal>
    </Show>
  );
}

// ─── Sheet ───

export interface SheetProps {
  open: boolean;
  onClose: () => void;
  title?: JSX.Element;
  /** Width in px (default 460). */
  width?: number;
  class?: string;
  children: JSX.Element;
}

/** Right-edge glass sheet sliding in over a lighter scrim. */
export function Sheet(props: SheetProps) {
  const [panel, setPanel] = createSignal<HTMLElement>();
  const overlay = createOverlay({ open: () => props.open, onClose: () => props.onClose(), duration: 400, dim: true, panel });
  const titleId = createUniqueId();
  return (
    <Show when={overlay.mounted()}>
      <Portal>
        <div class="rb-scrim rb-scrim--sheet" data-state={overlay.state()} onClick={() => props.onClose()} aria-hidden="true" />
        <aside
          ref={setPanel}
          class={cx("rb-sheet", props.class)}
          data-state={overlay.state()}
          role="dialog"
          aria-modal="true"
          aria-labelledby={props.title ? titleId : undefined}
          style={{ "--rb-sheet-w": `${props.width ?? 460}px` }}
          tabIndex={-1}
          onKeyDown={(event) => trapTab(event, event.currentTarget)}
        >
          <div class="rb-sheet-head">
            <h2 class="rb-sheet-title" id={titleId}>
              {props.title}
            </h2>
            <IconButton label="Close" size="sm" class="rb-overlay-close" onClick={() => props.onClose()}>
              <Icon name="x" />
            </IconButton>
          </div>
          <div class="rb-sheet-body">{props.children}</div>
        </aside>
      </Portal>
    </Show>
  );
}

// ─── Popover ───

export interface PopoverProps {
  open: boolean;
  onClose: () => void;
  anchor: HTMLElement | undefined;
  placement?: "bottom-start" | "bottom-end";
  label?: string;
  class?: string;
  children: JSX.Element;
}

const MENU_ITEMS = "[role^='menuitem']:not(:disabled)";

/**
 * Glass menu hanging 8px under `anchor`. Closes on outside pointerdown, Esc
 * (capture: a Modal underneath stays open) and Tab; arrows/Home/End move focus.
 * The anchor owns `aria-haspopup="menu"` / `aria-expanded`.
 */
export function Popover(props: PopoverProps) {
  const [panel, setPanel] = createSignal<HTMLDivElement>();
  const [pos, setPos] = createSignal({ x: 0, y: 0 });

  const place = () => {
    const anchor = props.anchor;
    const el = panel();
    if (!anchor || !el) return;
    const rect = anchor.getBoundingClientRect();
    const width = el.offsetWidth;
    const raw = props.placement === "bottom-end" ? rect.right - width : rect.left;
    setPos({ x: Math.max(8, Math.min(raw, window.innerWidth - width - 8)), y: rect.bottom + 8 });
  };

  createEffect(() => {
    if (!props.open) return;
    const el = panel();
    if (!el) return;
    place();
    focusFirst(el);
    const anchor = props.anchor;
    const onPointer = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!el.contains(target) && !anchor?.contains(target)) props.onClose();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopImmediatePropagation();
        props.onClose();
        anchor?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointer, true);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    onCleanup(() => {
      document.removeEventListener("pointerdown", onPointer, true);
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    });
  });

  const onKeyDown = (event: KeyboardEvent) => {
    const el = panel();
    if (!el) return;
    if (event.key === "Tab") {
      props.onClose();
      return;
    }
    const items = [...el.querySelectorAll<HTMLElement>(MENU_ITEMS)];
    if (items.length === 0) return;
    const index = items.indexOf(document.activeElement as HTMLElement);
    let next = -1;
    if (event.key === "ArrowDown") next = (index + 1) % items.length;
    else if (event.key === "ArrowUp") next = (index - 1 + items.length) % items.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = items.length - 1;
    if (next === -1) return;
    event.preventDefault();
    items[next].focus();
  };

  return (
    <Show when={props.open}>
      <Portal>
        <div
          ref={setPanel}
          class={cx("rb-popover", props.class)}
          role="menu"
          aria-label={props.label}
          data-placement={props.placement ?? "bottom-start"}
          style={{ "--rb-pop-x": `${pos().x}px`, "--rb-pop-y": `${pos().y}px` }}
          onKeyDown={onKeyDown}
        >
          {props.children}
        </div>
      </Portal>
    </Show>
  );
}

export interface MenuItemProps extends Omit<JSX.ButtonHTMLAttributes<HTMLButtonElement>, "onSelect"> {
  icon?: IconName;
  label: JSX.Element;
  sub?: JSX.Element;
  hint?: JSX.Element;
  danger?: boolean;
  onSelect: () => void;
}

export function MenuItem(props: MenuItemProps) {
  const [local, rest] = splitProps(props, ["icon", "label", "sub", "hint", "danger", "onSelect", "class"]);
  return (
    <button
      type="button"
      role="menuitem"
      class={cx("rb-menu-item", local.danger && "rb-menu-item--danger", local.class)}
      onClick={() => local.onSelect()}
      {...rest}
    >
      <Show when={local.icon}>
        {(name) => (
          <span class="rb-menu-item-icon">
            <Icon name={name()} />
          </span>
        )}
      </Show>
      <span class="rb-menu-item-main">
        <span>{local.label}</span>
        <Show when={local.sub}>
          <span class="rb-menu-item-sub">{local.sub}</span>
        </Show>
      </span>
      {local.hint}
    </button>
  );
}
