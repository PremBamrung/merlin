import type { YouTubeSearchParams } from "@/lib/api/endpoints";

export const DEFAULT_YOUTUBE_PARAMS: YouTubeSearchParams = {
  uploaded: "any",
  duration: "any",
  sort: "relevance",
  limit: 10,
};

/** Could loosening these find more? Sort counts: on a narrow topic YouTube
 *  returns fewer videos when sorted by views. */
export const hasYouTubeFilters = (p: YouTubeSearchParams) =>
  p.uploaded !== "any" || p.duration !== "any" || p.sort !== "relevance";
