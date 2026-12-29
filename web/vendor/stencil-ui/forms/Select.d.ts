import type { JSX } from 'solid-js';
/** Props for {@link Select}; `class` lands on the well, everything else on the `<select>`. */
export interface SelectProps extends JSX.SelectHTMLAttributes<HTMLSelectElement> {
    error?: boolean;
}
/** A native select dressed as a well, with a square chevron cell. */
export declare function Select(props: SelectProps): JSX.Element;
