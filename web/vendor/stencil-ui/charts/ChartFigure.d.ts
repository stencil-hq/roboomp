import { type JSX } from 'solid-js';
import { type Inks, type Tone } from '../dither/ink';
import type { Surface, SurfaceOptions } from '../dither/surface';
import type { Variant } from './plot';
/** Props every chart shares. */
export interface ChartProps {
    /** Render style; follows the lab-wide `variant()` when omitted. */
    variant?: Variant;
    /** Height in design px. In a column flex container the chart grows from it to fill the free space. */
    height?: number;
    class?: string;
    /** Accessible name of the figure. */
    label: string;
}
/** One entry of a chart legend. */
export interface LegendEntry {
    name: string;
    tone: Tone;
}
/** Sparkle cadence of a dithered chart: 8 frames a second, still under reduced motion. */
export declare const TWINKLE: SurfaceOptions;
/** Tone of the `index`-th series or share when it names none: blue, then purple, then neutral. Red is never assigned. */
export declare function toneAt(tone: Tone | undefined, index: number): Tone;
/**
 * Inks for a canvas where it stands: the polarity pinned by an enclosing
 * `.is-dark` / `.is-light`, else the current theme. Call it inside `draw`
 * with `ctx.canvas` instead of `inksFor(theme())`.
 */
export declare function inksOn(canvas: Element): Inks;
/**
 * Repaints `surface` on a theme flip and whenever a signal or prop read by
 * `deps` changes (return them in an array). Resizes and coming into view are
 * already the surface's own business.
 */
export declare function repaintOn(surface: Surface, deps?: () => unknown): void;
/** Props for {@link ChartFigure}. */
export interface ChartFigureProps {
    label: string;
    class: string | undefined;
    /** Height in design px. */
    height: number;
    /** Ref callback of the surface that draws the figure. */
    canvas: (canvas: HTMLCanvasElement) => void;
    hover: {
        bind: (element: HTMLElement) => void;
        overlay: () => JSX.Element;
    };
    legend?: readonly LegendEntry[] | undefined;
}
/** The DOM around every chart canvas: sized root, pointer stage with the glass tooltip, optional legend. */
export declare function ChartFigure(props: ChartFigureProps): JSX.Element;
