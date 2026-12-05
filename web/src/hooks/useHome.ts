import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { getHome } from "@/lib/api/endpoints";
import { keys } from "@/lib/queryKeys";

/** The home's "since last time" digest. */
export function useHome(since: string) {
  return useQuery({
    queryKey: keys.home(since),
    queryFn: () => getHome(since),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
    // A new group's chip waits for its name, made in the background: look
    // again a few times so it appears without a reload.
    refetchInterval: (query) =>
      query.state.data?.groups_pending && query.state.dataUpdateCount < 6 ? 4_000 : false,
  });
}
