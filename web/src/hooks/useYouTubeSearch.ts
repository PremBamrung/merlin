import { useQuery } from "@tanstack/react-query";
import { searchYouTube, type YouTubeSearchParams } from "@/lib/api/endpoints";
import { keys } from "@/lib/queryKeys";

/** Search YouTube for `query` (videos to ingest). Changing `params` while a
 *  query is set searches again. Runs only when `query` is
 *  non-empty — callers set it on submit, never per keystroke: each search is a
 *  real yt-dlp call (~1–2 s) behind a server-side rate limit. No automatic
 *  retry: a failed search (502) is shown with a "try again" instead. */
export function useYouTubeSearch(query: string, params: YouTubeSearchParams) {
  const q = query.trim();
  return useQuery({
    queryKey: keys.youtubeSearch(q, params),
    queryFn: () => searchYouTube(q, params),
    enabled: q.length > 0,
    staleTime: 60_000,
    retry: false,
  });
}
