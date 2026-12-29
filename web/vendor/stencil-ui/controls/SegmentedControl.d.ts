import { type JSX } from 'solid-js';
import { type IconName } from '../icons';
/** One option of a {@link SegmentedControl}. */
export interface SegmentedItem<T extends string> {
    id: T;
    label: string;
    /** Tally printed in mono after the label. */
    count?: number;
    /** Icon before the label. */
    icon?: IconName;
}
/** Props for {@link SegmentedControl}. */
export interface SegmentedControlProps<T extends string> {
    items: SegmentedItem<T>[];
    value: T;
    onChange: (value: T) => void;
    /** Height: `--h-sm` or `--h-md` (default). */
    size?: 'sm' | 'md';
    'aria-label': string;
    class?: string;
}
/**
 * A row of flush keys where exactly one is down, under a measured thumb that
 * slides between them. A radio group with roving focus and Arrow/Home/End keys.
 */
export declare function SegmentedControl<T extends string>(props: SegmentedControlProps<T>): JSX.Element;
