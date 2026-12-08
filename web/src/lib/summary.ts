/**
 * Stored summaries come in several historical shapes: "1. **Overview**",
 * "## Overview", "**1. Overview**", "1. **Aperçu (2 phrases max)**",
 * "### Résumé de la vidéo …", "2. **Main Key Points**". Render them all one
 * way: the overview prose without a heading, then plain "## Key points" (or
 * "## Points clés") over the list — so no summary numbers its own headings.
 * Render-side only; the real fix is the summariser prompt.
 */

/** A line that is only a heading: `#…`, or a bold run on its own, optionally
 *  numbered either side of the bold markers and with a trailing colon. */
const HEADINGISH = /^(?:#{1,6}\s+.+|(?:\d+\.\s*)?\*\*(?:\d+\.\s*)?[^*]+\*\*:?)$/;

const OVERVIEW = /^(overview|aperçu|aperçu général|vue d[’']ensemble|résumé|resume|summary|summary of the video)$/i;
const KEY_POINTS =
  /^(main key points|key points|key takeaways|points clés|points-clés|points principaux|points clés principaux|principaux points clés|principaux points)$/i;
/** "1. Overview" — a numbered line of a few plain words, no bold. */
const NUMBERED_LABEL = /^\d+\.\s+[^*.!?]{2,40}:?$/;
const MAIN_TOPICS = /^(main topics|principaux sujets abordés|sujets abordés)$/i;
// `\b` doesn't work after "é" in a JS regex, hence the lookahead.
const TITLE_WORD = /^(résumé|summary)(?=\s|$|[:"«])/i;
/** "**1. Overview:** This video…" — the label inline, prose after it. */
const INLINE_OVERVIEW =
  /^(?:\d+\.\s*)?\*\*(?:\d+\.\s*)?(?:overview|aperçu(?: général)?|vue d[’']ensemble|summary)(?:\s*\([^)]*\))?:?\*\*:?\s+/i;

/** "**2. Main Key Points (5 max):**" → "Main Key Points". */
function bareHeading(line: string): string {
  return line
    .replace(/\*\*/g, "")
    .replace(/^#+\s*/, "")
    .replace(/^\d+\.\s*/, "")
    .replace(/\s*\([^)]*\)\s*/g, " ")
    .replace(/:\s*$/, "")
    .trim();
}

/** A title over the whole summary ("## Lamy Safari: … - Summary"): the first
 *  line is a `#` heading that says it's a summary, or that sits directly on top
 *  of another heading. The page already shows the item's title. */
function dropLeadingTitle(lines: string[]): string[] {
  const first = lines.findIndex((l) => l.trim());
  if (first < 0 || !/^#{1,6}\s/.test(lines[first].trim())) return lines;
  const next = lines.slice(first + 1).find((l) => l.trim())?.trim() ?? "";
  const titled = /(summary|résumé)(?=\s|$|[:"«])/i.test(lines[first]);
  if (titled || HEADINGISH.test(next)) return lines.slice(first + 1);
  return lines;
}

export function normalizeSummary(markdown: string | null | undefined): string {
  if (!markdown) return "";
  const out: string[] = [];
  for (const raw of dropLeadingTitle(markdown.split("\n"))) {
    const line = raw.trim();
    // "1. Overview" / "2. Main Key Points" as plain numbered lines (no bold):
    // section labels, not list items.
    if (NUMBERED_LABEL.test(line)) {
      const bare = bareHeading(line);
      if (OVERVIEW.test(bare)) continue;
      if (KEY_POINTS.test(bare) || MAIN_TOPICS.test(bare)) {
        out.push(`## ${/clés|principaux/i.test(bare) ? "Points clés" : "Key points"}`);
        continue;
      }
    }
    if (INLINE_OVERVIEW.test(line)) {
      out.push(line.replace(INLINE_OVERVIEW, ""));
      continue;
    }
    if (!HEADINGISH.test(line)) {
      out.push(raw.replace(/\s+$/, ""));
      continue;
    }
    const bare = bareHeading(line);
    // "### Résumé de la vidéo …" — a title over the whole thing: drop it.
    if (/^#/.test(line) && TITLE_WORD.test(bare)) continue;
    if (OVERVIEW.test(bare)) continue;
    if (KEY_POINTS.test(bare)) {
      out.push(`## ${/clés|principaux/i.test(bare) ? "Points clés" : "Key points"}`);
      continue;
    }
    // A `#` heading stays a heading (unnumbered). A bold-only line that names
    // no known section is left alone: it may be a key point that's all bold.
    out.push(/^#/.test(line) ? `## ${bare}` : raw.replace(/\s+$/, ""));
  }
  return out.join("\n").replace(/^\s+/, "");
}

/** The overview of a normalised summary, split so the UI can set the second
 *  sentence (the prompt's "answer the key questions" sentence) apart. */
export interface OverviewSplit {
  /** Sentence 1: what the video discusses. */
  lead: string;
  /** Everything after it: the main insight. */
  takeaway: string;
  /** The rest of the summary (from "## Key points" on), or "". */
  rest: string;
}

/** A line where the overview ends: a heading, a list item, a rule, a quote. */
const BLOCK_START = /^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>|---|\*\*\*|___)/;
/** A bold section label ending the overview line: "… **2. Main Topics:**". */
const TRAILING_LABEL = /\s*\*\*\d+\.\s*[^*]+\*\*:?\s*$/;
/** Below this, a "sentence" is a false split ("e.g.", "U.S.", "No. 3"). */
const MIN_SENTENCE = 25;
/** Sentence ends the segmenter misses because of markdown bold: a period then
 *  a bold run starting a lowercase name ("… patterns. **webgoatguy** shows"),
 *  or a period inside a closing bold ("… workflows.** The speaker"). The split
 *  keeps the whitespace on the earlier part, so gluing back is lossless. */
const BOLD_BOUNDARY = /(?<=[.!?…]\s+)(?=\*\*\S)|(?<=[.!?…]\*\*\s+)(?=\S)/;
/** Abbreviations that end in a period without ending the sentence. */
const ABBREV_END = /(?:\b(?:e\.g|i\.e|etc|vs|cf|approx|Dr|Mr|Mrs|Ms|St|Jr|Sr|No|n°|M|Mme|p\.ex)\.|\b[A-Z]\.(?:[A-Z]\.)*)\s*$/;

function sentences(text: string): string[] {
  const Seg = (Intl as { Segmenter?: typeof Intl.Segmenter }).Segmenter;
  const raw = (
    Seg
      ? Array.from(new Seg(undefined, { granularity: "sentence" }).segment(text), (s) => s.segment)
      : text.split(/(?<=[.!?…])\s+(?=[A-ZÀ-ÖØ-Þ*«"“])/)
  ).flatMap((seg) => seg.split(BOLD_BOUNDARY));
  // The segmenter can break between "." and a closing "**" ("…engineers." +
  // "** The speaker…"): hand that "**" back to the sentence it closes.
  for (let i = 1; i < raw.length; i++) {
    const m = /^\*\*(\s+)/.exec(raw[i]);
    if (m && (raw[i - 1].match(/\*\*/g)?.length ?? 0) % 2 === 1) {
      raw[i - 1] += "**" + m[1];
      raw[i] = raw[i].slice(m[0].length);
    }
  }
  const out: string[] = [];
  for (const seg of raw) {
    const prev = out.at(-1);
    const glue =
      prev !== undefined &&
      (seg.trim().length < MIN_SENTENCE ||
        prev.trim().length < MIN_SENTENCE ||
        ABBREV_END.test(prev) ||
        // a **bold run** left open: the split fell inside it
        (prev.match(/\*\*/g)?.length ?? 0) % 2 === 1);
    if (glue) out[out.length - 1] = prev + seg;
    else out.push(seg);
  }
  return out.map((s) => s.trim()).filter(Boolean);
}

/** Older summaries wrote the overview as exactly two bullets ("- La vidéo …",
 *  "- Elle conclut …") before the first heading: those are the two sentences.
 *  Anything else (one bullet, three, no heading after them) is left alone. */
function bulletOverview(lines: string[]): OverviewSplit | null {
  const heading = lines.findIndex((l) => /^\s*#{1,6}\s/.test(l));
  if (heading < 1) return null;
  const items = lines.slice(0, heading).filter((l) => l.trim());
  if (items.length !== 2 || !items.every((l) => /^\s*[-*+]\s+\S/.test(l))) return null;
  const [lead, takeaway] = items.map((l) => l.replace(/^\s*[-*+]\s+/, "").trim());
  return { lead, takeaway, rest: lines.slice(heading).join("\n").trim() };
}

/** Split a `normalizeSummary` result into lead sentence, takeaway and the
 *  rest. Null when the overview isn't prose of at least two sentences — the
 *  caller then renders the summary as is. */
export function splitOverview(normalized: string): OverviewSplit | null {
  const lines = normalized.split("\n");
  // A rule or blank lines above the overview.
  while (lines.length && /^\s*(?:---+|\*\*\*+|___+)?\s*$/.test(lines[0])) lines.shift();
  const bullets = bulletOverview(lines);
  if (bullets) return bullets;
  const end = lines.findIndex((l) => BLOCK_START.test(l));
  const head = (end < 0 ? lines : lines.slice(0, end)).join(" ").replace(/\s+/g, " ").trim();
  if (!head) return null;
  // Old summaries run the next section's label into the overview line:
  // "… the shot. **2. Main Topics:**" — a label, not part of the takeaway.
  const parts = sentences(head.replace(TRAILING_LABEL, ""));
  if (parts.length < 2) return null;
  return {
    lead: parts[0],
    takeaway: parts.slice(1).join(" "),
    rest: end < 0 ? "" : lines.slice(end).join("\n").trim(),
  };
}
