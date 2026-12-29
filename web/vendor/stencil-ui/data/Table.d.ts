import { type ComponentProps } from 'solid-js';
/** Props for {@link Table}; everything but `dense` lands on the `<table>`. */
export type TableProps = {
    /** Tightens rows from 2.625rem to 2rem. */
    dense?: boolean;
} & ComponentProps<'table'>;
/**
 * Dense plate table inside its own scroll frame, so a wide table scrolls sideways there and never moves the page.
 * Set `--table-max-h` on an ancestor to cap the height: the header row and group rows then stay pinned while rows scroll.
 */
export declare function Table(props: TableProps): import("solid-js").JSX.Element;
/** Props for {@link Th}; the rest lands on the `<th>`. */
export type ThProps = {
    /** Right-aligns the header over a numeric column. */
    num?: boolean;
    /** Current order of a sortable column; giving it (or `onSort`) turns the header into a button. */
    sort?: 'asc' | 'desc' | 'none';
    /** Called when the header is pressed; the caller decides the next order. */
    onSort?: () => void;
} & ComponentProps<'th'>;
/** Stencilled header cell; sortable columns get a button, a square pointer and `aria-sort`. */
export declare function Th(props: ThProps): import("solid-js").JSX.Element;
/** Props for {@link Td}; the rest lands on the `<td>`. */
export type TdProps = {
    /** Narrow index column in mono, ink-3. */
    idx?: boolean;
    /** Machine string: ids, hashes, timestamps. */
    mono?: boolean;
    /** Right-aligned tabular figure. */
    num?: boolean;
    /** The cell a row is known by: ink, weight 500. */
    primary?: boolean;
    /** Change printed after the cell's content with its sign: blue when positive, red when negative. */
    delta?: number | undefined;
    /** Free text (a note, a reason, a message): the cell wraps on word boundaries and its row hangs from the first line. */
    wrap?: boolean;
} & ComponentProps<'td'>;
/** Body cell with index, mono, numeric and primary lettering, and an optional signed delta. */
export declare function Td(props: TdProps): import("solid-js").JSX.Element;
/** Props for {@link Tr}; the rest lands on the `<tr>`. */
export type TrProps = {
    /** Marks the row with a checker wash and a lit square in its first cell: blue, or the row's own `tone-*` class. */
    selected?: boolean;
} & ComponentProps<'tr'>;
/** Table row; hairline below, wash on hover. */
export declare function Tr(props: TrProps): import("solid-js").JSX.Element;
/** Props for {@link TableGroup}. */
export interface TableGroupProps {
    /** Name of the group of rows that follows. */
    label: string;
    /** Number of rows in the group, printed in mono after the label. */
    count?: number;
}
/** Stencilled group header row across every column; stays pinned under the header while its rows scroll. */
export declare function TableGroup(props: TableGroupProps): import("solid-js").JSX.Element;
