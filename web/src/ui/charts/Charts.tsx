import { createMemo, createSignal, createUniqueId, For, type JSX, Show } from "solid-js";
import { createWidth } from "../util";

// Cyanotype palette (fixed; canvas/SVG cannot follow CSS flavors per pixel).
export type ChartTone = "cyan" | "danger" | "neutral" | "signal";

export const PALETTE: Record<ChartTone, { fill: string; line: string }> = {
  cyan: { fill: "#1e7fa6", line: "#75deff" },
  danger: { fill: "#7a2a1f", line: "#f4644a" },
  neutral: { fill: "#2e2e2e", line: "#666666" },
  signal: { fill: "#553584", line: "#a86af4" },
};

const CAP = 2;
const AXIS_H = 18;

/** 2px checker pattern defs, one per tone, ids prefixed by `uid`. */
function DitherDefs(props: { uid: string; tones: ChartTone[] }) {
  return (
    <defs>
      <For each={props.tones}>
        {(tone) => (
          <pattern id={`${props.uid}-${tone}`} width="2" height="2" patternUnits="userSpaceOnUse">
            <rect width="1" height="1" fill={PALETTE[tone].fill} />
            <rect x="1" y="1" width="1" height="1" fill={PALETTE[tone].fill} />
          </pattern>
        )}
      </For>
    </defs>
  );
}

/** Rounds `max` up to a friendly axis bound. */
export function niceMax(max: number): number {
  if (max <= 0) return 1;
  const exp = 10 ** Math.floor(Math.log10(max));
  for (const step of [1, 2, 2.5, 5, 10]) {
    if (max <= step * exp) return step * exp;
  }
  return 10 * exp;
}

interface Tip {
  x: number;
  y: number;
  text: string;
}

function ChartTip(props: { tip: Tip | null }) {
  return (
    <Show when={props.tip}>
      {(tip) => (
        <div class="rb-chart-tip" role="presentation" style={{ "--rb-tip-x": `${tip().x}px`, "--rb-tip-y": `${tip().y}px` }}>
          {tip().text}
        </div>
      )}
    </Show>
  );
}

// ─── Stacked bars ───

export interface StackSeries {
  name: string;
  tone: ChartTone;
}

export interface StackDatum {
  label: string;
  /** One value per series, bottom to top. */
  values: number[];
}

export interface StackedBarChartProps {
  series: StackSeries[];
  data: StackDatum[];
  height?: number;
  /** Show every n-th x label (default: fit ~8 labels). */
  labelEvery?: number;
  /** Tooltip text for a column (may span lines with `\n`). */
  tip?: (datum: StackDatum, index: number) => string;
  /** Accessible summary. */
  label: string;
  legend?: boolean;
}

/**
 * Column chart where each column stacks one square segment per series. Each
 * whole column is the hover target (zero columns still tip).
 */
