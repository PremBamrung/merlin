import { Link, useNavigate } from "react-router-dom";
import { ChevronRight } from "lucide-react";
import { useRelated } from "@/hooks/useRelated";
import { useItemHref } from "@/hooks/useItemHref";
import { usePrefetchItem } from "@/hooks/useItems";
import type { Related as RelatedData } from "@/lib/api/endpoints";
import { compareInChat } from "@/lib/compare";
import { formatDuration, relDate } from "@/lib/format";

const LABEL_CHARS = 48;

/**
 * The Reader's "Related": a few close items by *other* authors (nearest
 * first), and "Compare in chat", which opens a chat scoped to this item and
 * those. Hidden when nothing is close.
 */
export function Related({ itemId, title }: { itemId: string; title?: string | null }) {
  const q = useRelated(itemId);
  const navigate = useNavigate();
  const items = q.data?.items ?? [];
  if (!items.length) return null;
  const label = title ? clip(title, LABEL_CHARS) : null;
  return (
    <section aria-labelledby="related-takes">
      <p id="related-takes" className="eyebrow mb-2">
        Related
      </p>
      <TakeList items={items} />
      <button
        type="button"
        onClick={() => compareInChat(navigate, [itemId, ...items.map((i) => i.id)], label)}
        className="mt-1 flex items-center gap-1 px-2 py-1 text-[13px] text-ui-link hover:underline"
      >
        Compare in chat
        <ChevronRight className="size-3.5" />
      </button>
    </section>
  );
}

function clip(s: string, n: number): string {
  return s.length > n ? `${s.slice(0, n - 1).trimEnd()}…` : s;
}

function TakeList({ items }: { items: RelatedData["items"] }) {
  const itemHref = useItemHref();
  const prefetch = usePrefetchItem();
  return (
    <ul className="space-y-px">
      {items.map((it) => {
        const open = itemHref(it.id);
        const duration = formatDuration(it.duration);
        return (
          <li key={it.id}>
            <Link
              {...open}
              onMouseEnter={() => prefetch(it.id)}
              onFocus={() => prefetch(it.id)}
              className="block rounded-md px-2 py-1.5 transition-colors hover:bg-surface-2"
            >
              <span className="flex items-baseline gap-2 font-mono text-[11px] text-fg-subtle">
                {!it.read_at && (
                  <span className="size-1.5 shrink-0 self-center rounded-full bg-signal" aria-label="Unread" />
                )}
                <span className="min-w-0 truncate">{it.channel ?? it.author}</span>
                <span className="shrink-0">· {relDate(it.published_at ?? it.ingested_at)}</span>
                {duration && <span className="ml-auto shrink-0 tabular-nums">{duration}</span>}
              </span>
              <span className="mt-0.5 line-clamp-2 block text-[13px] leading-[18px] text-fg-muted">
                {it.title ?? "Untitled"}
              </span>
            </Link>
          </li>
        );
      })}
    </ul>
  );
}
