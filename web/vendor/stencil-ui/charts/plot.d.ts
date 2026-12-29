import type { Frame } from '../dither/surface';
/** Render style of every chart: the signature dither, chunky pixels, or bare wire. */
export type Variant = 'dither' | 'pixel' | 'wire';
declare const variant: import("solid-js").Accessor<Variant>, setVariant: import("solid-js").Setter<Variant>;
export { 
/** Switches every chart in the lab to another render style. */
setVariant, 
/** Lab-wide chart render style. */
variant, };
/** Padding around a plot, in design px. */
export interface Padding {
    top: number;
    right: number;
    bottom: number;
    left: number;
}
/** A plot area snapped to whole dither cells, in device px. */
export interface Plot {
    x: number;
    y: number;
    w: number;
    h: number;
    /** Dither cells across and down. */
    cols: number;
    rows: number;
    /** Edge of one dither cell. */
    cell: number;
    /** Device px per design px. */
    unit: number;
}
/** Places the plot inside the canvas and snaps it to the dither cell of `style`. */
export declare function layoutPlot(f: Frame, pad: Padding, style: Variant): Plot;
/** Draws `steps` + 1 horizontal rules across the plot: dashed hairlines, solid in the pixel style and on the floor. */
export declare function rules(ctx: CanvasRenderingContext2D, plot: Plot, steps: number, color: string, style: Variant): void;
/** Sets up the context for chart lettering of `size` design px. */
export declare function lettering(ctx: CanvasRenderingContext2D, plot: Plot, color: string, align: CanvasTextAlign, baseline: CanvasTextBaseline, size?: number): void;
