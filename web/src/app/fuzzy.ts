// Subsequence fuzzy matcher for ⌘K. Scores reward contiguous runs and matches
// at word starts; a non-match (or a match so scattered it reads as noise)
// returns null.

const WORD_BREAK = /[\s/#\-_.:]/;

/** How well `query` matches `text` (higher is better), or null when it does not. */
export function fuzzyScore(query: string, text: string): number | null {
  const q = query.trim().toLowerCase();
  if (!q) return 0;
  const hay = text.toLowerCase();
  // An exact substring wins outright.
  const direct = hay.indexOf(q);
  if (direct !== -1) {
    const atStart = direct === 0 || WORD_BREAK.test(hay[direct - 1]);
    return 1000 - direct + (atStart ? 200 : 0) + q.length * 10;
  }
  let matched = 0;
  let score = 0;
  let run = 0;
  let from = 0;
  let previous = -2;
  for (const ch of q) {
    if (ch === " ") continue;
    const at = hay.indexOf(ch, from);
    if (at === -1) return null;
    run = previous === at - 1 ? run + 1 : 0;
    const wordStart = at === 0 || WORD_BREAK.test(hay[at - 1]);
    score += 10 + run * 8 + (wordStart ? 15 : 0) - Math.min(at - from, 10);
    previous = at;
    matched++;
    from = at + 1;
  }
  // Below ~13 points per character the letters are scattered across words.
  return score < matched * 13 ? null : score;
}
