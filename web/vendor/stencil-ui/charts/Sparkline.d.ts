import { type Tone } from '../dither/ink';
import { type ChartProps } from './ChartFigure';
/** Props for {@link Sparkline}. */
export interface SparklineProps extends ChartProps {
    data: readonly number[];
    /** Default blue. */
    tone?: Tone;
    /** Reading lettered in the top right corner. */
    value?: string;
}
/**
 * Axis-less dithered trend for a stat tile: a fill that is dense under the
 * curve and gone by the floor, a bright line, and a square on the latest sample.
 */
export declare function Sparkline(props: SparklineProps): import("solid-js").JSX.Element;
