// Subsequence fuzzy matcher for the command menu. Scores reward contiguous runs
// and matches at word starts; a non-match (or a match so scattered it reads as
// noise) returns null.

export interface FuzzyMatch {
  score: number;
  /** Indexes of matched characters in the haystack (for highlighting). */
  positions: number[];
}

const WORD_BREAK = /[\s/#\-_.:]/;

export function fuzzyMatch(query: string, text: string): FuzzyMatch | null {
  const q = query.trim().toLowerCase();
  if (!q) return { score: 0, positions: [] };
  const hay = text.toLowerCase();
  // Exact substring wins outright and highlights contiguously.
  const direct = hay.indexOf(q);
  if (direct !== -1) {
    const positions: number[] = [];
    for (let i = 0; i < q.length; i++) positions.push(direct + i);
    const atStart = direct === 0 || WORD_BREAK.test(hay[direct - 1]);
    return { score: 1000 - direct + (atStart ? 200 : 0) + q.length * 10, positions };
  }
  const positions: number[] = [];
  let matched = 0;
  let score = 0;
  let run = 0;
  let from = 0;
  for (const ch of q) {
    if (ch === " ") continue;
    const at = hay.indexOf(ch, from);
    if (at === -1) return null;
    const contiguous = positions.length > 0 && positions[positions.length - 1] === at - 1;
    run = contiguous ? run + 1 : 0;
    const wordStart = at === 0 || WORD_BREAK.test(hay[at - 1]);
    score += 10 + run * 8 + (wordStart ? 15 : 0) - Math.min(at - from, 10);
    positions.push(at);
    matched++;
    from = at + 1;
  }
  // Below ~13 points per character the letters are scattered across words.
  return score < matched * 13 ? null : { score, positions };
}

/** Splits `text` into plain/marked segments for the given match positions. */
export function highlightSegments(text: string, positions: number[]): { text: string; mark: boolean }[] {
  if (positions.length === 0) return [{ text, mark: false }];
  const marked = new Set(positions);
  const out: { text: string; mark: boolean }[] = [];
  for (let i = 0; i < text.length; i++) {
    const mark = marked.has(i);
    const last = out[out.length - 1];
    if (last && last.mark === mark) last.text += text[i];
    else out.push({ text: text[i], mark });
  }
  return out;
}
