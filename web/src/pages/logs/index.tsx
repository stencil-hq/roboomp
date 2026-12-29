// Logs: robomp.log.jsonl as a live tail. Filters live in the URL; the newest
// page loads first, then SSE continues from its last line. Follow keeps the
// view pinned to the bottom; Pause (or scrolling up) holds new lines behind a
// "N new" pill. "Load older" pages backwards by cursor. At most BUFFER_CAP
// lines stay in memory.

import { useSearchParams } from "@solidjs/router";
import { Button, CodeBlock, EmptyState, Highlight, Icon, Input, Masthead, Pane, SegmentedControl, Select, Stat, StatGroup, StatusDot, type Tone, Wall } from "@stencil-hq/ui";
import { createEffect, createMemo, createSignal, For, getOwner, Index, on, onCleanup, onMount, runWithOwner, Show } from "solid-js";
import { ApiError, api, streams } from "../../api/client";
import { fmtClock, fmtCount, fmtTimestamp } from "../../api/format";
import { createEventStream, type EventStream } from "../../api/sse";
import type { LogEntry } from "../../api/types";
import { FoldMark, Loading, Toolbar, Unreachable, useTitle } from "../../app/kit";
import { useApp } from "../../app/state";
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

  return (
    <Wall>
      <Masthead cols={5} rows={2} eyebrow="robomp.log.jsonl" title="Logs" />

      <Toolbar sticky>
        <form
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            const d = drafts();
            update({ logger: d.logger.trim(), delivery: d.delivery.trim(), q: d.q.trim() });
          }}
        >
          <SegmentedControl
            aria-label="Minimum level (shows that level and above)"
            items={LOG_LEVELS.map((id) => ({ id, label: LEVEL_LABELS[id] }))}
            value={filters().level}
            onChange={(level) => update({ level })}
          />
          <Select aria-label="Repository" value={filters().repo} onChange={(event) => update({ repo: event.currentTarget.value })}>
            <option value="">All repos</option>
            <For each={app.config()?.repos ?? []}>
              {(repo) => (
                <option value={repo} selected={filters().repo === repo}>
                  {repo}
                </option>
              )}
            </For>
          </Select>
          <Input
            placeholder="logger prefix"
            aria-label="Logger prefix (Enter applies)"
            value={drafts().logger}
            onInput={draftInput("logger")}
            spellcheck={false}
            autocomplete="off"
          />
          <Input
            placeholder="delivery id"
            aria-label="Delivery id (Enter applies)"
            value={drafts().delivery}
            onInput={draftInput("delivery")}
            spellcheck={false}
            autocomplete="off"
          />
          <Input
            class="is-wide"
            type="search"
            placeholder="Search message and fields"
            aria-label="Search (Enter applies)"
            prefix={<Icon name="search" size={14} aria-hidden="true" />}
            kbd={dirty() ? "↵" : undefined}
            value={drafts().q}
            onInput={draftInput("q")}
            spellcheck={false}
            autocomplete="off"
          />
          <button type="submit" class="sr-only">
            Apply filters
          </button>
          <Show when={hasLogFilters(filters())}>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              icon="x"
              onClick={() => setSearch({ level: undefined, logger: undefined, repo: undefined, delivery: undefined, q: undefined })}
            >
              Clear
            </Button>
          </Show>
          <span class="console-toolbar-gap" />
          <Button
            type="button"
            variant={following() ? "secondary" : "primary"}
            aria-pressed={following()}
            icon={following() ? "pause" : "play"}
            onClick={() => setFollowing(!following())}
          >
            {following() ? "Pause" : "Follow"}
          </Button>
        </form>
      </Toolbar>

      <Show when={tailKey()} keyed>
        <LogTail filters={filters()} following={following()} setFollowing={setFollowing} onRetry={() => setAttempt((n) => n + 1)} />
      </Show>
    </Wall>
  );
}

type Phase = "loading" | "ready" | "error";

