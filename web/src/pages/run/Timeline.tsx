// Run trace timeline: loads the REST page, then continues over SSE from its
// last id while the run is live. Entries are paired (tool call ↔ result),
// collapsed by default and appended in animation-frame batches so long live
// runs stay smooth. Auto-follows while the reader sits at the bottom; a
// floating "Jump to live" pill appears when they scroll up.

import { Badge, Button, Callout, CodeBlock, EmptyState, Highlight, Icon, type IconName, Pane, StatusDot, type Tone } from "@stencil-hq/ui";
import { createMemo, createSignal, getOwner, Index, type JSX, Match, onCleanup, onMount, runWithOwner, Show, Switch } from "solid-js";
import { ApiError, api, runAction, streams } from "../../api/client";
import { fmtClock, fmtTimestamp, firstLine } from "../../api/format";
import { createEventStream, type EventStream } from "../../api/sse";
import type { RunState, TraceEntry } from "../../api/types";
import { FoldMark, Loading } from "../../app/kit";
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
  /** Wall columns of the reading column. */
  cols: number;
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
      lastY = window.scrollY;
    });
  };
  let scrollFrame = 0;
  let lastY = 0;
  const onScroll = () => {
    if (programmatic || scrollFrame || !props.visible) return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      // Only a scroll upwards is the reader leaving the end; the page growing under them is not.
      const up = window.scrollY < lastY;
      lastY = window.scrollY;
      const bottom = atBottom();
      if (bottom) {
        setFollowing(true);
        setUnseen(0);
      } else if (up) setFollowing(false);
    });
  };
  // The wall fits its panes to whole tiles a frame after their content changes, so the end
  // of the page moves after the scroll that chased it: while following a live run, chase it again.
  const pin = new ResizeObserver(() => {
    if (live() && following() && props.visible && !atBottom()) scrollToEnd();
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

  const status = (): { tone: Tone; label: string } => {
    if (phase() === "loading") return { tone: "neutral", label: "Loading trace" };
    if (stream()?.status() === "retrying") return { tone: "red", label: "Reconnecting" };
    if (live()) return props.state === "queued" ? { tone: "blue", label: "Queued · waiting for a slot" } : { tone: "purple", label: "Live" };
    return { tone: "neutral", label: "Run finished" };
  };
  const streaming = () => live() && props.state === "running";

  return (
    <Pane
      code="TRC"
      title="Trace"
      cols={props.cols}
      col={1}
      bleed
      class={props.visible ? undefined : "rd-off"}
      tools={
        <>
          <span class="stencil">
            {model().items.length} items · {model().toolCount} tool calls
          </span>
          <StatusDot tone={status().tone} ping={streaming()} label={status().label} />
        </>
      }
      foot={
        phase() === "ready" && model().items.length > 0 ? (
          <>
            <span>{live() ? "Streaming" : `End of trace · ${props.state}`}</span>
            <span>Times are UTC</span>
          </>
        ) : undefined
      }
    >
      <Switch>
        <Match when={phase() === "error"}>
          <div class="tr-fault">
            <Callout tone="red" lead="Trace unavailable.">
              <span class="mono">{error()}</span>
            </Callout>
          </div>
        </Match>
        <Match when={phase() === "loading"}>
          <Loading lines={8} />
        </Match>
        <Match when={model().items.length === 0}>
          <EmptyState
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
          <ol class="tr-list" aria-label="Trace">
            <Index each={model().items}>{(item) => <TraceRow item={item()} live={live()} onFull={expandFull} />}</Index>
          </ol>
        </Match>
      </Switch>

      <Show when={props.visible && live() && !following()}>
        <button type="button" class="console-pill" onClick={scrollToEnd}>
          <StatusDot tone="purple" ping />
          Jump to live
          <Show when={unseen() > 0}>
            <span class="console-pill-count">{unseen()} new</span>
          </Show>
          <Icon name="arrow-down" size={14} aria-hidden="true" />
        </button>
      </Show>
    </Pane>
  );
}

// ─── Rows ───

const KIND_ICON: Record<TraceEntry["kind"], IconName> = {
  prompt: "message",
  assistant: "sparkle",
  thinking: "more",
  tool_call: "wrench",
  tool_result: "terminal",
  model_change: "cpu",
  note: "info",
  error: "alert",
};

type OnFull = (entry: TraceEntry) => Promise<void>;

function TraceRow(props: { item: TraceItem; live: boolean; onFull: OnFull }) {
  const head = () => (props.item.type === "tool" ? props.item.call : props.item.entry);
  const kind = () => head().kind;
  const isSeparator = () => kind() === "model_change" || (kind() === "note" && !(head().text ?? "").includes("\n"));
  return (
    <li
      class="tr-item"
      classList={{
        "is-rule": isSeparator(),
        "is-fault": kind() === "error" || (props.item.type === "tool" && props.item.result?.result?.is_error === true),
      }}
      data-kind={kind()}
    >
      <time class="tr-time" datetime={head().ts} title={`${fmtTimestamp(head().ts)} UTC`}>
        {fmtClock(head().ts)}
      </time>
      <span class="tr-node" aria-hidden="true">
        <Icon name={KIND_ICON[kind()]} size={12} />
      </span>
      <div class="tr-body">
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
            <Fold label="Thinking" summary={firstLine(head().text, 200) || "…"}>
              <pre class="tr-text is-quiet">{head().text}</pre>
              <FullButton entry={head()} onFull={props.onFull} />
            </Fold>
          </Match>
          <Match when={kind() === "model_change"}>
            <span class="tr-rule-text">
              Model <b class="mono">{head().model ?? "unknown"}</b>
            </span>
          </Match>
          <Match when={kind() === "note" && isSeparator()}>
            <span class="tr-rule-text">{head().text}</span>
          </Match>
          <Match when={kind() === "note"}>
            <Fold label="Note" summary={firstLine(head().text, 200)}>
              <pre class="tr-text is-quiet">{head().text}</pre>
            </Fold>
          </Match>
          <Match when={kind() === "error"}>
            <Callout tone="red" lead="Error.">
              <pre class="tr-text">{head().text}</pre>
            </Callout>
          </Match>
          <Match when={kind() === "tool_result"}>
            <Fold label="Result" summary={firstLine(head().text, 200)} fault={head().result?.is_error}>
              <ResultBlock entry={head()} onFull={props.onFull} />
            </Fold>
          </Match>
        </Switch>
      </div>
    </li>
  );
}

/** A folded trace row. The body is built on first open: a long trace holds thousands of these. */
function Fold(props: { label: JSX.Element; summary: JSX.Element; fault?: boolean; meta?: JSX.Element; children: JSX.Element }) {
  const [open, setOpen] = createSignal(false);
  return (
    <div class="tr-fold" classList={{ "is-open": open() }}>
      <button type="button" class="tr-fold-head" aria-expanded={open()} onClick={() => setOpen(!open())}>
        <FoldMark open={open()} />
        <span class="tr-fold-label" classList={{ "is-fault": props.fault }}>
          {props.label}
        </span>
        <span class="tr-fold-summary">{props.summary}</span>
        <Show when={props.meta}>
          <span class="tr-fold-meta">{props.meta}</span>
        </Show>
      </button>
      <Show when={open()}>
        <div class="tr-fold-body">{props.children}</div>
      </Show>
    </div>
  );
}

function FullButton(props: { entry: TraceEntry; onFull: OnFull }) {
  const [busy, setBusy] = createSignal(false);
  return (
    <Show when={props.entry.truncated}>
      <Button
        size="sm"
        variant="ghost"
        busy={busy()}
        icon="arrow-down"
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
  return (
    <Show when={props.entry.usage}>
      {(u) => (
        <span class="tr-usage" title="Tokens in / out and cost for this model turn">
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

function PromptItem(props: { entry: TraceEntry; onFull: OnFull }) {
  const [open, setOpen] = createSignal(false);
  const lines = createMemo(() => (props.entry.text ?? "").split("\n").length);
  return (
    <div class="tr-prompt">
      <div class="tr-prompt-head">
        <span class="stencil">Prompt</span>
        <Show when={props.entry.truncated && props.entry.full_length}>
          <span class="stencil">{fmtSize(props.entry.full_length!)}</span>
        </Show>
      </div>
      <pre class="tr-text" classList={{ "is-clamped": !open() && lines() > PROMPT_LINES }}>
        {props.entry.text}
      </pre>
      <Show when={lines() > PROMPT_LINES || props.entry.truncated}>
        <div class="tr-keys">
          <Show when={lines() > PROMPT_LINES}>
            <Button size="sm" variant="ghost" aria-expanded={open()} onClick={() => setOpen(!open())}>
              {open() ? "Collapse" : `Show all ${lines()} lines`}
            </Button>
          </Show>
          <FullButton entry={props.entry} onFull={props.onFull} />
        </div>
      </Show>
    </div>
  );
}

function AssistantItem(props: { entry: TraceEntry; onFull: OnFull }) {
  const segments = createMemo(() => segmentText(props.entry.text ?? ""));
  return (
    <div class="tr-assistant">
      <Index each={segments()}>
        {(segment) => (
          <Show
            when={segment().type === "code"}
            fallback={
              <p class="tr-text tr-prose">
                <Index each={inlineCode(segment().text)}>
                  {(part) => (
                    <Show when={part().code} fallback={part().text}>
                      <code class="console-code">{part().text}</code>
                    </Show>
                  )}
                </Index>
              </p>
            }
          >
            <CodeBlock class="console-code-scroll" filename={codeLang(segment()) || undefined} copy={segment().text}>
              {segment().text}
            </CodeBlock>
          </Show>
        )}
      </Index>
      <Show when={props.entry.usage || props.entry.truncated}>
        <div class="tr-keys">
          <Usage entry={props.entry} />
          <FullButton entry={props.entry} onFull={props.onFull} />
        </div>
      </Show>
    </div>
  );
}

function codeLang(segment: TextSegment): string {
  return segment.type === "code" ? segment.lang : "";
}

function ResultBlock(props: { entry: TraceEntry; onFull: OnFull }) {
  return (
    <>
      <CodeBlock
        class={props.entry.result?.is_error ? "console-code-scroll rd-code-fault" : "console-code-scroll"}
        filename={props.entry.result?.is_error ? "error" : "result"}
        copy={props.entry.text ?? ""}
      >
        {props.entry.text || "(empty)"}
      </CodeBlock>
      <FullButton entry={props.entry} onFull={props.onFull} />
    </>
  );
}

function ToolItem(props: { call: TraceEntry; result: TraceEntry | null; live: boolean; onFull: OnFull }) {
  const summary = createMemo(() => summarizeArgs(props.call.tool?.args));
  const args = createMemo(() => prettyJson(props.call.tool?.args ?? {}));
  return (
    <Fold
      label={<span class="mono">{props.call.tool?.name ?? "tool"}</span>}
      summary={<span class="mono">{summary()}</span>}
      fault={props.result?.result?.is_error}
      meta={
        <>
          <Usage entry={props.call} />
          <Switch fallback={<span class="tr-outcome">ok</span>}>
            <Match when={!props.result && props.live}>
              <span class="tr-outcome is-live">
                <StatusDot tone="purple" />
                running
              </span>
            </Match>
            <Match when={!props.result}>
              <span class="tr-outcome">no result</span>
            </Match>
            <Match when={props.result?.result?.is_error}>
              <Badge tone="red">error</Badge>
            </Match>
          </Switch>
        </>
      }
    >
      <CodeBlock class="console-code-scroll" filename="arguments" copy={args()}>
        <Highlight code={args()} />
      </CodeBlock>
      <Show when={props.result} fallback={<p class="tr-pending">{props.live ? "Waiting for the result…" : "No result was recorded for this call."}</p>}>
        {(result) => <ResultBlock entry={result()} onFull={props.onFull} />}
      </Show>
    </Fold>
  );
}
