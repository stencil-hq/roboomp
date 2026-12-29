import { type JSX } from 'solid-js';
/** Props for {@link Facts}. */
export interface FactsProps {
    /** One row per fact; `mono` sets a machine value (id, hash, timestamp) in mono. */
    items: {
        label: string;
        value: JSX.Element;
        mono?: boolean;
    }[];
    /** Rows side by side in two columns where there is room (default 1). */
    columns?: 1 | 2;
}
/** A facts sheet: stencilled labels beside their values, one hairline per row. */
export declare function Facts(props: FactsProps): JSX.Element;
