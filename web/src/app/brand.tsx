// roboomp's mark: a robot head whose mouth is omp's π, under a round antenna
// light. It is shown the way the design system shows an app tile: a small
// screen that stays black in both polarities, the glyph in ink and the light
// in blue.

/**
 * The roboomp tile at bar size. The glyph is the 16-pixel drawing of the mark
 * (the favicon in `index.html` is the same drawing), set at one unit per pixel
 * so every edge lands on the pixel grid. Decoration only: name the product
 * beside it.
 */
export function RobompMark() {
  return (
    <span class="console-mark is-dark" aria-hidden="true">
      <svg viewBox="0 0 16 16" shape-rendering="crispEdges">
        <path fill-rule="evenodd" d="M7 4h2v1h4v10H3V5h4zM4 7v2h1v2h2V9h2v4h2V9h1V7zM1 8h1v3H1zM14 8h1v3h-1z" />
        <path class="console-mark-lit" d="M7 2h2v2H7z" />
      </svg>
    </span>
  );
}
