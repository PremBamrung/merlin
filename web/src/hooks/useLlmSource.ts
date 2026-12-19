import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { getLlmStatus, probeLlm, setLlmMode, type LlmMode, type LlmStatus } from "@/lib/api/endpoints";
import { keys } from "@/lib/queryKeys";

/**
 * Local/Cloud: where LLM calls go. Polled, because the answer changes on its
 * own — the desktop goes to sleep, the cooldown ends, the probe sees it again.
 */
export function useLlmStatus() {
  return useQuery({
    queryKey: keys.llmStatus(),
    queryFn: getLlmStatus,
    refetchInterval: 15_000,
    staleTime: 5_000,
  });
}

/** Where calls go once `mode` is picked, guessed from what we know now. */
function guess(prev: LlmStatus, mode: LlmMode): LlmStatus {
  const active = mode === "cloud" ? "cloud" : prev.local.reachable === false ? "fallback" : "local";
  return { ...prev, mode, active };
}

export function useSetLlmMode() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mode: LlmMode) => setLlmMode(mode),
    onMutate: async (mode) => {
      await qc.cancelQueries({ queryKey: keys.llmStatus(), exact: true });
      const prev = qc.getQueryData<LlmStatus>(keys.llmStatus());
      if (prev) qc.setQueryData<LlmStatus>(keys.llmStatus(), guess(prev, mode));
      return { prev };
    },
    onError: (err: Error, _mode, ctx) => {
      if (ctx?.prev) qc.setQueryData(keys.llmStatus(), ctx.prev);
      toast.error("Couldn't switch", { description: err.message });
    },
    onSuccess: (status) => {
      qc.setQueryData(keys.llmStatus(), status);
      // Thinking control and the composers' lock depend on the active model.
      void qc.invalidateQueries({ queryKey: keys.health() });
      void qc.invalidateQueries({ queryKey: keys.settings(), exact: true });
      if (status.active === "local") toast.success(`Using ${status.local.model ?? "the local model"}`);
      else if (status.active === "fallback")
        toast.warning("Local model unreachable", {
          description: "Using the cloud until it answers again.",
        });
      else toast.success("Using the cloud");
    },
  });
}

/** Check the local endpoint now (ends a cooldown early if it answers). */
export function useProbeLlm() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: probeLlm,
    onSuccess: (status) => {
      qc.setQueryData(keys.llmStatus(), status);
      void qc.invalidateQueries({ queryKey: keys.health() });
    },
  });
}
