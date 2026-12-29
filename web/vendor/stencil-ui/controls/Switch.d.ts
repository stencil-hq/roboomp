import type { Tone } from '../dither';
/** Props for {@link Switch}. */
export interface SwitchProps {
    checked: boolean;
    onChange: (checked: boolean) => void;
    /** Text beside the switch; it is also the accessible name. */
    label?: string;
    /** Accessible name for a switch shown without a visible `label`. */
    'aria-label'?: string;
    /** Colour of the lit state. Default `blue`. */
    tone?: Tone;
    disabled?: boolean;
}
/** A square two-position switch: the knob slides and lights in its tone when on. */
export declare function Switch(props: SwitchProps): import("solid-js").JSX.Element;
