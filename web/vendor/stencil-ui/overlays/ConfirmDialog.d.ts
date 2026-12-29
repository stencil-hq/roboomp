import { type JSX } from 'solid-js';
/** Props for {@link ConfirmDialog}. */
export interface ConfirmDialogProps {
    /** Whether the dialog is shown. */
    open: boolean;
    /** Requested by the cancel key, Escape, the scrim, and right after `onConfirm`. */
    onClose: () => void;
    /** Runs when the confirm key is pressed (or Enter in the typed-text field); the dialog then closes. */
    onConfirm: () => void;
    /** The question, e.g. `Delete workspace?`. */
    title: string;
    /** Legend of the confirm key: the verb, e.g. `Delete workspace`. */
    confirmLabel: string;
    /** Legend of the key that backs out. Default `Cancel`; name it when the action itself is a cancellation (`Keep email`). */
    cancelLabel?: string;
    /** `red` for destructive actions: hazard band, `danger` confirm key. */
    tone?: 'red';
    /** Text the user has to type exactly before the confirm key arms. */
    requireText?: string;
    /** What will happen, in a sentence or two. */
    children?: JSX.Element;
}
/**
 * A `Modal` that asks before something consequential: a cancel key and one confirm key.
 * Focus starts on the cancel key, or in the typed-text field when `requireText` is set.
 */
export declare function ConfirmDialog(props: ConfirmDialogProps): JSX.Element;
