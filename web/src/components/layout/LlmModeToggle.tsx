import { Cloud, Cpu } from "lucide-react";
import { useLlmStatus, useSetLlmMode } from "@/hooks/useLlmSource";
import { describeSource } from "@/lib/llmSource";
import { cn } from "@/lib/utils";

/**
 * The rail's one-click Local/Cloud switch, just above Settings. Shaped like a
 * place tile (icon over a label) so it reads as a state, not an action. The
 * dot says where calls go right now: green = the local model, red = Local is
 * selected but the machine isn't answering, so the cloud stands in. Hidden
 * when no local endpoint is configured (nothing to switch to).
 */
export function LlmModeToggle() {
  const status = useLlmStatus().data;
  const setMode = useSetLlmMode();
  if (!status?.local.configured) return null;

  const local = status.mode === "local";
  const Icon = status.active === "local" ? Cpu : Cloud;
  const label = status.active === "local" ? "Local" : "Cloud";
  const next = local ? "the cloud" : status.local.model ?? "the local model";

  return (
    <button
      type="button"
      onClick={() => setMode.mutate(local ? "cloud" : "local")}
      disabled={setMode.isPending}
      aria-pressed={local}
      aria-label={`LLM: ${describeSource(status)} Switch to ${next}.`}
      title={`${describeSource(status)}\nClick to switch to ${next}.`}
      className={cn(
        "relative flex w-[54px] flex-col items-center gap-1 rounded-[11px] pb-[7px] pt-2 text-[10.5px] font-medium leading-3 transition-colors disabled:opacity-60",
        status.active === "local" ? "text-fg" : "text-fg-subtle hover:bg-surface hover:text-fg",
      )}
    >
      <span className="relative">
        <Icon className="size-5" strokeWidth={1.75} />
        {status.mode === "local" && (
          <span
            aria-hidden
            className={cn(
              "absolute -right-1 -top-0.5 size-2 rounded-full shadow-[0_0_0_2px_var(--color-ui-rail-bg)]",
              status.active === "local" ? "bg-success" : "bg-fail",
            )}
          />
        )}
      </span>
      {label}
    </button>
  );
}
