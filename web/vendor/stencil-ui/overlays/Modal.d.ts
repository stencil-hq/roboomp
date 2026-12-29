import { type JSX } from 'solid-js';
/** Props for {@link ModalStage}. */
export type ModalStageProps = JSX.HTMLAttributes<HTMLDivElement>;
/**
 * Wrapper for pages without a `Shell`: its content steps back a hair while a `Modal`,
 * `Sheet` or `ConfirmDialog` is open. Keep `position: fixed` bars outside it.
 */
export declare function ModalStage(props: ModalStageProps): JSX.Element;
/** The strip at the foot of a dialog or sheet; renders nothing when it is given no keys. */
export declare function ActionStrip(props: {
    children: JSX.Element;
}): JSX.Element;
/** Props for {@link Modal}. */
export interface ModalProps {
    /** Whether the dialog is shown. */
    open: boolean;
    /** Requested by Escape, a press on the scrim, or the close key. */
    onClose: () => void;
    /** Heading; also the dialog's accessible name. */
    title: string;
    /** Stencilled plate lettering above the title. */
    eyebrow?: string;
    /** Keys for the actions strip at the foot, right-aligned. */
    actions?: JSX.Element;
    /** Width in whole tiles: `sm` 5, `md` 7 (default), `lg` 10. */
    size?: 'sm' | 'md' | 'lg';
    /** Extra classes on the dialog surface. */
    class?: string;
    children: JSX.Element;
}
/**
 * Centred glass dialog over the scrim. Focus moves into it (to `[data-autofocus]` when
 * present), Tab stays inside, Escape closes only the top layer, the page stops
 * scrolling, and focus returns to whatever opened it.
 */
export declare function Modal(props: ModalProps): JSX.Element;
