// Run trace timeline: loads the REST page, then continues over SSE from its
// last id while the run is live. Entries are paired (tool call ↔ result),
// collapsed by default and appended in animation-frame batches so long live
// runs stay smooth. Auto-follows while the reader sits at the bottom; a
// floating "Jump to live" pill appears when they scroll up.

import { createMemo, createSignal, getOwner, Index, type JSX, Match, onCleanup, onMount, runWithOwner, Show, Switch } from "solid-js";
import { ApiError, api, runAction, streams } from "../../api/client";
import { fmtClock, fmtTimestamp, firstLine } from "../../api/format";
import { createEventStream, type EventStream } from "../../api/sse";
import type { RunState, TraceEntry } from "../../api/types";
import { Badge, Button, Callout, CodeBlock, EmptyState, Icon, type IconName, StatusDot, StatusLine } from "../../ui";
import {
  appendTrace,
  emptyTrace,
  fmtSize,
  inlineCode,
  prettyJson,
  replaceEntry,
  segmentText,
  summarizeArgs,
  type TextSegment,
  type TraceItem,
} from "./trace";

/** REST page size (the server caps `limit` at 1000). */
const PAGE = 1000;
/** Prompt lines shown before "Show all". */
const PROMPT_LINES = 12;

export interface TraceTimelineProps {
  delivery: string;
  /** The run's current state (from the detail poll). */
  state: RunState;
  available: boolean;
  /** Trace tab is the visible one (auto-follow only then). */
  visible: boolean;
  /** Called on stream `state`/`end` so the page refreshes its header. */
  onStateChange: () => void;
}

type Phase = "loading" | "ready" | "error";

