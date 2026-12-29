/** True on Apple platforms, where `mod` means ⌘ rather than Ctrl; decides shortcuts and their keycaps. */
export declare function isMacPlatform(): boolean;
/**
 * Binds a document-level shortcut and returns its disposer (inside a component it is
 * also disposed with the owner). `combo` is `+`-joined: `'mod+k'` (⌘ on Apple, Ctrl
 * elsewhere), `'shift+?'`, or a plain key like `'/'`. Combos without ⌘/Ctrl/Alt are
 * ignored while focus is in a field; handled events are `preventDefault`ed.
 */
export declare function onHotkey(combo: string, handler: (event: KeyboardEvent) => void): () => void;
