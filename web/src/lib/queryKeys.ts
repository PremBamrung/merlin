import type { FeedFilter, ItemQuery, YouTubeSearchParams } from "./api/endpoints";

const hasFeedFilter = (f?: FeedFilter) => !!(f?.topics?.length || f?.tags?.length);

/** Central query-key factory so invalidation targets the narrowest scope (§3). */
export const keys = {
  items: (q?: ItemQuery) => (q ? (["items", q] as const) : (["items"] as const)),
  // The Library's infinite scroll. Under "items" so every items invalidation
  // (ingest, read, save, edit, delete) refreshes it too.
  itemsInfinite: (q: ItemQuery) => ["items", "infinite", q] as const,
  item: (id: string) => ["item", id] as const,
  comments: (id: string) => ["comments", id] as const,
  // Under "items" so a new ingest (a new near neighbour) refreshes it too.
  related: (id: string) => ["items", "related", id] as const,
  tags: () => ["tags"] as const,
  sourceTypes: () => ["sourceTypes"] as const,
  tasks: () => ["tasks"] as const,
  task: (id: string) => ["task", id] as const,
  inbox: () => ["inbox"] as const,
  // YouTube topic search. Results carry in-library / ingesting badges, so an
  // ingest invalidates the bare ["youtube-search"] prefix.
  youtubeSearch: (q?: string, params?: YouTubeSearchParams) =>
    q === undefined
      ? (["youtube-search"] as const)
      : (["youtube-search", q, params] as const),
  // The Feed queue is its own key (NOT keys.items) so marking-read never
  // invalidates/refetches it mid-session — cards stay put for swipe-back.
  // Filter-aware: switching topic/tag filter yields a new key (fresh queue),
  // while within a filter the staleTime:Infinity swipe-back behaviour holds.
  // Invalidation by the bare ["feed"] prefix still matches every filtered key.
  feed: (f?: FeedFilter) =>
    hasFeedFilter(f) ? (["feed", f] as const) : (["feed"] as const),
  topics: () => ["topics"] as const,
  uncategorisedCount: () => ["uncategorised-count"] as const,
  proposals: () => ["topic-proposals"] as const,
  unreadCount: () => ["unread-count"] as const,
  insights: (k: string) => ["insights", k] as const,
  health: () => ["health"] as const,
  // Under "items" so ingest/read/save invalidations refresh the home too.
  home: (since: string) => ["items", "home", since] as const,
  // Chat history (continuable threads): the sidebar list + one opened thread.
  chatThreads: () => ["chat-threads"] as const,
  chatThread: (id: string) => ["chat-thread", id] as const,
  // Settings page: the knobs, and the model aliases the LiteLLM proxy serves.
  settings: () => ["settings"] as const,
  settingsModels: () => ["settings", "models"] as const,
  // Local/Cloud: the mode and whether the local LLM is reachable.
  llmStatus: () => ["llm-status"] as const,
};
