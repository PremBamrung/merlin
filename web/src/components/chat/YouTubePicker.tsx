import { useMemo, useState } from "react";
import { ChevronDown, Loader2, SquarePlay } from "lucide-react";
import { Button } from "@/components/ui/button";
import { YouTubeResults } from "@/components/ingest/YouTubeResults";
import { useIngestMany } from "@/hooks/useIngest";
import type { YouTubeSearchResult } from "@/lib/api/endpoints";
import { thumbnailUrl, youtubeUrl } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { YouTubeToolOutput } from "@/lib/youtubeTool";

/** Rows shown before "Show all": a full 10 would bury the answer. */
const PREVIEW = 4;
const LANGUAGES = ["en", "fr"]; // the Add source dialog's default

/**
 * The chat agent's YouTube search, as a pick-list under its answer. The agent
 * only proposes: ticking rows and pressing Ingest here is the one way they
 * reach the library — one ingest per pick, one summary toast (`useIngestMany`).
 *
 * Badges ("In library", "Ingesting") are as of the search; on a reloaded
 * thread they may be stale, which is harmless — the ingest endpoint re-checks
 * every pick. Rows ingested from this card turn to "Ingesting" locally.
 */
export function YouTubePicker({ output }: { output: YouTubeToolOutput }) {
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [queued, setQueued] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState(false);
  const ingestMany = useIngestMany();

  const results: YouTubeSearchResult[] = useMemo(
    () =>
      output.results.map((r) => ({
        ...r,
        url: youtubeUrl(r.video_id),
        thumbnail_url:
          thumbnailUrl({ source_type: "youtube", source_id: r.video_id }) ?? "",
        task_id: r.task_id ?? (queued.has(r.video_id) ? "queued" : null),
      })),
    [output.results, queued],
  );
  const shown = expanded ? results : results.slice(0, PREVIEW);
  const hidden = results.length - shown.length;
  const pickedUrls = results
    .filter((r) => picked.has(r.video_id) && !r.item_id && !r.task_id)
    .map((r) => r.url);

  const toggle = (id: string) =>
    setPicked((cur) => {
      const next = new Set(cur);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const ingest = () =>
    ingestMany.mutate(
      { urls: pickedUrls, languages: LANGUAGES },
      {
        onSuccess: () => {
          setQueued((cur) => new Set([...cur, ...picked]));
          setPicked(new Set());
        },
      },
    );

  return (
    <section
      aria-label={`YouTube results for ${output.query}`}
      className="mt-4 rounded-[12px] border border-border bg-surface px-3 pb-3 pt-2.5"
    >
      <header className="mb-1.5 flex items-center gap-2">
        <SquarePlay className="size-4 shrink-0 text-ui-icon" />
        <span className="eyebrow min-w-0 truncate">YouTube · “{output.query}”</span>
        <span className="ml-auto shrink-0 font-mono text-[11px] text-fg-subtle">
          {results.length} {results.length === 1 ? "video" : "videos"}
        </span>
      </header>

      <YouTubeResults
        results={shown}
        picked={picked}
        onToggle={toggle}
        disabled={ingestMany.isPending}
      />

      {hidden > 0 && (
        <button
          onClick={() => setExpanded(true)}
          className="mt-1 flex items-center gap-1 text-[13px] text-fg-muted hover:text-fg"
        >
          <ChevronDown className="size-3.5" />
          Show {hidden} more
        </button>
      )}

      <footer className="mt-2.5 flex items-center justify-between gap-3 border-t border-border pt-2.5">
        <span
          className={cn(
            "min-w-0 text-[12.5px]",
            ingestMany.isError ? "text-fail" : "text-fg-subtle",
          )}
        >
          {ingestMany.isError
            ? (ingestMany.error as Error).message
            : "Tick videos to summarize them into your library."}
        </span>
        <Button
          size="sm"
          onClick={ingest}
          disabled={pickedUrls.length === 0 || ingestMany.isPending}
          className="shrink-0"
        >
          {ingestMany.isPending && <Loader2 className="size-4 animate-spin" />}
          {pickedUrls.length ? `Ingest ${pickedUrls.length}` : "Ingest"}
        </Button>
      </footer>
    </section>
  );
}
