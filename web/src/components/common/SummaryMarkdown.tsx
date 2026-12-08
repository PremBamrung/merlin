import { Markdown } from "@/components/common/Markdown";
import { splitOverview } from "@/lib/summary";
import { cn } from "@/lib/utils";

/**
 * A normalised summary (`normalizeSummary`) with its overview split so the
 * main insight is easy to find: sentence 1 (what the video is about) slightly
 * muted, the rest of the overview — the prompt's "answer the key questions"
 * sentence — on its own line behind a thin gold bar, then the key points as
 * usual. Summaries whose overview can't be split render exactly as before.
 * `className` is the caller's Markdown styling; it applies to every part.
 */
export function SummaryMarkdown({ children, className }: { children: string; className?: string }) {
  const split = splitOverview(children);
  if (!split) return <Markdown className={className}>{children}</Markdown>;
  return (
    <div>
      <Markdown className={cn(className, "[&>:first-child]:mt-0 [&_p]:text-fg-muted")}>
        {split.lead}
      </Markdown>
      <div className="my-3 border-l-2 border-signal/80 pl-4">
        <Markdown className={cn(className, "[&>:first-child]:mt-0 [&_p]:my-0 [&_p]:text-fg")}>
          {split.takeaway}
        </Markdown>
      </div>
      {/* The caller's `[&>:first-child]:mt-0` is meant for the top of the
          summary; here the first child is the Key points heading, which keeps
          its gap below the takeaway. */}
      {split.rest && (
        <Markdown className={cn(className, "[&>h2:first-child]:mt-7")}>{split.rest}</Markdown>
      )}
    </div>
  );
}
