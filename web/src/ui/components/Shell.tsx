import { createContext, createSignal, type JSX, onCleanup, onMount, Show, splitProps, useContext } from "solid-js";
import { cx, installSpotlight } from "../util";
import { Icon } from "./Icon";

interface ShellNav {
  open: () => boolean;
  setOpen: (open: boolean) => void;
}

const ShellContext = createContext<ShellNav>();

/** Drawer state of the nearest Shell (≤900px). `setOpen(false)` after navigating. */
export function useShellNav(): ShellNav {
  const ctx = useContext(ShellContext);
  if (!ctx) throw new Error("useShellNav: no <Shell> above");
  return ctx;
}

export interface ShellProps {
  topbar: JSX.Element;
  sidebar: JSX.Element;
  children: JSX.Element;
}

/**
 * The inverted-L chassis: fixed frosted topbar, fixed sidebar (a glass drawer
 * at ≤900px) and one inset panel in document flow. Renders the ambient glow,
 * the `#rb-app-gradient` defs for gradient icon strokes and starts the spotlight.
 */
export function Shell(props: ShellProps) {
  const [open, setOpen] = createSignal(false);
  const [scrolled, setScrolled] = createSignal(false);
  onMount(() => {
    installSpotlight();
    const onScroll = () => setScrolled(window.scrollY > 4);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && open()) setOpen(false);
    };
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    document.addEventListener("keydown", onKey);
    onCleanup(() => {
      window.removeEventListener("scroll", onScroll);
      document.removeEventListener("keydown", onKey);
    });
  });
  return (
    <ShellContext.Provider value={{ open, setOpen }}>
      <div class="rb-shell" data-nav-open={open() ? "" : undefined}>
        <svg class="rb-shell-defs" aria-hidden="true">
          <defs>
            <linearGradient id="rb-app-gradient" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="24" y2="24">
              <stop offset="0" class="rb-stop-a" />
              <stop offset="1" class="rb-stop-b" />
            </linearGradient>
          </defs>
        </svg>
        <div class="rb-ambient" aria-hidden="true" />
        <header class="rb-shell-topbar" data-scrolled={scrolled() ? "" : undefined}>
          {props.topbar}
        </header>
        <div class="rb-shell-scrim" aria-hidden="true" onClick={() => setOpen(false)} />
        <nav class="rb-shell-sidebar" id="rb-shell-sidebar" aria-label="Primary">
          {props.sidebar}
        </nav>
        <main class="rb-shell-panel" id="rb-main">
          {props.children}
        </main>
      </div>
    </ShellContext.Provider>
  );
}

/** Hamburger shown only at drawer widths; render it first in the topbar. */
export function ShellMenuButton(props: { label?: string }) {
  const nav = useShellNav();
  return (
    <button
      type="button"
      class="rb-shell-menu"
      aria-label={props.label ?? "Navigation"}
      aria-controls="rb-shell-sidebar"
      aria-expanded={nav.open()}
      onClick={() => nav.setOpen(!nav.open())}
    >
      <Icon name={nav.open() ? "x" : "menu"} />
    </button>
  );
}

export function TopbarSlash() {
  return (
    <span class="rb-topbar-slash" aria-hidden="true">
      /
    </span>
  );
}

export function NavGroup(props: { children: JSX.Element; label?: string }) {
  return (
    <div class="rb-nav-group" role="group" aria-label={props.label}>
      {props.children}
    </div>
  );
}

export function NavHeading(props: { children: JSX.Element; action?: JSX.Element }) {
  return (
    <div class="rb-nav-heading">
      <span>{props.children}</span>
      <Show when={props.action}>
        <span class="rb-nav-action">{props.action}</span>
      </Show>
    </div>
  );
}

export interface NavRowProps extends JSX.AnchorHTMLAttributes<HTMLAnchorElement> {
  href: string;
  active?: boolean;
  icon?: JSX.Element;
  count?: number | string | null;
  /** Render the label in mono (repo names, ids). */
  mono?: boolean;
}

/** 32px nav link: icon, label, mono count; `active` sets `aria-current="page"`. */
export function NavRow(props: NavRowProps) {
  const [local, rest] = splitProps(props, ["active", "icon", "count", "mono", "children", "class"]);
  return (
    <a class={cx("rb-nav-row", local.class)} aria-current={local.active ? "page" : undefined} {...rest}>
      <span class="rb-nav-icon">{local.icon}</span>
      <span class={cx("rb-nav-label", local.mono && "rb-nav-label--mono")}>{local.children}</span>
      <Show when={local.count != null && local.count !== 0}>
        <span class="rb-nav-count">{local.count}</span>
      </Show>
    </a>
  );
}

export function SidebarCard(props: { title?: JSX.Element; icon?: JSX.Element; children: JSX.Element }) {
  return (
    <div class="rb-sidebar-card rb-gb">
      <Show when={props.title}>
        <div class="rb-sidebar-card-title">
          {props.icon}
          {props.title}
        </div>
      </Show>
      {props.children}
    </div>
  );
}
