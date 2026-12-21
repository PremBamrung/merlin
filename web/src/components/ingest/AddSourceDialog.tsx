import { useEffect, useState } from "react";
import { ChevronDown, Loader2, RotateCw } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { useUi } from "@/store/ui";
import { useIngestMany, useIngestYouTube } from "@/hooks/useIngest";
import { useYouTubeSearch } from "@/hooks/useYouTubeSearch";
import { ApiError } from "@/lib/api/client";
import { youtubeId } from "@/lib/format";
import { cn } from "@/lib/utils";
import { DEFAULT_YOUTUBE_PARAMS, hasYouTubeFilters } from "@/lib/youtubeFilters";
import { YouTubeFilters } from "./YouTubeFilters";
import { YouTubeResults, YouTubeResultsSkeleton } from "./YouTubeResults";

const COMMON_LANGS = ["en", "fr", "es", "de", "it", "pt", "ja", "ko", "zh", "ru"];

/** A link (YouTube or any URL) is summarized; anything else is a topic search. */
const isLink = (s: string) => !!youtubeId(s) || /^https?:\/\//i.test(s.trim());

/**
 * Add source: one field for a YouTube link **or** a topic.
 * - A link → **Summarize**, one step (as before).
 * - A topic → **Search** YouTube; tick results → **Ingest N** (one ingest per
 *   pick, one summary toast). Searches run on submit only — never per keystroke —
 *   except that changing a filter re-runs the current search.
 * A non-link prefill (the ⌘K "Search YouTube" row) starts searching on open.
 */
