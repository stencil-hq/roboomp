import { type JSX } from 'solid-js';
/** One tab of a {@link Tabs} rail. */
export interface TabItem<T extends string> {
    id: T;
    label: string;
    /** Tally printed in mono after the label. */
    count?: number;
}
/** Props for {@link Tabs}. */
export interface TabsProps<T extends string> {
    items: TabItem<T>[];
    value: T;
    onChange: (value: T) => void;
    'aria-label': string;
    class?: string;
}
/**
 * A rail of tabs over a seam, the chosen one marked by a measured underline bar
 * that slides between them. Roving focus with Arrow/Home/End keys.
 */
export declare function Tabs<T extends string>(props: TabsProps<T>): JSX.Element;
