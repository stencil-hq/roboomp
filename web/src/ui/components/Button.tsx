import { type JSX, Show, splitProps } from "solid-js";
import { cx } from "../util";

export type ButtonVariant = "secondary" | "primary" | "accent" | "ghost" | "danger";
export type ButtonSize = "sm" | "md" | "lg";

interface ButtonOwnProps {
  variant?: ButtonVariant;
  size?: ButtonSize;
  /** Shows a spinner and blocks clicks while a mutation is in flight. */
  busy?: boolean;
  /** Leading icon. */
  icon?: JSX.Element;
}

export type ButtonProps = ButtonOwnProps &
  (
    | (JSX.ButtonHTMLAttributes<HTMLButtonElement> & { href?: undefined })
    | (JSX.AnchorHTMLAttributes<HTMLAnchorElement> & { href: string })
  );

function buttonClass(variant: ButtonVariant | undefined, size: ButtonSize | undefined, extra?: string): string {
  return cx("rb-btn", `rb-btn--${variant ?? "secondary"}`, size && size !== "md" && `rb-btn--${size}`, extra);
}

/**
 * Button: `secondary` by default; `primary` (white) for a surface's lead action;
 * `accent` (app gradient) for the one hero CTA of a view; `ghost` for toolbars;
 * `danger` for destructive actions. Pass `href` to render a link styled as one.
 */
export function Button(props: ButtonProps) {
  const [local, rest] = splitProps(props, ["variant", "size", "busy", "icon", "class", "children"]);
  const inner = (
    <>
      <Show when={local.busy} fallback={local.icon}>
        <span class="rb-btn-spinner" aria-hidden="true" />
      </Show>
      {local.children}
    </>
  );
  if ("href" in rest && typeof rest.href === "string") {
    return (
      <a class={buttonClass(local.variant, local.size, local.class)} {...(rest as JSX.AnchorHTMLAttributes<HTMLAnchorElement>)}>
        {inner}
      </a>
    );
  }
  const buttonRest = rest as JSX.ButtonHTMLAttributes<HTMLButtonElement>;
  return (
    <button
      type="button"
      class={buttonClass(local.variant, local.size, local.class)}
      aria-busy={local.busy ? "true" : undefined}
      {...buttonRest}
      disabled={buttonRest.disabled || local.busy}
    >
      {inner}
    </button>
  );
}

export interface IconButtonProps extends JSX.ButtonHTMLAttributes<HTMLButtonElement> {
  /** Accessible name (also the tooltip). */
  label: string;
  size?: "sm" | "md";
  /** App-hued dot in the top-right corner. */
  pip?: boolean;
}

export function IconButton(props: IconButtonProps) {
  const [local, rest] = splitProps(props, ["label", "size", "pip", "class", "children"]);
  return (
    <button
      type="button"
      class={cx("rb-icon-btn", local.size === "sm" && "rb-icon-btn--sm", local.class)}
      aria-label={local.label}
      title={local.label}
      {...rest}
    >
      {local.children}
      <Show when={local.pip}>
        <span class="rb-icon-btn-pip" aria-hidden="true" />
      </Show>
    </button>
  );
}
