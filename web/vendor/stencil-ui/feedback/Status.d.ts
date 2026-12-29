import { type JSX } from 'solid-js';
import type { Tone } from '../dither';
import { type IconName } from '../icons';
/** Props of `StatusDot`: tone, mechanical blink, and an optional visible label. */
export type StatusDotProps = {
    tone: Tone;
    ping?: boolean;
    label?: string;
};
/** Lit square status light, optionally labelled. */
export declare function StatusDot(props: StatusDotProps): JSX.Element;
/** Props of `StatusPage`: the signage code, title, body copy and recovery actions. */
export type StatusPageProps = {
    code: string;
    title: string;
    actions?: JSX.Element;
    children?: JSX.Element;
};
/** Full-area status view (404, error, offline) with a signage-scale code. */
export declare function StatusPage(props: StatusPageProps): JSX.Element;
/** Props of `EmptyState`: pictogram, title, body copy and one action. */
export type EmptyStateProps = {
    icon?: IconName;
    title: string;
    action?: JSX.Element;
    children?: JSX.Element;
};
/** Quiet placeholder for a list or pane that has nothing to show. */
export declare function EmptyState(props: EmptyStateProps): JSX.Element;
