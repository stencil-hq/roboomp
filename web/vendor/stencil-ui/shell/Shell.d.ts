import { type JSX } from 'solid-js';
/** Props for {@link Shell}. */
export interface ShellProps {
    /** Content of the fixed bar, one tile high, across the top. */
    topbar?: JSX.Element;
    /** Content of the fixed sidebar, three tiles wide; a drawer once the chassis is narrower than 900px. */
    sidebar?: JSX.Element;
    /** The content area: bare wall with its seams showing, hosting panes. */
    children: JSX.Element;
}
/**
 * The application chassis on the tile module: a fixed bar one tile high, a
 * fixed sidebar three tiles wide with its own scroll, and the content area in
 * document flow whose wall seams are centred on it, so a `Wall` of panes lands
 * on tile boundaries. On the full wall the chassis sizes the tile for
 * everything inside it, so that the sidebar plus a 16-tile `Wall` exactly fill
 * its width (at most 80px a tile); `--shell-side-tiles` on any ancestor sets
 * how many tiles the sidebar takes (3 by default). Narrower than 900px the
 * sidebar is a drawer worked by `ShellMenuButton`: Escape or the scrim closes
 * it and focus returns to the key.
 */
export declare function Shell(props: ShellProps): JSX.Element;
