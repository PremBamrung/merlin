import { useQuery } from "@tanstack/react-query";
import { getRelated } from "@/lib/api/endpoints";
import { keys } from "@/lib/queryKeys";

/** The Reader's "Related": nearest items by other authors (live, no LLM). */
export function useRelated(itemId: string) {
  return useQuery({
    queryKey: keys.related(itemId),
    queryFn: () => getRelated(itemId),
    staleTime: 5 * 60_000,
  });
}
