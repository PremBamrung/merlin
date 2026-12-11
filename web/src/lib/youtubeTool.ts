import type { YouTubeSearchResult } from "@/lib/api/endpoints";

/** What the chat agent's `search_youtube` tool returns (merlin/rag/agent.py):
 *  the search result minus URL and thumbnail, which are rebuilt from
 *  `video_id`. A failed or empty search returns a string instead. */
export type YouTubeToolOutput = {
  query: string;
  results: Omit<YouTubeSearchResult, "url" | "thumbnail_url">[];
};

export function isYouTubeToolOutput(v: unknown): v is YouTubeToolOutput {
  const o = v as YouTubeToolOutput | null;
  return !!o && typeof o === "object" && typeof o.query === "string" && Array.isArray(o.results);
}
