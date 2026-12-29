import type { InputProps } from './Input';
/** Props for {@link PasswordInput}: an `Input` whose type and trailing plate are taken. */
export type PasswordInputProps = Omit<InputProps, 'type' | 'suffix' | 'kbd'>;
/** A password well with a key that reveals what was typed. */
export declare function PasswordInput(props: PasswordInputProps): import("solid-js").JSX.Element;