/** The tail's instrument (beside the masthead) and the log plate itself. */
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
      lastY = window.scrollY;
    });
  };
  let scrollFrame = 0;
  let lastY = 0;
  const onScroll = () => {
    if (programmatic || scrollFrame || phase() !== "ready") return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      // Only a scroll upwards is the reader leaving the end; the page growing under them is not.
      const up = window.scrollY < lastY;
      lastY = window.scrollY;
      const bottom = atBottom();
      if (props.following && !bottom && up) props.setFollowing(false);
      else if (!props.following && bottom && held().length) props.setFollowing(true);
    });
  };
  // The wall fits its panes to whole tiles a frame after their content changes, so the end
  // of the page moves after the scroll that chased it: while following, chase it again.
  const pin = new ResizeObserver(() => {
    if (props.following && phase() === "ready" && !atBottom()) scrollToEnd();
  });
  onMount(() => {
    window.addEventListener("scroll", onScroll, { passive: true });
    pin.observe(document.documentElement);
  });
  onCleanup(() => {
    window.removeEventListener("scroll", onScroll);
    pin.disconnect();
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

  const status = (): { tone: Tone; word: string; note: string } => {
    if (phase() === "error") return { tone: "red", word: "Stopped", note: "the log could not be read" };
    if (phase() === "loading") return { tone: "neutral", word: "Loading", note: "reading the newest lines" };
    const s = stream()?.status();
    if (s === "retrying") return { tone: "red", word: "Reconnecting", note: "the stream dropped; retrying" };
    if (s === "connecting") return { tone: "neutral", word: "Connecting", note: "opening the stream" };
    return props.following
      ? { tone: "purple", word: "Following", note: "new lines land at the end" }
      : { tone: "neutral", word: "Paused", note: "new lines are held back" };
  };
  const faults = createMemo(() => {
    let errors = 0;
    let warnings = 0;
    for (const line of buffer().lines) {
      const level = line.level.toLowerCase();
      if (level === "error" || level === "critical") errors++;
      else if (level === "warning") warnings++;
    }
    return { errors, warnings };
  });

  return (
    <>
      <Pane class="lg-vitals" cols={11} col={6} rows={2} bleed>
        <StatGroup aria-label="Tail">
          <Stat
            label="Tail"
            value={
              <em class="console-stat-word" role="status">
                <StatusDot tone={status().tone} ping={status().tone === "purple"} />
                {status().word}
              </em>
            }
            detail={status().note}
          />
          <Stat
            label="Lines in view"
            value={fmtCount(buffer().lines.length)}
            detail={buffer().lines.length >= BUFFER_CAP ? `cap ${fmtCount(BUFFER_CAP)} · oldest dropped` : `of ${fmtCount(BUFFER_CAP)} kept in memory`}
          />
          <Stat label="Errors in view" value={fmtCount(faults().errors)} delta={faults().errors ? "error" : undefined} tone="red" detail={`${fmtCount(faults().warnings)} warnings`} />
          <Stat label="Held back" value={fmtCount(held().length)} detail={props.following ? "nothing is held while following" : "arrived since the pause"} />
        </StatGroup>
      </Pane>

      <Pane
        dark
        bleed
        code="LOG"
        title="robomp.log.jsonl"
        tools={<span class="stencil">Newest last · times UTC</span>}
        foot={
          phase() === "ready" && buffer().lines.length ? (
            <>
              <span>{props.following ? "Following the end of the log" : "Paused"}</span>
              <span>Select a line for its fields and traceback</span>
            </>
          ) : undefined
        }
      >
        <Show when={phase() === "error"}>
          <Unreachable what="the log" detail={error()} onRetry={props.onRetry} />
        </Show>
        <Show when={phase() === "loading"}>
          <Loading lines={10} />
        </Show>
        <Show when={phase() === "ready"}>
          <Show when={buffer().older}>
            <div class="lg-older">
              <Button size="sm" variant="ghost" busy={loadingOlder()} icon="arrow-up" onClick={() => void loadOlder()}>
                Load older
              </Button>
            </div>
          </Show>
          <Show
            when={buffer().lines.length}
            fallback={
              <EmptyState icon="terminal" title={hasLogFilters(props.filters) ? "No lines match these filters" : "The log is empty"}>
                New lines appear here as roboomp writes them.
              </EmptyState>
            }
          >
            <ol class="lg-lines" aria-label="Log lines">
              <For each={buffer().lines}>{(entry) => <LogLine entry={entry} open={expanded().has(entry.id)} onToggle={() => toggle(entry.id)} />}</For>
            </ol>
          </Show>
          <Show when={!props.following && held().length > 0}>
            <button type="button" class="console-pill" onClick={() => props.setFollowing(true)}>
              <StatusDot tone="purple" ping />
              <span class="console-pill-count">{fmtCount(held().length)} new</span>
              Resume
              <Icon name="arrow-down" size={14} aria-hidden="true" />
            </button>
          </Show>
        </Show>
      </Pane>
    </>
  );
}

const LEVEL_WORD: Record<string, string> = { warning: "warn", critical: "crit" };

function LogLine(props: { entry: LogEntry; open: boolean; onToggle: () => void }) {
  const parts = createMemo(() => fieldPreview(props.entry.fields));
  const level = () => props.entry.level.toLowerCase();
  const raw = () => JSON.stringify({ ts: props.entry.ts, level: props.entry.level, logger: props.entry.logger, msg: props.entry.msg, ...props.entry.fields }, null, 2);
  return (
    <li class="lg-line" data-level={level()} classList={{ "is-open": props.open }}>
      <div
        class="lg-row"
        onClick={(event) => {
          if ((event.target as Element).closest("a, button") || window.getSelection()?.toString()) return;
          props.onToggle();
        }}
      >
        <button type="button" class="lg-toggle" aria-label={props.open ? "Hide details" : "Show details"} aria-expanded={props.open} onClick={props.onToggle}>
          <FoldMark open={props.open} />
        </button>
        <time class="lg-ts" datetime={props.entry.ts} title={`${fmtTimestamp(props.entry.ts)} UTC`}>
          {fmtClock(props.entry.ts)}
        </time>
        <span class="lg-level">{LEVEL_WORD[level()] ?? level()}</span>
        <span class="lg-logger" title={props.entry.logger}>
          {props.entry.logger}
        </span>
        <span class="lg-msg">
          <span class="lg-msg-text">{props.entry.msg}</span>
          <Index each={parts().slice(0, PREVIEW_FIELDS)}>
            {(part) => (
              <span class="lg-field">
                <span class="lg-field-key">{part().key}=</span>
                <Show when={part().href} fallback={part().value}>
                  <a class="lg-field-link" href={part().href}>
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
                        <a class="link" href={part().href}>
                          {part().value}
                        </a>
                      </Show>
                    </dd>
                  </div>
                )}
              </Index>
            </dl>
          </Show>
          <CodeBlock class="console-code-scroll" filename="line.json" copy={raw()}>
            <Highlight code={raw()} />
          </CodeBlock>
          <Show when={props.entry.exc}>
            {(exc) => (
              <CodeBlock class="console-code-scroll lg-exc" filename="exc" copy={exc()}>
                {exc()}
              </CodeBlock>
            )}
          </Show>
        </div>
      </Show>
    </li>
  );
}