export function StackedBarChart(props: StackedBarChartProps) {
  const [host, setHost] = createSignal<HTMLDivElement>();
  const width = createWidth(host);
  const [hover, setHover] = createSignal<number | null>(null);
  const uid = createUniqueId();
  const height = () => props.height ?? 160;
  const plotH = () => height() - AXIS_H;
  const max = createMemo(() => niceMax(Math.max(0, ...props.data.map((d) => d.values.reduce((a, b) => a + b, 0)))));
  const geometry = createMemo(() => {
    const n = Math.max(1, props.data.length);
    const slot = width() / n;
    const gap = slot > 10 ? Math.max(2, Math.round(slot * 0.28)) : 1;
    return { slot, bar: Math.max(1, Math.floor(slot - gap)) };
  });
  const every = () => props.labelEvery ?? Math.max(1, Math.ceil(props.data.length / 8));
  const tones = createMemo(() => [...new Set(props.series.map((s) => s.tone))]);

  const tip = createMemo<Tip | null>(() => {
    const index = hover();
    if (index === null) return null;
    const datum = props.data[index];
    if (!datum) return null;
    const total = datum.values.reduce((a, b) => a + b, 0);
    const text = props.tip
      ? props.tip(datum, index)
      : `${datum.label}\n${props.series.map((s, i) => `${s.name} ${datum.values[i] ?? 0}`).join("\n")}`;
    const y = plotH() - Math.round((total / max()) * plotH());
    return { x: geometry().slot * index + geometry().slot / 2, y: Math.min(y, plotH() - 4), text };
  });

  return (
    <div class="rb-chart" ref={setHost}>
      <Show when={props.legend}>
        <div class="rb-chart-legend" aria-hidden="true">
          <For each={props.series}>
            {(s) => (
              <span>
                <i class={`rb-chart-swatch rb-chart-swatch--${s.tone}`} />
                {s.name}
              </span>
            )}
          </For>
        </div>
      </Show>
      <Show when={width() > 0}>
        <svg width={width()} height={height()} role="img" aria-label={props.label}>
          <DitherDefs uid={uid} tones={tones()} />
          <line class="rb-chart-grid" x1="0" x2={width()} y1={0.5} y2={0.5} />
          <line class="rb-chart-grid" x1="0" x2={width()} y1={Math.round(plotH() / 2) + 0.5} y2={Math.round(plotH() / 2) + 0.5} />
          <line class="rb-chart-grid" x1="0" x2={width()} y1={plotH() + 0.5} y2={plotH() + 0.5} />
          <text class="rb-chart-axis" x={width()} y={11} text-anchor="end">
            {max()}
          </text>
          <For each={props.data}>
            {(datum, i) => {
              const x = () => Math.round(geometry().slot * i() + (geometry().slot - geometry().bar) / 2);
              const segments = () => {
                let base = plotH();
                const out: { y: number; h: number; tone: ChartTone }[] = [];
                datum.values.forEach((value, s) => {
                  if (value <= 0) return;
                  const h = Math.max(CAP + 1, Math.round((value / max()) * plotH()));
                  base -= h;
                  out.push({ y: base, h, tone: props.series[s]?.tone ?? "cyan" });
                });
                return out;
              };
              const lit = () => hover() === i();
              return (
                <g>
                  <For each={segments()}>
                    {(seg) => (
                      <>
                        <rect x={x()} y={seg.y} width={geometry().bar} height={seg.h} fill={lit() ? PALETTE[seg.tone].fill : `url(#${uid}-${seg.tone})`} />
                        <rect x={x()} y={seg.y} width={geometry().bar} height={CAP} fill={PALETTE[seg.tone].line} />
                      </>
                    )}
                  </For>
                  <Show when={i() % every() === 0}>
                    <text class="rb-chart-axis" x={x()} y={height() - 3}>
                      {datum.label}
                    </text>
                  </Show>
                  <rect
                    class="rb-chart-hit"
                    x={geometry().slot * i()}
                    y="0"
                    width={geometry().slot}
                    height={plotH()}
                    onPointerEnter={() => setHover(i())}
                    onPointerLeave={() => setHover(null)}
                  />
                </g>
              );
            }}
          </For>
        </svg>
      </Show>
      <ChartTip tip={tip()} />
    </div>
  );
}

// ─── Single-series bars ───

export interface BarDatum {
  label: string;
  value: number;
  tone?: ChartTone;
}

export interface BarChartProps {
  data: BarDatum[];
  height?: number;
  max?: number;
  labelEvery?: number;
  valueFormat?: (value: number) => string;
  tip?: (datum: BarDatum, index: number) => string;
  label: string;
}

export function BarChart(props: BarChartProps) {
  const fmt = (value: number) => (props.valueFormat ? props.valueFormat(value) : String(value));
  const tones = createMemo(() => [...new Set(props.data.map((d) => d.tone ?? "cyan"))]);
  return (
    <StackedBarChart
      label={props.label}
      height={props.height}
      labelEvery={props.labelEvery}
      series={tones().map((tone) => ({ name: tone, tone }))}
      data={props.data.map((d) => ({ label: d.label, values: tones().map((tone) => ((d.tone ?? "cyan") === tone ? d.value : 0)) }))}
      tip={(_, i) => {
        const datum = props.data[i];
        return props.tip ? props.tip(datum, i) : `${datum.label} · ${fmt(datum.value)}`;
      }}
    />
  );
}

// ─── Sparkline ───

export interface SparklineProps {
  data: number[];
  tone?: ChartTone;
  height?: number;
  label: string;
}

/** Compact square-bar trend for Stat trends and table cells. */
export function Sparkline(props: SparklineProps): JSX.Element {
  const [host, setHost] = createSignal<HTMLDivElement>();
  const width = createWidth(host);
  const uid = createUniqueId();
  const tone = () => props.tone ?? "cyan";
  const height = () => props.height ?? 30;
  const max = () => Math.max(1, ...props.data);
  const slot = () => width() / Math.max(1, props.data.length);
  return (
    <div class="rb-chart" ref={setHost}>
      <Show when={width() > 0}>
        <svg width={width()} height={height()} role="img" aria-label={props.label}>
          <DitherDefs uid={uid} tones={[tone()]} />
          <For each={props.data}>
            {(value, i) => {
              const h = () => (value > 0 ? Math.max(CAP, Math.round((value / max()) * height())) : 1);
              const x = () => Math.round(slot() * i());
              const w = () => Math.max(1, Math.floor(slot()) - 1);
              return (
                <>
                  <rect x={x()} y={height() - h()} width={w()} height={h()} fill={value > 0 ? `url(#${uid}-${tone()})` : PALETTE.neutral.fill} />
                  <Show when={value > 0}>
                    <rect x={x()} y={height() - h()} width={w()} height={Math.min(CAP, h())} fill={PALETTE[tone()].line} />
                  </Show>
                </>
              );
            }}
          </For>
        </svg>
      </Show>
    </div>
  );
}
