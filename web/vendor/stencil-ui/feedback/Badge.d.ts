import { type JSX } from 'solid-js';
import type { Tone } from '../dither';
/** Props of `Badge`: tone, optional lit pip, and mono for machine values. */
export type BadgeProps = {
    tone?: Tone;
    dot?: boolean;
    mono?: boolean;
} & JSX.HTMLAttributes<HTMLSpanElement>;
/** Rectangular stencilled plate that names a state in its tone. */
export declare function Badge(props: BadgeProps): JSX.Element;
/** Props of `Chip`: optional mono count and the lit selected state. */
export type ChipProps = {
    count?: number;
    selected?: boolean;
} & JSX.ButtonHTMLAttributes<HTMLButtonElement>;
/** Keyword plate; a key when it has an `onClick`, otherwise a plain span. */
export declare function Chip(props: ChipProps): JSX.Element;