export function TraceTimeline(props: TraceTimelineProps) {
  const owner = getOwner();
  const [model, setModel] = createSignal(emptyTrace());
  const [phase, setPhase] = createSignal<Phase>("loading");
  const [error, setError] = createSignal("");
  const [stream, setStream] = createSignal<EventStream | null>(null);
  const [ended, setEnded] = createSignal(false);
  const [following, setFollowing] = createSignal(false);
  const [unseen, setUnseen] = createSignal(0);
  const active = () => props.state === "queued" || props.state === "running";
  const live = () => !ended() && stream() !== null && active();

  // ─── Batched appends (one model update + one layout per frame) ───
  let pending: TraceEntry[] = [];
  let frame = 0;
  const flush = () => {
    frame = 0;
    if (!pending.length) return;
    const batch = pending;
    pending = [];
    const before = model().items.length;
    setModel((current) => appendTrace(current, batch));
    const added = model().items.length - before;
    if (!added) return;
    if (following() && props.visible) requestAnimationFrame(scrollToEnd);
    else setUnseen((n) => n + added);
  };
  const enqueue = (entry: TraceEntry) => {
    pending.push(entry);
    if (!frame) frame = requestAnimationFrame(flush);
  };
  onCleanup(() => cancelAnimationFrame(frame));

  // ─── Follow: "at bottom" ⇔ following ───
  let programmatic = false;
  const atBottom = () => document.documentElement.scrollHeight - (window.scrollY + window.innerHeight) < 96;
  const scrollToEnd = () => {
    programmatic = true;
    window.scrollTo({ top: document.documentElement.scrollHeight });
    setFollowing(true);
    setUnseen(0);
    requestAnimationFrame(() => {
      programmatic = false;
    });
  };
  let scrollFrame = 0;
  const onScroll = () => {
    if (programmatic || scrollFrame || !props.visible) return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      const bottom = atBottom();
      setFollowing(bottom);
      if (bottom) setUnseen(0);
    });
  };
  onMount(() => window.addEventListener("scroll", onScroll, { passive: true }));
  onCleanup(() => {
    window.removeEventListener("scroll", onScroll);
    cancelAnimationFrame(scrollFrame);
  });

  // ─── Load: REST pages, then SSE from the last id while live ───
  const startStream = (cursor: string | null) =>
    runWithOwner(owner, () =>
      setStream(
        createEventStream({
          url: streams.trace(props.delivery),
          cursor,
          name: "Trace",
          events: {
            entry: (data) => enqueue(data as TraceEntry),
            state: () => props.onStateChange(),
          },
          onEnd: () => {
            flush();
            setEnded(true);
            props.onStateChange();
          },
        }),
      ),
    );

  onMount(async () => {
    if (!props.available && !active()) {
      setPhase("ready");
      setEnded(true);
      return;
    }
    try {
      let cursor: string | undefined;
      for (;;) {
        const page = await api.trace(props.delivery, { cursor, limit: PAGE }, { silent: true });
        setModel((current) => appendTrace(current, page.entries));
        cursor = page.next_cursor ?? cursor;
        if (page.live) {
          setPhase("ready");
          startStream(cursor ?? null);
          break;
        }
        if (page.entries.length < PAGE) {
          setPhase("ready");
          setEnded(true);
          break;
        }
      }
      requestAnimationFrame(() => {
        if (atBottom()) setFollowing(true);
      });
    } catch (cause) {
      setError(cause instanceof ApiError ? `${cause.status ? `${cause.status} · ` : ""}${cause.detail}` : String(cause));
      setPhase("error");
    }
  });

  const expandFull = async (entry: TraceEntry) => {
    const full = await runAction(() => api.traceEntry(props.delivery, entry.id));
    if (full) setModel((current) => replaceEntry(current, full));
  };

  const status = (): { tone: "live" | "warning" | "idle" | "accent"; label: string } => {
    if (phase() === "loading") return { tone: "idle", label: "Loading trace…" };
    const s = stream()?.status();
    if (s === "retrying") return { tone: "warning", label: "Reconnecting…" };
    if (live()) return props.state === "queued" ? { tone: "accent", label: "Queued · waiting for a slot" } : { tone: "live", label: "Live" };
    return { tone: "idle", label: "Run finished" };
  };

  return (
    <div class="rd-trace">
      <div class="rd-trace-bar">
        <StatusLine tone={status().tone} ping={status().tone === "live"}>
          {status().label}
        </StatusLine>
        <span class="rd-trace-counts rb-mono">
          {model().items.length} items · {model().toolCount} tool calls
        </span>
      </div>

      <Switch>
        <Match when={phase() === "error"}>
          <Callout tone="danger" lead="Trace unavailable.">
            <span class="rb-mono">{error()}</span>
          </Callout>
        </Match>
        <Match when={phase() === "loading"}>
          <EmptyState compact icon="activity" title="Loading trace…" />
        </Match>
        <Match when={model().items.length === 0}>
          <EmptyState
            compact
            icon={active() ? "clock" : "file"}
            title={active() ? (props.state === "queued" ? "Waiting for the run to start" : "Waiting for the first entry") : "No trace for this run"}
          >
            {active()
              ? "Entries stream in here as the agent works."
              : props.available
                ? "The session has no entries inside this run's time window."
                : "The session files are gone (workspace cleaned up) or the run never reached the agent."}
          </EmptyState>
        </Match>
        <Match when={true}>
          <ol class="rd-timeline" aria-label="Trace">
            <Index each={model().items}>
              {(item) => <TraceRow item={item()} live={live()} onFull={expandFull} />}
            </Index>
          </ol>
        </Match>
      </Switch>

      <Show when={phase() === "ready" && ended() && model().items.length > 0}>
        <div class="rd-trace-end">
          <Icon name="check-circle" size={14} />
          Run finished
          <span class="rb-muted rb-mono">{props.state}</span>
        </div>
      </Show>
      <Show when={live() && model().items.length > 0}>
        <div class="rd-trace-end rd-trace-end--live">
          <StatusDot tone="live" />
          Streaming
        </div>
      </Show>

      <Show when={props.visible && live() && !following()}>
        <button type="button" class="rd-jump rb-glass" onClick={scrollToEnd}>
          <StatusDot tone="live" />
          Jump to live
          <Show when={unseen() > 0}>
            <span class="rd-jump-count rb-mono">{unseen()} new</span>
          </Show>
          <Icon name="arrow-right" size={14} class="rd-jump-icon" />
        </button>
      </Show>
    </div>
  );
}

// ─── Rows ───

const KIND_ICON: Record<TraceEntry["kind"], IconName> = {
  prompt: "message",
  assistant: "sparkle",
  thinking: "brain",
  tool_call: "wrench",
  tool_result: "terminal",
  model_change: "cpu",
  note: "info",
  error: "alert",
};

