import type { NavigateFunction } from "react-router-dom";
import type { ChatFilters } from "@/hooks/useAgentChat";
import { randomId } from "@/lib/utils";

/** The question a "Compare" chip or link sends for a set of takes. */
export function compareQuestion(count: number, label?: string | null): string {
  const about = label ? ` on “${label}”` : "";
  return (
    `Compare these ${count} takes${about}: what do they agree on, where do they ` +
    "disagree, and what does only one of them cover? Say who holds which view."
  );
}

/**
 * Open a new chat scoped to `itemIds` (search and browse see only them) and
 * send the compare question. The agent does the reading and comparing.
 */
export function compareInChat(
  navigate: NavigateFunction,
  itemIds: string[],
  label?: string | null,
) {
  const filters: ChatFilters = { item_ids: itemIds, scope_label: label ?? null };
  const q = compareQuestion(itemIds.length, label);
  navigate(`/chat?thread=${randomId()}&q=${encodeURIComponent(q)}`, {
    state: { filters },
  });
}
