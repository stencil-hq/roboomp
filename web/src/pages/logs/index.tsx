// Logs: robomp.log.jsonl as a live tail. Filters live in the URL; the newest
// page loads first, then SSE continues from its last line. Follow keeps the
// view pinned to the bottom; Pause (or scrolling up) holds new lines behind a
// "N new" pill. "Load older" pages backwards by cursor. At most BUFFER_CAP
// lines stay in memory.

import { useSearchParams } from "@solidjs/router";
import { createEffect, createMemo, createSignal, For, getOwner, Index, on, onCleanup, onMount, runWithOwner, Show } from "solid-js";
import { ApiError, api, streams } from "../../api/client";
import { fmtClock, fmtCount, fmtTimestamp, levelTone } from "../../api/format";
import { createEventStream, type EventStream } from "../../api/sse";
import type { LogEntry } from "../../api/types";
import { PageHeader, useTitle } from "../../app/layout";
import { useApp } from "../../app/state";
import { Badge, Button, Card, CodeBlock, EmptyState, Icon, IconButton, Input, SegmentedControl, Select, StatusDot, StatusLine } from "../../ui";
import {
  appendLines,
  BUFFER_CAP,
  fieldPreview,
  hasLogFilters,
  LOG_LEVELS,
  type LogBuffer,
  type LogFilters,
  type LogLevel,
  logFiltersToQuery,
  logFiltersToSearch,
  parseLogFilters,
  prependLines,
} from "./logs";
import "./logs.css";

const PAGE = 300;
const PREVIEW_FIELDS = 6;
const LEVEL_LABELS: Record<LogLevel, string> = { debug: "Debug", info: "Info", warning: "Warning", error: "Error" };

export default function LogsPage() {
  const app = useApp();
  useTitle(() => "Logs");
  const [search, setSearch] = useSearchParams();
  const filters = createMemo(() => parseLogFilters(search), undefined, {
    equals: (a, b) => JSON.stringify(a) === JSON.stringify(b),
  });
  const update = (patch: Partial<LogFilters>) => setSearch(logFiltersToSearch({ ...filters(), ...patch }));
  const [attempt, setAttempt] = createSignal(0);
  const tailKey = createMemo(() => `${JSON.stringify(filters())}#${attempt()}`);
  const [following, setFollowing] = createSignal(true);

  // Text drafts apply together on Enter.
  const [drafts, setDrafts] = createSignal({ logger: "", delivery: "", q: "" });
  createEffect(on(filters, (f) => setDrafts({ logger: f.logger, delivery: f.delivery, q: f.q })));
  const dirty = () => {
    const d = drafts();
    const f = filters();
    return d.logger !== f.logger || d.delivery !== f.delivery || d.q !== f.q;
  };
  const draftInput = (key: "logger" | "delivery" | "q") => (event: InputEvent & { currentTarget: HTMLInputElement }) =>
    setDrafts((d) => ({ ...d, [key]: event.currentTarget.value }));

  const repoOptions = () => [{ value: "", label: "All repos" }, ...(app.config()?.repos ?? []).map((r) => ({ value: r, label: r }))];

  return (
    <div class="lg">
      <div class="rb-page-hero lg-head">
        <PageHeader crumb="logs" title="Logs">
          Live tail of <span class="rb-mono">robomp.log.jsonl</span>. The level filter shows that level and above. Click a line for its fields
          and traceback.
        </PageHeader>
      </div>

      <div class="rb-sticky-bar lg-bar rb-rise rb-stagger-1">
        <form
          class="lg-filters"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            const d = drafts();
            update({ logger: d.logger.trim(), delivery: d.delivery.trim(), q: d.q.trim() });
          }}
        >
          <SegmentedControl
            size="sm"
            aria-label="Minimum level"
            items={LOG_LEVELS.map((id) => ({ id, label: LEVEL_LABELS[id] }))}
            value={filters().level}
            onChange={(level) => update({ level })}
          />
          <Select size="sm" class="lg-select" aria-label="Repository" options={repoOptions()} value={filters().repo} onChange={(repo) => update({ repo })} />
          <Input
            size="sm"
            class="lg-input lg-input--logger"
            placeholder="logger prefix"
            aria-label="Logger prefix (Enter applies)"
            value={drafts().logger}
            onInput={draftInput("logger")}
            spellcheck={false}
            autocomplete="off"
          />
          <Input
            size="sm"
            class="lg-input lg-input--delivery"
            placeholder="delivery id"
            aria-label="Delivery id (Enter applies)"
            value={drafts().delivery}
            onInput={draftInput("delivery")}
            spellcheck={false}
            autocomplete="off"
          />
          <Input
            size="sm"
            class="lg-input lg-input--q"
            type="search"
            placeholder="Search message and fields"
            aria-label="Search (Enter applies)"
            prefix={<Icon name="search" size={14} />}
            kbd={dirty() ? "↵" : undefined}
            value={drafts().q}
            onInput={draftInput("q")}
            spellcheck={false}
            autocomplete="off"
          />
          <button type="submit" class="rb-sr-only">
            Apply filters
          </button>
          <Show when={hasLogFilters(filters())}>
            <Button type="button" variant="ghost" size="sm" onClick={() => setSearch({ level: undefined, logger: undefined, repo: undefined, delivery: undefined, q: undefined })}>
              Clear
            </Button>
          </Show>
          <span class="lg-bar-spacer" />
          <Button
            type="button"
            size="sm"
            variant={following() ? "secondary" : "primary"}
            aria-pressed={following()}
            icon={<Icon name={following() ? "pause" : "play"} size={14} />}
            onClick={() => setFollowing(!following())}
          >
            {following() ? "Pause" : "Follow"}
          </Button>
        </form>
      </div>

      <div class="rb-page lg-body">
        <Show when={tailKey()} keyed>
          <LogTail filters={filters()} following={following()} setFollowing={setFollowing} onRetry={() => setAttempt((n) => n + 1)} />
        </Show>
      </div>
    </div>
  );
}

