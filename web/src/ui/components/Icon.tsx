import { type JSX, splitProps } from "solid-js";
import { cx } from "../util";

// Inline stroke icons on a 24-unit grid (1.6 stroke, round caps). Each entry is
// one or more path `d` strings; circles are written as arcs so every glyph is a
// plain path list.
const ICONS = {
  activity: ["M3 12h4l3-8 4 16 3-8h4"],
  alert: ["M12 3 2.5 20h19L12 3Z", "M12 10v4", "M12 17.2v.1"],
  "arrow-left": ["M19 12H5", "m11 6-6 6 6 6"],
  "arrow-right": ["M5 12h14", "m13 6 6 6-6 6"],
  "arrow-up": ["M12 19V5", "m6 11 6-6 6 6"],
  "arrow-up-right": ["M7 17 17 7", "M8 7h9v9"],
  ban: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "m5.6 5.6 12.8 12.8"],
  book: ["M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5v-15Z", "M4 20.5A2.5 2.5 0 0 0 6.5 23H20v-5"],
  brain: [
    "M9 4a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V6a2 2 0 0 0-3-2Z",
    "M15 4a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 1",
  ],
  check: ["m5 12.5 4.5 4.5L19 7.5"],
  "check-circle": ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "m8 12.2 2.8 2.8L16 9.6"],
  "chevron-down": ["m6 9 6 6 6-6"],
  "chevron-left": ["m15 6-6 6 6 6"],
  "chevron-right": ["m9 6 6 6-6 6"],
  "chevron-up": ["m6 15 6-6 6 6"],
  "chevrons-up-down": ["m7 15 5 5 5-5", "m7 9 5-5 5 5"],
  clock: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "M12 7v5l3 2"],
  command: [
    "M9 6v12M15 6v12M6 9h12M6 15h12",
    "M9 9H7.5A1.5 1.5 0 1 1 9 7.5V9ZM15 9V7.5A1.5 1.5 0 1 1 16.5 9H15ZM15 15h1.5a1.5 1.5 0 1 1-1.5 1.5V15ZM9 15v1.5A1.5 1.5 0 1 1 7.5 15H9Z",
  ],
  copy: ["M9 9h11v11H9z", "M5 15H4V4h11v1"],
  cpu: ["M7 7h10v10H7z", "M10 10h4v4h-4z", "M10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4"],
  external: ["M14 4h6v6", "M20 4 11 13", "M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"],
  eye: ["M2.5 12S6 5 12 5s9.5 7 9.5 7-3.5 7-9.5 7-9.5-7-9.5-7Z", "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z"],
  file: ["M6 3h8l5 5v13H6z", "M14 3v5h5"],
  filter: ["M3 5h18l-7 8.5V19l-4 2v-7.5L3 5Z"],
  folder: ["M3 6a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6Z"],
  gauge: ["M4.2 17a9 9 0 1 1 15.6 0", "m12 13 4-5", "M12 12.2a1 1 0 1 0 0 1.6"],
  "git-branch": ["M6 3v12", "M6 15a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z", "M18 3a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z", "M18 9a9 9 0 0 1-9 9"],
  "git-pr": [
    "M6 3a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z",
    "M6 9v12",
    "M18 15a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z",
    "M18 15V8a2 2 0 0 0-2-2h-4",
    "m14 3-3 3 3 3",
  ],
  globe: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "M3 12h18", "M12 3c2.5 2.6 3.8 5.6 3.8 9S14.5 18.4 12 21c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3Z"],
  grid: ["M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z"],
  history: ["M3 12a9 9 0 1 0 2.6-6.4L3 8", "M3 3v5h5", "M12 7v5l3 2"],
  home: ["M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1v-9.5Z"],
  inbox: ["M3 13h5l1.5 3h5L16 13h5", "M5.5 5h13L21 13v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-6l2.5-8Z"],
  info: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "M12 11v5", "M12 7.8v.1"],
  issue: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z", "M12 10.5a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3Z"],
  key: ["M8 10.5a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9Z", "m11.2 11.8 8.8-8.8", "m16.5 6.5 2.5 2.5", "m14 9 2 2"],
  layers: ["m12 3 9 5-9 5-9-5 9-5Z", "m3 13 9 5 9-5", "m3 17.5 9 5 9-5"],
  list: ["M9 6h11M9 12h11M9 18h11", "M4.5 6h.1M4.5 12h.1M4.5 18h.1"],
  lock: ["M6 11h12a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1v-8a1 1 0 0 1 1-1Z", "M8 11V7.5a4 4 0 0 1 8 0V11", "M12 15v2"],
  menu: ["M4 7h16M4 12h16M4 17h16"],
  message: ["M4 5h16v11H9l-5 4V5Z"],
  more: ["M5.5 12h.1M12 12h.1M18.5 12h.1"],
  pause: ["M8 5v14M16 5v14"],
  play: ["M7 4.5v15l12-7.5-12-7.5Z"],
  plus: ["M12 5v14M5 12h14"],
  queue: ["M4 6h16", "M4 12h10", "M4 18h7", "m17 15 3 3-3 3"],
  radio: ["M12 10.5a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3Z", "M8.2 8.2a5.4 5.4 0 0 0 0 7.6M15.8 8.2a5.4 5.4 0 0 1 0 7.6", "M5.3 5.3a9.5 9.5 0 0 0 0 13.4M18.7 5.3a9.5 9.5 0 0 1 0 13.4"],
  refresh: ["M20 11a8 8 0 0 0-14.6-4.5L4 8", "M4 3v5h5", "M4 13a8 8 0 0 0 14.6 4.5L20 16", "M20 21v-5h-5"],
  repo: ["M5 4.5A1.5 1.5 0 0 1 6.5 3H19v14H6.5A1.5 1.5 0 0 0 5 18.5v-14Z", "M5 18.5A1.5 1.5 0 0 0 6.5 20H8", "M11 20h8v-3", "M8 18v4l1.5-1 1.5 1v-4"],
  robot: ["M5 9h14v10H5z", "M12 4v5", "M12 3.2v.1", "M9 13.5v1M15 13.5v1", "M2.5 13v3M21.5 13v3"],
  search: ["M10.5 4a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13Z", "m15.5 15.5 5 5"],
  settings: [
    "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6Z",
    "M10.3 3h3.4l.5 2.4 1.8 1 2.3-.8 1.7 3-1.8 1.6v2l1.8 1.6-1.7 3-2.3-.8-1.8 1-.5 2.4h-3.4l-.5-2.4-1.8-1-2.3.8-1.7-3 1.8-1.6v-2L4.1 8.6l1.7-3 2.3.8 1.8-1 .4-2.4Z",
  ],
  shield: ["M12 3 4.5 6v5.5c0 4.5 3.2 8.3 7.5 9.5 4.3-1.2 7.5-5 7.5-9.5V6L12 3Z"],
  sparkle: ["M12 3c.6 4.8 2.2 6.4 7 7-4.8.6-6.4 2.2-7 7-.6-4.8-2.2-6.4-7-7 4.8-.6 6.4-2.2 7-7Z", "M19 16.5c.2 1.4.6 1.8 2 2-1.4.2-1.8.6-2 2-.2-1.4-.6-1.8-2-2 1.4-.2 1.8-.6 2-2Z"],
  tag: ["M3 12V4a1 1 0 0 1 1-1h8l9 9-9 9-9-9Z", "M8 7.2v.1"],
  terminal: ["m5 7 5 5-5 5", "M12 18h7"],
  text: ["M4 6h16M4 12h16M4 18h10"],
  trash: ["M4 7h16", "M9 7V4h6v3", "M6 7l1 13h10l1-13", "M10 11v5M14 11v5"],
  user: ["M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z", "M4 21a8 8 0 0 1 16 0"],
  wrench: ["M14.5 6.5a4 4 0 0 0 5 5L21 13l-8 8-3-3 8-8", "M14.5 6.5 11 3 3 11l3 3 8.5-7.5Z"],
  x: ["M6 6l12 12M18 6 6 18"],
  zap: ["M13 3 4 14h7l-1 7 9-11h-7l1-7Z"],
} satisfies Record<string, string[]>;

export type IconName = keyof typeof ICONS;

export interface IconProps extends Omit<JSX.SvgSVGAttributes<SVGSVGElement>, "name"> {
  name: IconName;
  size?: 12 | 14 | 16 | 18 | 20 | 24;
  /** Accessible name; icons without one are decorative. */
  label?: string;
}

export function Icon(props: IconProps) {
  const [local, rest] = splitProps(props, ["name", "size", "label", "class"]);
  return (
    <svg
      class={cx("rb-icon", `rb-icon--s${local.size ?? 16}`, local.class)}
      viewBox="0 0 24 24"
      role={local.label ? "img" : undefined}
      aria-label={local.label}
      aria-hidden={local.label ? undefined : "true"}
      {...rest}
    >
      {ICONS[local.name].map((d) => (
        <path d={d} />
      ))}
    </svg>
  );
}
