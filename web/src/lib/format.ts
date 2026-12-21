// Pure presentation helpers — ported from streamlit/ui/util.py, plus a few extras.

/** YouTube watch URL, optionally deep-linked to a timestamp (seconds). */
export function youtubeUrl(sourceId: string, seconds?: number | null): string {
  const base = `https://www.youtube.com/watch?v=${sourceId}`;
  return seconds ? `${base}&t=${Math.floor(seconds)}s` : base;
}

/** The video id in a YouTube watch / youtu.be / shorts / embed URL, or null. */
export function youtubeId(url: string | null | undefined): string | null {
  if (!url) return null;
  const m = url.match(
    /(?:youtube\.com\/(?:watch\?(?:.*&)?v=|shorts\/|embed\/|live\/)|youtu\.be\/)([\w-]{11})/i,
  );
  return m ? m[1] : null;
}

/** "HH:MM:SS" / "MM:SS" / "90" → total seconds, or null. */
export function tsToSeconds(stamp: string | number | null | undefined): number | null {
  if (stamp === null || stamp === undefined || stamp === "") return null;
  if (typeof stamp === "number") return Math.floor(stamp);
  const parts = String(stamp).trim().split(":");
  let secs = 0;
  for (const p of parts) {
    const n = Number(p);
    if (!Number.isFinite(n)) return null;
    secs = secs * 60 + n;
  }
  return secs;
}

/** Thumbnail URL for an item — prefer the stored one, fall back to YouTube's. */
export function thumbnailUrl(item: {
  thumbnail_url?: string | null;
  source_type: string;
  source_id: string;
}): string | null {
  if (item.thumbnail_url) return item.thumbnail_url;
  if (item.source_type === "youtube")
    // mqdefault is a true 16:9 frame (320×180). hqdefault is 4:3 with baked-in
    // letterbox bars, which `object-cover` can't fully crop away — see cards.
    return `https://i.ytimg.com/vi/${item.source_id}/mqdefault.jpg`;
  return null;
}

/** Seconds → "H:MM:SS" or "M:SS". Accepts the API's int seconds or a string. */
export function formatDuration(value: number | string | null | undefined): string {
  const secs = tsToSeconds(value);
  if (secs === null) return typeof value === "string" ? value : "";
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

export function shortText(text: string | null | undefined, limit: number): string {
  const t = (text ?? "").trim();
  return t.length > limit ? t.slice(0, limit) + "…" : t;
}

/**
 * Flatten markdown to plain text for card/list excerpts, where the raw summary
 * source (`### Overview`, `**AI**`, `[text](url)`, `- bullet`) would otherwise
 * render verbatim and look broken. Strips headings, emphasis, inline/fenced
 * code, links/images, list bullets, blockquotes and rules, then collapses all
 * whitespace to single spaces. Pragmatic (not a full parser) — tuned to the
 * markdown our summaries actually emit. Pair with `shortText` to cap length.
 */
export function stripMarkdown(text: string | null | undefined): string {
  return (text ?? "")
    .replace(/```[\s\S]*?```/g, " ") // fenced code blocks
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1") // images → alt
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1") // links → text
    .replace(/`([^`]+)`/g, "$1") // inline code → content
    .replace(/^[ \t]*#{1,6}[ \t]+/gm, "") // ATX headings
    .replace(/^[ \t]*>[ \t]?/gm, "") // blockquotes
    .replace(/^[ \t]*[-*+][ \t]+/gm, "") // unordered bullets
    .replace(/^[ \t]*\d+\.[ \t]+/gm, "") // ordered bullets
    .replace(/^[ \t]*([-*_])\1{2,}[ \t]*$/gm, " ") // horizontal rules
    .replace(/(\*\*|__|\*|_|~~)/g, "") // emphasis markers
    .replace(/\s+/g, " ")
    .trim();
}

/** Compact relative date: "today", "3d ago", "Jun 11". */
export function relDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso.slice(0, 10);
  const startOfDay = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const now = new Date();
  const delta = Math.round(
    (startOfDay(now).getTime() - startOfDay(dt).getTime()) / 86_400_000,
  );
  if (delta <= 0) return "today";
  if (delta === 1) return "yesterday";
  if (delta < 7) return `${delta}d ago`;
  const opts: Intl.DateTimeFormatOptions =
    dt.getFullYear() === now.getFullYear()
      ? { month: "short", day: "numeric" }
      : { month: "short", day: "numeric", year: "numeric" };
  return dt.toLocaleDateString("en-US", opts);
}

/** Age from a coarse date (YouTube search's `published_approx`): "today",
 * "3 days ago", "~2 months ago", "~3 years ago". Never a calendar date — the
 * source is only as precise as the unit shown. */
export function approxAge(iso: string | null | undefined): string {
  const ms = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(ms)) return "";
  const days = Math.floor((Date.now() - ms) / 86_400_000);
  if (days < 1) return "today";
  const ago = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"} ago`;
  if (days < 7) return ago(days, "day");
  if (days < 30) return `~${ago(Math.round(days / 7), "week")}`;
  const months = Math.round(days / 30.44);
  if (months < 12) return `~${ago(months, "month")}`;
  return `~${ago(Math.round(days / 365.25), "year")}`;
}

/** Clock time for a chat message: "2:34 PM" today, "Jun 11, 2:34 PM" otherwise.
 * Accepts an epoch-ms number (how chat timestamps are stored). */
export function msgTime(ms: number | null | undefined): string {
  if (ms == null) return "";
  const dt = new Date(ms);
  if (Number.isNaN(dt.getTime())) return "";
  const now = new Date();
  const time = dt.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  if (dt.toDateString() === now.toDateString()) return time;
  const opts: Intl.DateTimeFormatOptions =
    dt.getFullYear() === now.getFullYear()
      ? { month: "short", day: "numeric" }
      : { month: "short", day: "numeric", year: "numeric" };
  return `${dt.toLocaleDateString("en-US", opts)}, ${time}`;
}

/** 1234567 → "1.2M", 12300 → "12.3K". */
export function compactNumber(n: number | string | null | undefined): string {
  const num = typeof n === "string" ? Number(n) : n;
  if (num === null || num === undefined || !Number.isFinite(num)) return "";
  return Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(
    num,
  );
}

/** Estimated reading time from a word count (~220 wpm), e.g. "6 min read". */
export function readingTime(words: number | null | undefined): string {
  if (!words || words <= 0) return "";
  return `${Math.max(1, Math.round(words / 220))} min read`;
}

/** 1234567 → "1,234,567". */
export function thousands(n: number | null | undefined): string {
  if (n === null || n === undefined) return "0";
  return Intl.NumberFormat("en-US").format(n);
}

/** Strip the protocol/`www.` from a URL for a compact display label. */
export function prettyUrl(url: string): string {
  return url.replace(/^https?:\/\//, "").replace(/^www\./, "");
}

/**
 * What to call an ingest task: its real title once fetched, else the submitted
 * URL (prettified), else a generic placeholder. The title only becomes known
 * partway through ingestion, so the URL is the fallback shown until then.
 */
export function ingestLabel(task: {
  title?: string | null;
  source_input?: string | null;
}): string {
  if (task.title) return task.title;
  if (task.source_input) return prettyUrl(task.source_input);
  return "Fetching…";
}