type Phase = "loading" | "ready" | "error";

function LogTail(props: { filters: LogFilters; following: boolean; setFollowing: (on: boolean) => void; onRetry: () => void }) {
  const owner = getOwner();
  const [buffer, setBuffer] = createSignal<LogBuffer>({ lines: [], older: null });
  const [held, setHeld] = createSignal<LogEntry[]>([]);
  const [phase, setPhase] = createSignal<Phase>("loading");
  const [error, setError] = createSignal("");
  const [stream, setStream] = createSignal<EventStream | null>(null);
  const [loadingOlder, setLoadingOlder] = createSignal(false);
  const [expanded, setExpanded] = createSignal<ReadonlySet<string>>(new Set());

  // ─── Scrolling: following ⇔ pinned to the bottom ───
  let programmatic = false;
  const atBottom = () => document.documentElement.scrollHeight - (window.scrollY + window.innerHeight) < 64;
  const scrollToEnd = () => {
    programmatic = true;
    window.scrollTo({ top: document.documentElement.scrollHeight });
    requestAnimationFrame(() => {
      programmatic = false;
    });
  };
  let scrollFrame = 0;
  const onScroll = () => {
    if (programmatic || scrollFrame || phase() !== "ready") return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      const bottom = atBottom();
      if (props.following && !bottom) props.setFollowing(false);
      else if (!props.following && bottom && held().length) props.setFollowing(true);
    });
  };
  onMount(() => window.addEventListener("scroll", onScroll, { passive: true }));
  onCleanup(() => {
    window.removeEventListener("scroll", onScroll);
    cancelAnimationFrame(scrollFrame);
  });

  // ─── Batched appends ───
  let incoming: LogEntry[] = [];
  let frame = 0;
  const flush = () => {
    frame = 0;
    if (!incoming.length) return;
    const batch = incoming;
    incoming = [];
    if (props.following) {
      setBuffer((b) => appendLines(b, batch));
      requestAnimationFrame(scrollToEnd);
    } else {
      setHeld((h) => {
        const next = h.concat(batch);
        return next.length > BUFFER_CAP ? next.slice(next.length - BUFFER_CAP) : next;
      });
    }
  };
  onCleanup(() => cancelAnimationFrame(frame));

  // Resume: release held lines and jump to the end.
  createEffect(
    on(
      () => props.following,
      (on) => {
        if (!on || phase() !== "ready") return;
        const pending = held();
        if (pending.length) {
          setHeld([]);
          setBuffer((b) => appendLines(b, pending));
        }
        requestAnimationFrame(scrollToEnd);
      },
      { defer: true },
    ),
  );

  onMount(async () => {
    try {
      const page = await api.logs({ ...logFiltersToQuery(props.filters), limit: PAGE }, { silent: true });
      setBuffer({ lines: page.entries, older: page.next_cursor });
      setPhase("ready");
      const last = page.entries[page.entries.length - 1]?.id ?? null;
      runWithOwner(owner, () =>
        setStream(
          createEventStream({
            url: streams.logs(logFiltersToQuery(props.filters)),
            cursor: last,
            name: "Logs",
            events: {
              log: (data) => {
                incoming.push(data as LogEntry);
                if (!frame) frame = requestAnimationFrame(flush);
              },
            },
          }),
        ),
      );
      if (props.following) requestAnimationFrame(scrollToEnd);
    } catch (cause) {
      setError(cause instanceof ApiError ? `${cause.status ? `${cause.status} · ` : ""}${cause.detail}` : String(cause));
      setPhase("error");
    }
  });

  const loadOlder = async () => {
    const cursor = buffer().older;
    if (!cursor || loadingOlder()) return;
    setLoadingOlder(true);
    try {
      const page = await api.logs({ ...logFiltersToQuery(props.filters), cursor, limit: PAGE });
      // Keep the reader's place: grow the page above them by the added height.
      const before = document.documentElement.scrollHeight;
      setBuffer((b) => prependLines(b, page.entries, page.next_cursor));
      window.scrollBy(0, document.documentElement.scrollHeight - before);
    } catch {
      // Toasted by the client.
    } finally {
      setLoadingOlder(false);
    }
  };

  const toggle = (id: string) =>
    setExpanded((set) => {
      const next = new Set(set);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const status = (): { tone: "live" | "warning" | "idle"; label: string } => {
    const s = stream()?.status();
    if (s === "retrying") return { tone: "warning", label: "Reconnecting…" };
    if (s === "connecting") return { tone: "idle", label: "Connecting…" };
    return props.following ? { tone: "live", label: "Following" } : { tone: "idle", label: "Paused" };
  };

  return (
    <>
      <Card flush class="lg-card rb-rise rb-stagger-2">
        <div class="lg-card-head">
          <Show when={phase() === "ready"} fallback={<span class="rb-muted">{phase() === "error" ? "Tail stopped" : "Loading…"}</span>}>
            <StatusLine tone={status().tone} ping={status().tone === "live"}>
              {status().label}
            </StatusLine>
          </Show>
          <span class="lg-count rb-mono">
            {fmtCount(buffer().lines.length)} lines
            <Show when={buffer().lines.length >= BUFFER_CAP}> (cap {fmtCount(BUFFER_CAP)}, oldest dropped)</Show>
          </span>
        </div>

        <Show when={phase() === "error"}>
          <EmptyState
            icon="alert"
            title="Can't read the log"
            action={
              <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={props.onRetry}>
                Retry
              </Button>
            }
          >
            <span class="rb-mono">{error()}</span>
          </EmptyState>
        </Show>
        <Show when={phase() === "loading"}>
          <EmptyState compact icon="terminal" title="Loading log lines…" />
        </Show>
        <Show when={phase() === "ready"}>
          <Show when={buffer().older}>
            <div class="lg-older">
              <Button size="sm" variant="ghost" busy={loadingOlder()} icon={<Icon name="arrow-up" size={14} />} onClick={() => void loadOlder()}>
                Load older
              </Button>
            </div>
          </Show>
          <Show
            when={buffer().lines.length}
            fallback={
              <EmptyState compact icon="terminal" title={hasLogFilters(props.filters) ? "No lines match these filters" : "The log is empty"}>
                New lines appear here as roboomp writes them.
              </EmptyState>
            }
          >
            <ol class="lg-lines" aria-label="Log lines">
              <For each={buffer().lines}>
                {(entry) => <LogLine entry={entry} open={expanded().has(entry.id)} onToggle={() => toggle(entry.id)} />}
              </For>
            </ol>
          </Show>
        </Show>
      </Card>
      {/* Outside the card: its arrival transform would trap a fixed child. */}
      <Show when={!props.following && held().length > 0}>
        <button type="button" class="lg-pill rb-glass" onClick={() => props.setFollowing(true)}>
          <StatusDot tone="live" />
          <span class="rb-mono">{fmtCount(held().length)}</span> new
          <span class="lg-pill-action">Resume</span>
        </button>
      </Show>
    </>
  );
}

function LogLine(props: { entry: LogEntry; open: boolean; onToggle: () => void }) {
  const parts = createMemo(() => fieldPreview(props.entry.fields));
  const level = () => props.entry.level.toLowerCase();
  return (
    <li class="lg-line" data-level={level()} classList={{ "lg-line--open": props.open }}>
      <div
        class="lg-row"
        onClick={(event) => {
          if ((event.target as Element).closest("a, button") || window.getSelection()?.toString()) return;
          props.onToggle();
        }}
      >
        <IconButton size="sm" class="lg-toggle" label={props.open ? "Hide details" : "Show details"} aria-expanded={props.open} onClick={props.onToggle}>
          <Icon name={props.open ? "chevron-down" : "chevron-right"} size={12} />
        </IconButton>
        <time class="lg-ts" datetime={props.entry.ts} title={`${fmtTimestamp(props.entry.ts)} UTC`}>
          {fmtClock(props.entry.ts)}
        </time>
        <span class="lg-level">
          {/* Info is the bulk of the log: keep it neutral so warnings and errors stand out. */}
          <Badge tone={level() === "info" ? "neutral" : levelTone(props.entry.level)} class="lg-level-badge">
            {level() === "warning" ? "warn" : level()}
          </Badge>
        </span>
        <span class="lg-logger" title={props.entry.logger}>
          {props.entry.logger}
        </span>
        <span class="lg-msg">
          <span class="lg-msg-text">{props.entry.msg}</span>
          <Index each={parts().slice(0, PREVIEW_FIELDS)}>
            {(part) => (
              <span class="lg-field">
                <span class="lg-field-key">{part().key}=</span>
                <Show when={part().href} fallback={<span class="lg-field-value">{part().value}</span>}>
                  <a class="lg-field-value lg-field-link" href={part().href}>
                    {part().value}
                  </a>
                </Show>
              </span>
            )}
          </Index>
          <Show when={parts().length > PREVIEW_FIELDS}>
            <span class="lg-field-more">+{parts().length - PREVIEW_FIELDS}</span>
          </Show>
          <Show when={props.entry.exc}>
            <span class="lg-exc-flag">traceback</span>
          </Show>
        </span>
      </div>
      <Show when={props.open}>
        <div class="lg-detail">
          <Show when={parts().length}>
            <dl class="lg-kv">
              <Index each={parts()}>
                {(part) => (
                  <div>
                    <dt>{part().key}</dt>
                    <dd>
                      <Show when={part().href} fallback={part().value}>
                        <a class="rb-link" href={part().href}>
                          {part().value}
                        </a>
                      </Show>
                    </dd>
                  </div>
                )}
              </Index>
            </dl>
          </Show>
          <CodeBlock filename="fields" copy scroll>
            {JSON.stringify({ ts: props.entry.ts, level: props.entry.level, logger: props.entry.logger, msg: props.entry.msg, ...props.entry.fields }, null, 2)}
          </CodeBlock>
          <Show when={props.entry.exc}>
            <CodeBlock class="lg-exc" filename="exc" copy scroll>
              {props.entry.exc}
            </CodeBlock>
          </Show>
        </div>
      </Show>
    </li>
  );
}