function TraceRow(props: { item: TraceItem; live: boolean; onFull: (entry: TraceEntry) => Promise<void> }) {
  const head = () => (props.item.type === "tool" ? props.item.call : props.item.entry);
  const kind = () => head().kind;
  const isSeparator = () => kind() === "model_change" || (kind() === "note" && !(head().text ?? "").includes("\n"));
  return (
    <li
      class="rd-item"
      classList={{
        "rd-item--sep": isSeparator(),
        "rd-item--error": kind() === "error" || (props.item.type === "tool" && props.item.result?.result?.is_error === true),
      }}
      data-kind={kind()}
    >
      <time class="rd-time rb-mono" datetime={head().ts} title={`${fmtTimestamp(head().ts)} UTC`}>
        {fmtClock(head().ts)}
      </time>
      <span class="rd-node" aria-hidden="true">
        <Icon name={KIND_ICON[kind()]} size={12} />
      </span>
      <div class="rd-body">
        <Switch>
          <Match when={props.item.type === "tool" ? props.item : undefined}>
            {(tool) => <ToolItem call={tool().call} result={tool().result} live={props.live} onFull={props.onFull} />}
          </Match>
          <Match when={kind() === "prompt"}>
            <PromptItem entry={head()} onFull={props.onFull} />
          </Match>
          <Match when={kind() === "assistant"}>
            <AssistantItem entry={head()} onFull={props.onFull} />
          </Match>
          <Match when={kind() === "thinking"}>
            <Disclosure label="Thinking" summary={firstLine(head().text, 200) || "…"} muted>
              <pre class="rd-text rd-text--muted">{head().text}</pre>
              <FullButton entry={head()} onFull={props.onFull} />
            </Disclosure>
          </Match>
          <Match when={kind() === "model_change"}>
            <span class="rd-sep-text">
              Model <span class="rb-mono">{head().model ?? "unknown"}</span>
            </span>
          </Match>
          <Match when={kind() === "note" && isSeparator()}>
            <span class="rd-sep-text">{head().text}</span>
          </Match>
          <Match when={kind() === "note"}>
            <Disclosure label="Note" summary={firstLine(head().text, 200)} muted>
              <pre class="rd-text rd-text--muted">{head().text}</pre>
            </Disclosure>
          </Match>
          <Match when={kind() === "error"}>
            <Callout tone="danger" lead="Error">
              <pre class="rd-text">{head().text}</pre>
            </Callout>
          </Match>
          <Match when={kind() === "tool_result"}>
            <Disclosure label="Result" summary={firstLine(head().text, 200)} danger={head().result?.is_error}>
              <ResultBlock entry={head()} onFull={props.onFull} />
            </Disclosure>
          </Match>
        </Switch>
      </div>
    </li>
  );
}

function Disclosure(props: { label: JSX.Element; summary: JSX.Element; muted?: boolean; danger?: boolean; meta?: JSX.Element; children: JSX.Element }) {
  const [open, setOpen] = createSignal(false);
  return (
    <div class="rd-disc" classList={{ "rd-disc--open": open() }}>
      <button type="button" class="rd-disc-head" aria-expanded={open()} onClick={() => setOpen(!open())}>
        <Icon name={open() ? "chevron-down" : "chevron-right"} size={12} class="rd-disc-chevron" />
        <span class="rd-disc-label" classList={{ "rd-disc-label--danger": props.danger }}>
          {props.label}
        </span>
        <span class="rd-disc-summary" classList={{ "rd-disc-summary--muted": props.muted }}>
          {props.summary}
        </span>
        <Show when={props.meta}>
          <span class="rd-disc-meta">{props.meta}</span>
        </Show>
      </button>
      <Show when={open()}>
        <div class="rd-disc-body">{props.children}</div>
      </Show>
    </div>
  );
}

function FullButton(props: { entry: TraceEntry; onFull: (entry: TraceEntry) => Promise<void> }) {
  const [busy, setBusy] = createSignal(false);
  return (
    <Show when={props.entry.truncated}>
      <Button
        size="sm"
        variant="ghost"
        class="rd-full"
        busy={busy()}
        icon={<Icon name="chevron-down" size={14} />}
        onClick={async () => {
          setBusy(true);
          await props.onFull(props.entry);
          setBusy(false);
        }}
      >
        Show full{props.entry.full_length ? ` (${fmtSize(props.entry.full_length)})` : ""}
      </Button>
    </Show>
  );
}

function Usage(props: { entry: TraceEntry }) {
  const usage = () => props.entry.usage;
  return (
    <Show when={usage()}>
      {(u) => (
        <span class="rd-usage rb-mono" title="Tokens in / out and cost for this model turn">
          <Show when={u().input_tokens != null}>
            <span>in {fmtTokens(u().input_tokens!)}</span>
          </Show>
          <Show when={u().output_tokens != null}>
            <span>out {fmtTokens(u().output_tokens!)}</span>
          </Show>
          <Show when={u().cost_usd != null}>
            <span>${u().cost_usd! < 0.01 ? u().cost_usd!.toFixed(4) : u().cost_usd!.toFixed(3)}</span>
          </Show>
        </span>
      )}
    </Show>
  );
}

