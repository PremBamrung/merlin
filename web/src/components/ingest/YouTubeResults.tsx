import type { ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowUpRight, Check, Loader2 } from "lucide-react";
import type { YouTubeSearchResult } from "@/lib/api/endpoints";
import { useItemHref } from "@/hooks/useItemHref";
import { approxAge, compactNumber, formatDuration } from "@/lib/format";
import { cn } from "@/lib/utils";

/**
 * A pick-list of YouTube search results: thumbnail, title, channel, views, rough
 * age, and a checkbox. Used by the Add source dialog and the chat agent's
 * search card, so it holds no fetching or ingest logic — the parent owns the
 * picked set and what "Ingest" does with it.
 *
 * Rows that can't be picked say why instead of showing a checkbox:
 * - already in the library → the whole row links to it ("In library ↗");
 * - already queued / ingesting → "Ingesting".
 * Both reflect the moment of the search; the ingest endpoint re-checks anyway.
 */
export function YouTubeResults({
  results,
  picked,
  onToggle,
  onOpenItem,
  disabled = false,
  className,
}: {
  results: YouTubeSearchResult[];
  picked: ReadonlySet<string>;
  onToggle: (videoId: string) => void;
  /** Called when a row links away to a library item (e.g. close the dialog). */
  onOpenItem?: () => void;
  disabled?: boolean;
  className?: string;
}) {
  const itemHref = useItemHref({ peek: true });
  const navigate = useNavigate();

  return (
    <ul className={cn("-mx-2 space-y-0.5", className)}>
      {results.map((r) => {
        if (r.item_id) {
          const { to, state } = itemHref(r.item_id);
          return (
            <li key={r.video_id}>
              <Link
                to={to}
                state={state}
                onClick={(e) => {
                  // Close the parent first, then navigate — a Radix dialog
                  // closing mid-navigation would otherwise eat the click.
                  e.preventDefault();
                  onOpenItem?.();
                  navigate(to, { state });
                }}
                className="group flex items-center gap-3 rounded-[10px] px-2 py-2 transition-colors hover:bg-surface-raised focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus-ring"
              >
                <Slot>
                  <Check className="size-4 text-fg-subtle" />
                </Slot>
                <Body r={r} muted>
                  <span className="inline-flex items-center gap-0.5 text-ui-link group-hover:underline">
                    In library
                    <ArrowUpRight className="size-3" />
                  </span>
                </Body>
              </Link>
            </li>
          );
        }

        if (r.task_id) {
          return (
            <li
              key={r.video_id}
              aria-disabled
              className="flex items-center gap-3 rounded-[10px] px-2 py-2"
            >
              <Slot>
                <Loader2 className="size-4 animate-spin text-fg-subtle" />
              </Slot>
              <Body r={r} muted>
                <span className="text-fg-muted">Ingesting</span>
              </Body>
            </li>
          );
        }

        const on = picked.has(r.video_id);
        return (
          <li key={r.video_id}>
            <button
              type="button"
              role="checkbox"
              aria-checked={on}
              disabled={disabled}
              onClick={() => onToggle(r.video_id)}
              className={cn(
                "flex w-full items-center gap-3 rounded-[10px] px-2 py-2 text-left transition-colors",
                "focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus-ring",
                "disabled:cursor-not-allowed disabled:opacity-60",
                on ? "bg-ui-toggle-on-bg/70" : "hover:bg-surface-raised",
              )}
            >
              <Slot>
                <span
                  className={cn(
                    "grid size-[18px] place-items-center rounded-[5px] border transition-colors",
                    on
                      ? "border-ui-primary bg-ui-primary text-ui-primary-fg"
                      : "border-border-strong bg-surface",
                  )}
                >
                  {on && <Check className="size-3.5" strokeWidth={3} />}
                </span>
              </Slot>
              <Body r={r} />
            </button>
          </li>
        );
      })}
    </ul>
  );
}

/** Placeholder rows while a search runs (~1–2 s). */
export function YouTubeResultsSkeleton({ rows = 5 }: { rows?: number }) {
  return (
    <ul className="-mx-2 space-y-0.5" aria-hidden>
      {Array.from({ length: rows }, (_, i) => (
        <li key={i} className="flex items-center gap-3 px-2 py-2">
          <Slot>
            <span className="size-[18px] rounded-[5px] bg-surface-raised" />
          </Slot>
          <span className="aspect-video w-24 shrink-0 animate-pulse rounded-md bg-surface-raised sm:w-28" />
          <span className="min-w-0 flex-1 space-y-2">
            <span className="block h-3.5 w-11/12 animate-pulse rounded bg-surface-raised" />
            <span className="block h-3 w-1/2 animate-pulse rounded bg-surface-raised" />
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Fixed-width lead column, so checkbox / spinner / check line up. */
function Slot({ children }: { children: ReactNode }) {
  return <span className="grid w-[18px] shrink-0 place-items-center">{children}</span>;
}

function Body({
  r,
  muted = false,
  children,
}: {
  r: YouTubeSearchResult;
  muted?: boolean;
  children?: ReactNode;
}) {
  const duration = formatDuration(r.duration);
  const views = compactNumber(r.view_count);
  const channel = r.channel?.trim();
  // On phones the channel gets its own line; beside these it shrank to "M…".
  const facts = [views && `${views} views`, approxAge(r.published_approx)]
    .filter(Boolean)
    .join(" · ");
  return (
    <>
      <span className="relative aspect-video w-24 shrink-0 overflow-hidden rounded-md bg-surface sm:w-28">
        <img
          src={r.thumbnail_url}
          alt=""
          loading="lazy"
          className={cn("size-full object-cover", muted && "opacity-60")}
        />
        {duration && (
          <span className="absolute bottom-1 right-1 rounded-[4px] bg-black/75 px-1 py-px font-mono text-[10px] leading-[14px] text-white">
            {duration}
          </span>
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span
          className={cn(
            "line-clamp-2 text-[13.5px] font-medium leading-[18px]",
            muted ? "text-fg-muted" : "text-fg",
          )}
        >
          {r.title}
        </span>
        <span className="mt-0.5 flex flex-col font-mono text-[11px] leading-4 text-fg-subtle sm:flex-row">
          {channel && <span className="min-w-0 truncate">{channel}</span>}
          {facts && (
            <span className="shrink-0 whitespace-pre">
              {channel && <span className="hidden sm:inline"> · </span>}
              {facts}
            </span>
          )}
        </span>
        {children && (
          <span className="mt-0.5 block font-mono text-[11px] leading-4">{children}</span>
        )}
      </span>
    </>
  );
}
