import { type Accessor } from 'solid-js';
/** Options for {@link createTileRows}. */
export interface TileRowsOptions {
    /** Measure only while this holds; a plate with a fixed height has nothing to fit. */
    when?: Accessor<boolean>;
}
/**
 * Fits a content-sized plate to the wall module: reports how many whole tiles
 * tall the plate must be to hold its content, so it can span that many rows
 * and every plate below it still lands on a seam. `Pane` without `rows` does
 * this itself; use it for any other direct child of a `Wall`:
 *
 *     let plate: HTMLDivElement | undefined;
 *     const rows = createTileRows(() => plate);
 *     <div ref={plate} style={{ '--tile-cols': 6, '--tile-rows': rows() }}>…</div>
 *
 * The count is kept current as the content, the fonts or the module change.
 * Hand the same count to a neighbour (`<Pane rows={rows()}>`) to end both on
 * one seam.
 *
 * The plate must be a column whose in-flow children are HTML elements at their
 * natural height (spare room goes to auto margins or `justify-content`, never
 * to a stretched child); decoration is SVG or a pseudo-element. Its margins,
 * padding and row gap are counted. Reports `undefined` wherever there are no
 * tile rows to fit (the compact wall, a plate outside a wall): the plate then
 * keeps its natural height.
 */
export declare function createTileRows(plate: () => HTMLElement | undefined, options?: TileRowsOptions): Accessor<number | undefined>;
