import type { JSX } from 'solid-js';
/** Props for {@link Input}; `class` lands on the well, everything else on the `<input>`. */
export interface InputProps extends Omit<JSX.InputHTMLAttributes<HTMLInputElement>, 'prefix'> {
    error?: boolean;
    /** Leading plate: a unit, a scheme, a glyph. */
    prefix?: JSX.Element;
    /** Trailing plate: usually the unit of the value. */
    suffix?: JSX.Element;
    /** Shortcut printed on a trailing keycap. */
    kbd?: string;
}
/** A one-line recessed well for typed values, with optional unit plates and a shortcut keycap. */
export declare function Input(props: InputProps): JSX.Element;
