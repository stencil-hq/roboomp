/** Props for {@link ShellMenuButton}. */
export interface ShellMenuButtonProps {
    /** Accessible name of the key. Default `Navigation`. */
    label?: string;
}
/**
 * The key that works the sidebar drawer of the enclosing `Shell`. It exists
 * only while the chassis is narrow enough to have a drawer, and renders
 * nothing outside a `Shell`.
 */
export declare function ShellMenuButton(props: ShellMenuButtonProps): import("solid-js").JSX.Element;
