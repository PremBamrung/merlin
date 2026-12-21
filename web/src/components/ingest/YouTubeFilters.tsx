import { ChevronDown } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { YouTubeSearchParams } from "@/lib/api/endpoints";
import { cn } from "@/lib/utils";
import { DEFAULT_YOUTUBE_PARAMS } from "@/lib/youtubeFilters";

type Options<K extends keyof YouTubeSearchParams> = [YouTubeSearchParams[K], string][];

const UPLOADED: Options<"uploaded"> = [
  ["any", "Any time"],
  ["week", "This week"],
  ["month", "This month"],
  ["year", "This year"],
];
const DURATION: Options<"duration"> = [
  ["any", "Any length"],
  ["short", "Under 4 min"],
  ["medium", "4–20 min"],
  ["long", "Over 20 min"],
];
const SORT: Options<"sort"> = [
  ["relevance", "Relevance"],
  ["views", "Most viewed"],
];
const LIMIT: Options<"limit"> = [
  [10, "10 results"],
  [20, "20 results"],
];

/** The YouTube search's filters: one small menu each, highlighted when it's
 *  not at its default. Holds no state — the parent owns the params. */
export function YouTubeFilters({
  value,
  onChange,
  disabled = false,
}: {
  value: YouTubeSearchParams;
  onChange: (next: YouTubeSearchParams) => void;
  disabled?: boolean;
}) {
  const menu = <K extends keyof YouTubeSearchParams>(
    key: K,
    label: string,
    options: Options<K>,
  ) => (
    <DropdownMenu>
      <DropdownMenuTrigger
        disabled={disabled}
        aria-label={`${label}: ${options.find(([v]) => v === value[key])?.[1]}`}
        className={cn(
          "flex items-center gap-1 rounded-md border px-2.5 py-1 text-[12.5px] transition-colors",
          "focus-visible:outline-2 focus-visible:outline-focus-ring disabled:opacity-60",
          value[key] === DEFAULT_YOUTUBE_PARAMS[key]
            ? "border-border text-fg-muted hover:border-border-strong"
            : "border-ui-toggle-on-border bg-ui-toggle-on-bg text-ui-toggle-on-fg",
        )}
      >
        {options.find(([v]) => v === value[key])?.[1]}
        <ChevronDown className="size-3.5" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start">
        {options.map(([v, text]) => (
          <DropdownMenuCheckboxItem
            key={v}
            checked={v === value[key]}
            onCheckedChange={() => v !== value[key] && onChange({ ...value, [key]: v })}
          >
            {text}
          </DropdownMenuCheckboxItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );

  return (
    <div role="group" aria-label="Search filters" className="flex flex-wrap gap-1.5">
      {menu("uploaded", "Uploaded", UPLOADED)}
      {menu("duration", "Length", DURATION)}
      {menu("sort", "Sort", SORT)}
      {menu("limit", "Results", LIMIT)}
    </div>
  );
}
