import { type Accessor, createSignal, For, onCleanup, type Setter, Show } from "solid-js";
import { Button, IconButton } from "./Button";
import { Icon, type IconName } from "./Icon";

export type ToastTone = "neutral" | "success" | "warning" | "danger" | "live";

export interface ToastOptions {
  description?: string;
  tone?: ToastTone;
  icon?: IconName;
  /** ms before auto-dismiss; 0 keeps it until dismissed. Default 5000. */
  duration?: number;
  action?: { label: string; onClick: () => void };
  /** Reuse an id to replace a toast in place (dedupes repeated errors). */
  id?: string;
}

interface ToastRecord {
  id: string;
  message: string;
  options: ToastOptions;
  open: Accessor<boolean>;
  setOpen: Setter<boolean>;
  height: Accessor<number>;
  setHeight: Setter<number>;
}

const TONE_ICON: Record<ToastTone, IconName> = {
  neutral: "info",
  success: "check",
  warning: "alert",
  danger: "alert",
  live: "radio",
};

const MAX_VISIBLE = 3;
const [toasts, setToasts] = createSignal<ToastRecord[]>([]);
const timers = new Map<string, number>();
let paused = false;
let seq = 0;

function arm(record: ToastRecord): void {
  window.clearTimeout(timers.get(record.id));
  const duration = record.options.duration ?? 5000;
  if (duration > 0 && !paused) timers.set(record.id, window.setTimeout(() => dismissToast(record.id), duration));
}

/** Shows a toast; returns its id. Mount `<Toaster />` once near the root. */
export function toast(message: string, options: ToastOptions = {}): string {
  const id = options.id ?? `t${++seq}`;
  const [open, setOpen] = createSignal(true);
  const [height, setHeight] = createSignal(44);
  const record: ToastRecord = { id, message, options, open, setOpen, height, setHeight };
  setToasts((list) => [record, ...list.filter((t) => t.id !== id)]);
  arm(record);
  return id;
}

export function dismissToast(id: string): void {
  window.clearTimeout(timers.get(id));
  timers.delete(id);
  const record = toasts().find((t) => t.id === id);
  if (!record) return;
  record.setOpen(false);
  window.setTimeout(() => setToasts((list) => list.filter((t) => t !== record)), 260);
}

/** Bottom-right stack: newest in front, older ones peek behind; hover fans out and pauses. */
export function Toaster() {
  const [expanded, setExpanded] = createSignal(false);
  const live = () => toasts().filter((t) => t.open());

  const layout = (record: ToastRecord) => {
    const list = live();
    const depth = Math.max(0, list.indexOf(record));
    let y = -14 * depth;
    if (expanded()) {
      y = 0;
      for (let i = 0; i < depth; i++) y -= list[i].height() + 8;
    }
    return { depth, y, scale: expanded() ? 1 : 1 - 0.05 * depth, hidden: depth >= MAX_VISIBLE };
  };

  const containerHeight = () => {
    const list = live().slice(0, MAX_VISIBLE);
    if (list.length === 0) return 0;
    if (!expanded()) return list[0].height() + 14 * (list.length - 1);
    return list.reduce((sum, t) => sum + t.height(), 0) + 8 * (list.length - 1);
  };

  const pause = (on: boolean) => {
    paused = on;
    setExpanded(on);
    for (const record of live()) {
      if (on) window.clearTimeout(timers.get(record.id));
      else arm(record);
    }
  };

  onCleanup(() => {
    for (const timer of timers.values()) window.clearTimeout(timer);
  });

  return (
    <ol
      class="rb-toaster"
      aria-live="polite"
      aria-label="Notifications"
      data-expanded={expanded() ? "" : undefined}
      style={{ "--rb-toaster-h": `${containerHeight()}px` }}
      onPointerEnter={() => pause(true)}
      onPointerLeave={() => pause(false)}
    >
      <For each={toasts()}>
        {(record) => {
          const pos = () => layout(record);
          const tone = record.options.tone ?? "neutral";
          const observer =
            typeof ResizeObserver === "undefined"
              ? null
              : new ResizeObserver((entries) => {
                  const node = entries[0]?.target as HTMLElement | undefined;
                  if (node) record.setHeight(node.offsetHeight);
                });
          onCleanup(() => observer?.disconnect());
          return (
            <li
              ref={(node) => observer?.observe(node)}
              class={`rb-toast rb-toast--${tone}`}
              role={tone === "danger" ? "alert" : "status"}
              data-state={record.open() && !pos().hidden ? "open" : "closed"}
              data-depth={pos().depth}
              style={{
                "--rb-toast-y": `${pos().y}px`,
                "--rb-toast-scale": pos().scale,
                "--rb-toast-z": MAX_VISIBLE - pos().depth,
              }}
            >
              <span class="rb-toast-icon" aria-hidden="true">
                <Icon name={record.options.icon ?? TONE_ICON[tone]} size={12} />
              </span>
              <div class="rb-toast-text">
                <div>{record.message}</div>
                <Show when={record.options.description}>
                  <div class="rb-toast-desc">{record.options.description}</div>
                </Show>
              </div>
              <Show when={record.options.action}>
                {(action) => (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      action().onClick();
                      dismissToast(record.id);
                    }}
                  >
                    {action().label}
                  </Button>
                )}
              </Show>
              <IconButton label="Dismiss" size="sm" class="rb-overlay-close" onClick={() => dismissToast(record.id)}>
                <Icon name="x" size={14} />
              </IconButton>
            </li>
          );
        }}
      </For>
    </ol>
  );
}