function fmtTokens(n: number): string {
  return n < 1000 ? String(n) : `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
}

function PromptItem(props: { entry: TraceEntry; onFull: (entry: TraceEntry) => Promise<void> }) {
  const [open, setOpen] = createSignal(false);
  const lines = createMemo(() => (props.entry.text ?? "").split("\n").length);
  return (
    <div class="rd-block">
      <div class="rd-block-head">
        <span class="rd-block-label">Prompt</span>
        <Show when={props.entry.truncated && props.entry.full_length}>
          <span class="rb-muted rb-mono rd-block-size">{fmtSize(props.entry.full_length!)}</span>
        </Show>
      </div>
      <pre class="rd-text rd-prompt" classList={{ "rd-clamp": !open() && lines() > PROMPT_LINES }}>
        {props.entry.text}
      </pre>
      <div class="rd-block-actions">
        <Show when={lines() > PROMPT_LINES}>
          <Button size="sm" variant="ghost" aria-expanded={open()} onClick={() => setOpen(!open())}>
            {open() ? "Collapse" : `Show all ${lines()} lines`}
          </Button>
        </Show>
        <FullButton entry={props.entry} onFull={props.onFull} />
      </div>
    </div>
  );
}

function AssistantItem(props: { entry: TraceEntry; onFull: (entry: TraceEntry) => Promise<void> }) {
  const segments = createMemo(() => segmentText(props.entry.text ?? ""));
  return (
    <div class="rd-assistant">
      <Index each={segments()}>
        {(segment) => (
          <Show
            when={segment().type === "code"}
            fallback={
              <p class="rd-text rd-prose">
                <Index each={inlineCode(segment().text)}>
                  {(part) => (
                    <Show when={part().code} fallback={part().text}>
                      <code class="rb-inline-code">{part().text}</code>
                    </Show>
                  )}
                </Index>
              </p>
            }
          >
            <CodeBlock class="rd-code" filename={codeLang(segment()) || undefined} copy>
              {segment().text}
            </CodeBlock>
          </Show>
        )}
      </Index>
      <div class="rd-block-actions">
        <Usage entry={props.entry} />
        <FullButton entry={props.entry} onFull={props.onFull} />
      </div>
    </div>
  );
}

function codeLang(segment: TextSegment): string {
  return segment.type === "code" ? segment.lang : "";
}

function ResultBlock(props: { entry: TraceEntry; onFull: (entry: TraceEntry) => Promise<void> }) {
  return (
    <>
      <CodeBlock class={props.entry.result?.is_error ? "rd-code rd-code--error" : "rd-code"} filename={props.entry.result?.is_error ? "error" : "result"} copy scroll>
        {props.entry.text || "(empty)"}
      </CodeBlock>
      <FullButton entry={props.entry} onFull={props.onFull} />
    </>
  );
}

function ToolItem(props: { call: TraceEntry; result: TraceEntry | null; live: boolean; onFull: (entry: TraceEntry) => Promise<void> }) {
  const summary = createMemo(() => summarizeArgs(props.call.tool?.args));
  const outcome = () => {
    if (!props.result) {
      return props.live ? (
        <span class="rd-tool-state rd-tool-state--live">
          <StatusDot tone="live" />
          running
        </span>
      ) : (
        <span class="rd-tool-state rb-muted">no result</span>
      );
    }
    return props.result.result?.is_error ? (
      <Badge tone="danger">error</Badge>
    ) : (
      <span class="rd-tool-state rd-tool-state--ok">
        <Icon name="check" size={12} />
        ok
      </span>
    );
  };
  return (
    <Disclosure
      label={<span class="rb-mono rd-tool-name">{props.call.tool?.name ?? "tool"}</span>}
      summary={<span class="rb-mono">{summary()}</span>}
      muted
      meta={
        <>
          <Usage entry={props.call} />
          {outcome()}
        </>
      }
    >
      <CodeBlock class="rd-code" filename="arguments" copy scroll>
        {prettyJson(props.call.tool?.args ?? {})}
      </CodeBlock>
      <Show when={props.result} fallback={<p class="rd-pending rb-muted">{props.live ? "Waiting for the result…" : "No result was recorded for this call."}</p>}>
        {(result) => <ResultBlock entry={result()} onFull={props.onFull} />}
      </Show>
    </Disclosure>
  );
}
