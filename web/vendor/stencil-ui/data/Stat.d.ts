import { type ComponentProps, type JSX } from 'solid-js';
import type { Tone } from '../dither';
/** Props for {@link Stat}. */
export interface StatProps {
    /** What is measured, stencilled above the figure: `Median solve time`. */
    label: string;
    /** The headline figure, already formatted. */
    value: JSX.Element;
    /** Unit set in mono after the figure: `ms`, `/ day`. */
    unit?: string;
    /** Change against the previous period, already signed: `+13.5%`. */
    delta?: string;
    /** Tone of the delta plate (default `neutral`). */
    tone?: Tone;
    /** One quiet line under the figure saying what it is out of or over: `of 2,486 accounts`. Clips with an ellipsis. */
    detail?: JSX.Element;
    /** Slot that runs edge to edge under the figure; sized for a `Sparkline`. */
    trend?: JSX.Element;
}
/** An instrument readout: stencilled label, one large figure with its unit, a delta plate, a line of detail and an optional trend. */
export declare function Stat(props: StatProps): JSX.Element;
/** Props for {@link StatGroup}; everything lands on the `<div>`. */
export type StatGroupProps = ComponentProps<'div'>;
/** Lays {@link Stat}s out as adjacent tiles divided by hairlines; the row wraps when it runs out of width. */
export declare function StatGroup(props: StatGroupProps): JSX.Element;
