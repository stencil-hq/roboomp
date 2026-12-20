// Design-system barrel: import components from "../ui" (pages) or "~/ui".
export { Button, type ButtonProps, type ButtonSize, type ButtonVariant, IconButton, type IconButtonProps } from "./components/Button";
export { type CommandGroup, type CommandItem, CommandMenu, type CommandMenuProps, SearchTrigger } from "./components/CommandMenu";
export {
  Badge,
  type BadgeProps,
  Callout,
  type CalloutTone,
  Card,
  CardHeader,
  type CardProps,
  Chip,
  CodeBlock,
  CopyButton,
  type DotTone,
  EmptyState,
  Hero,
  Stat,
  StatGroup,
  StatusDot,
  StatusLine,
  Table,
  TableGroup,
  Td,
  Th,
  type Tone,
  Tr,
} from "./components/Display";
export {
  Field,
  Input,
  Kbd,
  SegmentedControl,
  type SegmentItem,
  Select,
  type SelectOption,
  Switch,
  type TabItem,
  Tabs,
  Textarea,
} from "./components/Form";
export { Icon, type IconName } from "./components/Icon";
export { MenuItem, Modal, Popover, Sheet } from "./components/Overlay";
export { NavGroup, NavHeading, NavRow, Shell, ShellMenuButton, SidebarCard, TopbarSlash, useShellNav } from "./components/Shell";
export { dismissToast, Toaster, toast, type ToastOptions, type ToastTone } from "./components/Toast";
export { BarChart, type BarDatum, type ChartTone, Sparkline, type StackDatum, StackedBarChart, type StackSeries } from "./charts/Charts";
export { fuzzyMatch, highlightSegments } from "./fuzzy";
export { createSlidingIndicator, cx, installSpotlight, isMacPlatform, onHotkey } from "./util";
