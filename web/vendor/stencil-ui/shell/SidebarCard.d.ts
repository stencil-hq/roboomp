import { type JSX } from 'solid-js';
import { type IconName } from '../icons';
/** Props for {@link SidebarCard}; other `<div>` attributes pass through. */
export type SidebarCardProps = {
    /** Title line of the plate. */
    title?: string;
    /** Icon beside the title. */
    icon?: IconName;
} & JSX.HTMLAttributes<HTMLDivElement>;
/** A note plate that pins itself to the foot of the sidebar: who is signed in, which issuer, what is due. */
export declare function SidebarCard(props: SidebarCardProps): JSX.Element;
