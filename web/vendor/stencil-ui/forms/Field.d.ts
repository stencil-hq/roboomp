import type { JSX } from 'solid-js';
/** Props for {@link Field}. */
export interface FieldProps {
    label: string;
    /** Id of the control; generated and handed to the control when omitted. */
    for?: string;
    helper?: JSX.Element;
    /** Fault line; replaces the helper and marks the control invalid. */
    error?: string | undefined;
    optional?: boolean;
    children: JSX.Element;
}
/** A labelled slot for one control, with its helper or fault line wired up for assistive tech. */
export declare function Field(props: FieldProps): JSX.Element;
