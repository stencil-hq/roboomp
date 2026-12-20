// Small DOM/behavior helpers shared by the design-system components.

import { type Accessor, createEffect, createSignal, on, onCleanup, onMount } from "solid-js";

/** Joins truthy class names. */
export function cx(...parts: (string | false | null | undefined)[]): string {
  let out = "";
  for (const part of parts) {
    if (part) out = out ? `${out} ${part}` : part;
  }
  return out;
}

export function prefersReducedMotion(): boolean {
  return typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export function isMacPlatform(): boolean {
  return typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
}

/**
 * Binds a document hotkey for the owner's lifetime. Combos: `mod+k` (⌘ on Mac,
 * Ctrl elsewhere), `shift+?`, or a bare key like `/` (ignored while typing).
 */
export function onHotkey(combo: string, handler: (event: KeyboardEvent) => void): void {
  const parts = combo.toLowerCase().split("+");
  const key = parts[parts.length - 1];
  const mod = parts.includes("mod");
  const shift = parts.includes("shift");
  const listener = (event: KeyboardEvent) => {
    if (event.key.toLowerCase() !== key) return;
    const modDown = isMacPlatform() ? event.metaKey : event.ctrlKey;
    if (mod !== modDown || (shift && !event.shiftKey)) return;
    if (!mod && isTypingTarget(event.target)) return;
    event.preventDefault();
    handler(event);
  };
  onMount(() => document.addEventListener("keydown", listener));
  onCleanup(() => document.removeEventListener("keydown", listener));
}

/**
 * Measures the selected child of `container` (matched by `selector`) and
 * exposes its offset/width so a sliding thumb or underline can follow it.
 * Re-measures on selection change and on resize.
 */
export function createSlidingIndicator(
  container: Accessor<HTMLElement | undefined>,
  selector: string,
  track: Accessor<unknown>,
): Accessor<{ x: number; w: number } | null> {
  const [box, setBox] = createSignal<{ x: number; w: number } | null>(null);
  const measure = () => {
    const root = container();
    const el = root?.querySelector<HTMLElement>(selector);
    if (!root || !el) {
      setBox(null);
      return;
    }
    setBox({ x: el.offsetLeft, w: el.offsetWidth });
  };
  createEffect(on(track, () => queueMicrotask(measure)));
  onMount(() => {
    const root = container();
    if (!root || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(root);
    // Fonts swap in after first paint and change label widths.
    void document.fonts?.ready.then(measure);
    onCleanup(() => observer.disconnect());
  });
  return box;
}

/** Tracks an element's content width (for SVG charts drawn in pixel space). */
export function createWidth(el: Accessor<HTMLElement | undefined>): Accessor<number> {
  const [width, setWidth] = createSignal(0);
  onMount(() => {
    const node = el();
    if (!node) return;
    setWidth(node.clientWidth);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => setWidth(entries[0]?.contentRect.width ?? node.clientWidth));
    observer.observe(node);
    onCleanup(() => observer.disconnect());
  });
  return width;
}

// ─── Pointer spotlight ───

const SPOT_SELECTOR = ".rb-gb, .rb-spot";
let spotInstalled = false;
let lit: HTMLElement[] = [];
let pending: PointerEvent | null = null;
let frame = 0;

function paintSpot(): void {
  frame = 0;
  const event = pending;
  pending = null;
  if (!event) return;
  const chain: HTMLElement[] = [];
  let node = event.target instanceof Element ? event.target.closest<HTMLElement>(SPOT_SELECTOR) : null;
  while (node) {
    chain.push(node);
    node = node.parentElement?.closest<HTMLElement>(SPOT_SELECTOR) ?? null;
  }
  for (const host of lit) {
    if (!chain.includes(host)) {
      host.style.removeProperty("--rb-mx");
      host.style.removeProperty("--rb-my");
    }
  }
  for (const host of chain) {
    const rect = host.getBoundingClientRect();
    host.style.setProperty("--rb-mx", `${Math.round(event.clientX - rect.left)}px`);
    host.style.setProperty("--rb-my", `${Math.round(event.clientY - rect.top)}px`);
  }
  lit = chain;
}

/** Starts the pointer spotlight that lights `.rb-gb` hairlines and `.rb-spot` glows. Idempotent. */
export function installSpotlight(): void {
  if (spotInstalled || typeof document === "undefined" || prefersReducedMotion()) return;
  spotInstalled = true;
  document.addEventListener(
    "pointermove",
    (event) => {
      pending = event;
      if (!frame) frame = requestAnimationFrame(paintSpot);
    },
    { passive: true },
  );
  document.documentElement.addEventListener("pointerleave", () => {
    for (const host of lit) {
      host.style.removeProperty("--rb-mx");
      host.style.removeProperty("--rb-my");
    }
    lit = [];
  });
}
