/** Props for {@link Highlight}. */
export interface HighlightProps {
    /** Source excerpt in TypeScript, JavaScript, JSON or shell. */
    code: string;
}
/** Colours a source excerpt with `tok-*` spans: ink weights, blue strings, purple values. Put it inside `CodeBlock`. */
export declare function Highlight(props: HighlightProps): import("solid-js").JSX.Element;