export function AddSourceDialog() {
  const open = useUi((s) => s.addOpen);
  const setOpen = useUi((s) => s.setAddOpen);
  const prefill = useUi((s) => s.addPrefill);

  const [text, setText] = useState("");
  // The submitted search; "" = no search yet (the query stays disabled).
  const [query, setQuery] = useState("");
  const [params, setParams] = useState(DEFAULT_YOUTUBE_PARAMS);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [langs, setLangs] = useState<string[]>(["en", "fr"]);
  const [advanced, setAdvanced] = useState(false);
  const ingest = useIngestYouTube();
  const ingestMany = useIngestMany();
  const search = useYouTubeSearch(query, params);

  // Reset form whenever the dialog (re)opens, seeding the field from any
  // prefill — and searching it straight away when it's a topic, not a link.
  // This is a genuine effect: it also resets the mutations (a side-effect), so
  // the synchronous state resets here are intentional, not derived state.
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => {
    if (open) {
      setText(prefill);
      setQuery(prefill.trim() && !isLink(prefill) ? prefill.trim() : "");
      setParams(DEFAULT_YOUTUBE_PARAMS);
      setPicked(new Set());
      setLangs(["en", "fr"]);
      setAdvanced(false);
      ingest.reset();
      ingestMany.reset();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, prefill]);
  /* eslint-enable react-hooks/set-state-in-effect */

  const toggleLang = (l: string) =>
    setLangs((cur) => (cur.includes(l) ? cur.filter((x) => x !== l) : [...cur, l]));
  const languages = langs.length ? langs : ["en"];

  const togglePick = (id: string) =>
    setPicked((cur) => {
      const next = new Set(cur);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const t = text.trim();
  const link = isLink(t);
  const results = query ? (search.data?.results ?? []) : [];
  // What the main button does right now. Editing the field after a search
  // turns it back into Search; a failed search keeps it there (= try again).
  const mode: "summarize" | "search" | "ingest" = link
    ? "summarize"
    : t !== query || search.isError
      ? "search"
      : "ingest";
  const pickedResults = results.filter((r) => picked.has(r.video_id));
  const busy = ingest.isPending || ingestMany.isPending;

  const runSearch = () => {
    if (!t) return;
    setPicked(new Set());
    ingestMany.reset();
    if (t === query) search.refetch();
    else setQuery(t);
  };

  // The query key includes the filters, so this re-runs a submitted search.
  const changeParams = (next: typeof params) => {
    setParams(next);
    setPicked(new Set());
    ingestMany.reset();
  };

  const submit = () => {
    if (!t || busy) return;
    if (mode === "summarize") {
      ingest.mutate({ url: t, languages }, { onSuccess: () => setOpen(false) });
    } else if (mode === "search") {
      runSearch();
    } else if (pickedResults.length) {
      ingestMany.mutate(
        { urls: pickedResults.map((r) => r.url), languages },
        { onSuccess: () => setOpen(false) },
      );
    }
  };

  const showResults = !!query && !link;
  const searchFailed =
    search.isError &&
    (search.error instanceof ApiError && search.error.status === 502
      ? "YouTube search failed — try again."
      : (search.error as Error).message);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent
        className={cn(showResults && "sm:max-w-2xl")}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submit();
        }}
      >
        <DialogHeader>
          <DialogTitle>Add a source</DialogTitle>
          <DialogDescription>
            Paste a YouTube link to summarize it, or search YouTube by topic.
          </DialogDescription>
        </DialogHeader>

        <div className="min-w-0 space-y-4">
          <div className="space-y-1.5">
            <label className="eyebrow" htmlFor="add-source-input">
              YouTube link or topic
            </label>
            <Input
              id="add-source-input"
              autoFocus
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                // Enter does whatever the main button says: Summarize a link,
                // Search a topic, or Ingest the picks.
                if (e.key === "Enter") {
                  e.preventDefault();
                  submit();
                }
              }}
              placeholder="https://youtu.be/…  or  sourdough starter"
            />
          </div>

          {t && !link && (
            <YouTubeFilters value={params} onChange={changeParams} disabled={busy} />
          )}

          <div>
            <button
              onClick={() => setAdvanced((v) => !v)}
              className="flex items-center gap-1 text-[13px] text-fg-muted hover:text-fg"
            >
              <ChevronDown
                className={cn("size-3.5 transition-transform", advanced && "rotate-180")}
              />
              Languages you understand
            </button>
            {advanced && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {COMMON_LANGS.map((l) => (
                  <button
                    key={l}
                    onClick={() => toggleLang(l)}
                    className={cn(
                      "rounded-md border px-2.5 py-1 font-mono text-[11px] uppercase transition-colors",
                      langs.includes(l)
                        ? "border-ui-toggle-on-border bg-ui-toggle-on-bg text-ui-toggle-on-fg"
                        : "border-border text-fg-subtle hover:border-border-strong",
                    )}
                  >
                    {l}
                  </button>
                ))}
              </div>
            )}
          </div>

          {showResults && (
            <section aria-label="YouTube results" className="space-y-2">
              <div className="flex items-baseline justify-between gap-3">
                <span className="eyebrow truncate">
                  {search.isFetching ? "Searching YouTube…" : `Results for “${query}”`}
                </span>
                {picked.size > 0 && (
                  <button
                    onClick={() => setPicked(new Set())}
                    className="shrink-0 text-[12px] text-fg-subtle hover:text-fg"
                  >
                    Clear {picked.size} selected
                  </button>
                )}
              </div>
              <div className="-mx-1 max-h-[min(50vh,480px)] overflow-y-auto px-1">
                {search.isFetching ? (
                  <YouTubeResultsSkeleton />
                ) : searchFailed ? (
                  <div className="flex items-center justify-between gap-3 rounded-[10px] border border-border px-3 py-2.5">
                    <p className="text-[13px] text-fail">{searchFailed}</p>
                    <Button size="sm" variant="ghost" onClick={runSearch}>
                      <RotateCw className="size-3.5" />
                      Retry
                    </Button>
                  </div>
                ) : results.length ? (
                  <YouTubeResults
                    results={results}
                    picked={picked}
                    onToggle={togglePick}
                    onOpenItem={() => setOpen(false)}
                    disabled={busy}
                  />
                ) : (
                  <div className="space-y-2 py-6 text-center text-[13px] text-fg-subtle">
                    <p>
                      No videos found for “{query}”
                      {hasYouTubeFilters(params) && " with these filters"}.
                    </p>
                    {hasYouTubeFilters(params) && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() =>
                          changeParams({ ...DEFAULT_YOUTUBE_PARAMS, limit: params.limit })
                        }
                      >
                        Clear filters
                      </Button>
                    )}
                  </div>
                )}
              </div>
            </section>
          )}

          {(ingest.isError || ingestMany.isError) && (
            <p className="text-[13px] text-fail">
              {((ingest.error ?? ingestMany.error) as Error).message}
            </p>
          )}
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <Button variant="ghost" onClick={() => setOpen(false)}>
            Cancel
          </Button>
          <Button
            onClick={submit}
            disabled={
              !t ||
              busy ||
              (mode === "ingest" && pickedResults.length === 0)
            }
          >
            {busy && <Loader2 className="size-4 animate-spin" />}
            {mode === "summarize"
              ? "Summarize"
              : mode === "search"
                ? "Search"
                : pickedResults.length
                  ? `Ingest ${pickedResults.length}`
                  : "Ingest"}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
