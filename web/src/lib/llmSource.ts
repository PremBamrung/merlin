import type { LlmStatus } from "@/lib/api/endpoints";

/** "4 min" / "40 s" until `iso`, or "" once it has passed. */
export function timeLeft(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "";
  const s = Math.round((new Date(iso).getTime() - now) / 1000);
  if (!(s > 0)) return "";
  return s >= 90 ? `${Math.round(s / 60)} min` : `${s} s`;
}

/** One line on where LLM calls go right now (tooltips, Settings). */
export function describeSource(status: LlmStatus): string {
  const model = status.local.model ?? "the local model";
  if (status.active === "local") return `Local: ${model} answers ingest and chat.`;
  if (status.active === "fallback") {
    const left = timeLeft(status.local.down_until);
    return `Local selected, but ${model} isn't reachable: using the cloud${
      left ? ` for ${left} more, or until it answers again` : " until it answers again"
    }.`;
  }
  return "Cloud: ingest and chat use the cloud models.";
}
