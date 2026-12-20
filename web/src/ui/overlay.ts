// Overlay presence: mount/animate state, an Esc stack (topmost closes first),
// scroll lock, focus trap + restore, and `html.rb-receded` while a dimming
// overlay is open.

import { type Accessor, createEffect, createSignal, on, onCleanup } from "solid-js";
import { prefersReducedMotion } from "./util";

export type OverlayState = "open" | "closed";

interface StackEntry {
  close: () => void;
  dim: boolean;
}

const stack: StackEntry[] = [];

function syncDocument(): void {
  const root = document.documentElement;
  root.classList.toggle("rb-scroll-locked", stack.length > 0);
  const dimming = stack.some((entry) => entry.dim);
  if (dimming && !root.classList.contains("rb-receded")) {
    // Pivot the receding panel on the viewport center, in panel coordinates.
    const panel = document.querySelector<HTMLElement>(".rb-shell-panel");
    const top = panel ? panel.getBoundingClientRect().top : 0;
    root.style.setProperty("--rb-recede-origin", `${Math.round(window.innerHeight / 2 - top)}px`);
  }
  root.classList.toggle("rb-receded", dimming);
}

function onEscape(event: KeyboardEvent): void {
  if (event.key !== "Escape" || stack.length === 0) return;
  event.preventDefault();
  stack[stack.length - 1].close();
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** Focuses `[data-autofocus]` or the first focusable inside `root`. */
export function focusFirst(root: HTMLElement): void {
  const target = root.querySelector<HTMLElement>("[data-autofocus]") ?? root.querySelector<HTMLElement>(FOCUSABLE) ?? root;
  target.focus({ preventScroll: true });
}

/** Keeps Tab focus cycling inside `root`. */
export function trapTab(event: KeyboardEvent, root: HTMLElement): void {
  if (event.key !== "Tab") return;
  const items = [...root.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.offsetParent !== null);
  if (items.length === 0) {
    event.preventDefault();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

export interface OverlayOptions {
  open: Accessor<boolean>;
  onClose: () => void;
  /** Exit animation length in ms (modal 220, sheet 400). */
  duration: number;
  /** Recede the shell panel while open. */
  dim?: boolean;
  /** Element to focus on open (after mount). */
  panel?: Accessor<HTMLElement | undefined>;
}

export interface Overlay {
  /** Keep the DOM mounted (true during the exit animation). */
  mounted: Accessor<boolean>;
  /** Drives `data-state` for CSS transitions. */
  state: Accessor<OverlayState>;
}

export function createOverlay(options: OverlayOptions): Overlay {
  const [mounted, setMounted] = createSignal(false);
  const [state, setState] = createSignal<OverlayState>("closed");
  let entry: StackEntry | null = null;
  let restore: HTMLElement | null = null;
  let timer = 0;

  const release = () => {
    if (!entry) return;
    const index = stack.indexOf(entry);
    if (index !== -1) stack.splice(index, 1);
    entry = null;
    if (stack.length === 0) document.removeEventListener("keydown", onEscape);
    syncDocument();
  };

  createEffect(
    on(options.open, (open) => {
      window.clearTimeout(timer);
      if (open) {
        restore = document.activeElement instanceof HTMLElement ? document.activeElement : null;
        setMounted(true);
        if (!entry) {
          entry = { close: () => options.onClose(), dim: options.dim ?? false };
          if (stack.length === 0) document.addEventListener("keydown", onEscape);
          stack.push(entry);
          syncDocument();
        }
        // Two frames: mount with data-state=closed, then flip to animate in.
        requestAnimationFrame(() =>
          requestAnimationFrame(() => {
            setState("open");
            const panel = options.panel?.();
            if (panel) focusFirst(panel);
          }),
        );
      } else if (mounted()) {
        setState("closed");
        release();
        restore?.focus({ preventScroll: true });
        restore = null;
        timer = window.setTimeout(() => setMounted(false), prefersReducedMotion() ? 0 : options.duration);
      }
    }),
  );

  onCleanup(() => {
    window.clearTimeout(timer);
    release();
  });

  return { mounted, state };
}
