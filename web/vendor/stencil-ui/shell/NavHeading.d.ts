import { type JSX } from 'solid-js';
/** Props for {@link NavHeading}; other `<div>` attributes pass through. */
export type NavHeadingProps = {
    /** A small control on the heading's right edge, e.g. an add key. */
    action?: JSX.Element;
} & JSX.HTMLAttributes<HTMLDivElement>;
/** Stencilled heading over a group of sidebar rows, with an optional action on its right. */
export declare function NavHeading(props: NavHeadingProps): JSX.Element;
