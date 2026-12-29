import type { Tone } from '../dither/ink';
import { type ChartProps } from './ChartFigure';
/** One stacked layer of a {@link StackedAreaChart}. */
export interface StackSeries {
    name: string;
    data: readonly number[];
    /** Defaults to blue, purple, neutral in series order. */
    tone?: Tone;
}
/** Props for {@link StackedAreaChart}. */
export interface StackedAreaChartProps extends ChartProps {
    /** Layers, bottom first; each as long as `xLabels`. */
    series: readonly StackSeries[];
    /** One label per sample; dense labels are thinned to fit. */
    xLabels: readonly (string | number)[];
    /** Top of the value axis; defaults to a round number above the tallest stack. */
    yMax?: number;
    /** Formats axis ticks and tooltip values. */
    yFormat?: (value: number) => string;
    /** Show the legend under the plot. Default false. */
    legend?: boolean;
}
/**
 * Stacked area chart in ordered dither: each layer is densest under its own
 * curve and thins toward the layer below, with a hard bright line on top.
 * Hover snaps a guide to the nearest sample and opens the glass readout.
 */
export declare function StackedAreaChart(props: StackedAreaChartProps): import("solid-js").JSX.Element;
