import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import {
  cancelTask,
  ingestYouTube,
  refetchItem,
  resummarize,
  retryItem,
} from "@/lib/api/endpoints";
import type { components } from "@/lib/api/schema";
import { keys } from "@/lib/queryKeys";
import { useActiveTasks } from "@/store/tasks";
import { useUi } from "@/store/ui";
import { toast } from "@/components/ui/toaster";

/** Submit a YouTube URL for ingest. Tracks the returned task for live progress.
 *
 * If the video is already in the library the server returns `status: "exists"`
 * instead of queueing work — we surface a confirmation prompt (carrying the
 * chosen languages) so the user decides whether to redo the summary.
 * If it's already queued or ingesting, `status: "in_progress"` carries the
 * running task's id, which we track instead of a new one. */
export function useIngestYouTube() {
  const qc = useQueryClient();
  const addTask = useActiveTasks((s) => s.add);
  const openResummarizePrompt = useUi((s) => s.openResummarizePrompt);
  // "Add source" is global but the progress rows live on the Library and the
  // home page, so an ingest started from Insights would have nowhere to be
  // watched. The toast carries the way back — no extra chrome on the routes
  // that don't need it.
  const navigate = useNavigate();
  const { pathname } = useLocation();
  return useMutation({
    mutationFn: (body: components["schemas"]["IngestYouTubeRequest"]) =>
      ingestYouTube(body),
    onSuccess: (res, body) => {
      if (res.status === "exists" && res.item_id) {
        openResummarizePrompt({
          itemId: res.item_id,
          title: res.title ?? null,
          languages: body.languages ?? ["en", "fr"],
        });
        return;
      }
      if (!res.task_id) return;
      addTask(res.task_id);
      qc.invalidateQueries({ queryKey: keys.tasks() });
      // Same video already queued/ingesting: the server handed back that task
      // instead of starting a second one. Its row is already on screen.
      if (res.status === "in_progress") {
        toast.info("Already in the queue", {
          description: "That video is already being ingested.",
        });
        return;
      }
      toast.success("Queued ingest", {
        description: `Tracking task ${res.task_id.slice(0, 8)}…`,
        action:
          pathname === "/library" || pathname === "/"
            ? undefined
            : { label: "View", onClick: () => navigate("/library") },
      });
    },
    onError: (err: Error) => toast.error("Couldn't ingest", { description: err.message }),
  });
}

/** Ingest several YouTube videos at once (picks from a topic search): one
 * `POST /api/ingest/youtube` per URL — the endpoint's own dedup and in-flight
 * checks still apply to each — then ONE toast for the whole batch instead of
 * one per video.
 *
 * Resolves to how many were queued (new or already running); rejects only
 * when every request failed, so the dialog can keep itself open and show why.
 * A pick that turned out to be in the library already (ingested since the
 * search ran) is counted in the toast rather than opening the re-summarize
 * prompt — it's a batch, there's no single video to ask about. */
export function useIngestMany() {
  const qc = useQueryClient();
  const addTask = useActiveTasks((s) => s.add);
  const navigate = useNavigate();
  const { pathname } = useLocation();
  return useMutation({
    mutationFn: async ({ urls, languages }: { urls: string[]; languages: string[] }) => {
      const settled = await Promise.allSettled(
        urls.map((url) => ingestYouTube({ url, languages })),
      );
      const failed = settled.filter((s) => s.status === "rejected");
      if (failed.length === settled.length) {
        throw (failed[0] as PromiseRejectedResult).reason as Error;
      }
      let queued = 0;
      let running = 0;
      let existing = 0;
      for (const s of settled) {
        if (s.status !== "fulfilled") continue;
        const res = s.value;
        if (res.status === "exists") existing++;
        else if (res.task_id) {
          addTask(res.task_id);
          if (res.status === "in_progress") running++;
          else queued++;
        }
      }
      return { queued, running, existing, failed: failed.length };
    },
    onSuccess: ({ queued, running, existing, failed }) => {
      qc.invalidateQueries({ queryKey: keys.tasks() });
      qc.invalidateQueries({ queryKey: keys.youtubeSearch() });
      const notes = [
        running && `${running} already in the queue`,
        existing && `${existing} already in your library`,
        failed && `${failed} failed`,
      ].filter(Boolean);
      const view =
        pathname === "/library" || pathname === "/"
          ? undefined
          : { label: "View", onClick: () => navigate("/library") };
      if (queued === 0) {
        toast.info("Nothing new to ingest", { description: notes.join(" · ") });
        return;
      }
      toast.success(`Queued ${queued} ${queued === 1 ? "video" : "videos"}`, {
        description: notes.length ? notes.join(" · ") : undefined,
        action: view,
      });
    },
  });
}

/** Cancel an in-progress ingest task. The terminal `cancelled` state arrives
 * via the SSE stream (useTaskProgress), which drops it from the active list. */
export function useCancelTask() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (taskId: string) => cancelTask(taskId),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.tasks() }),
    onError: (err: Error) =>
      toast.error("Couldn't cancel", { description: err.message }),
  });
}

/** Re-summarize an existing item. */
export function useResummarize(itemId: string) {
  const qc = useQueryClient();
  const addTask = useActiveTasks((s) => s.add);
  return useMutation({
    mutationFn: (body: components["schemas"]["ResummarizeRequest"] = {}) =>
      resummarize(itemId, body),
    onSuccess: ({ task_id }) => {
      addTask(task_id);
      qc.invalidateQueries({ queryKey: keys.tasks() });
      toast.success("Re-summarizing…", {
        description: `Tracking task ${task_id.slice(0, 8)}…`,
      });
    },
    onError: (err: Error) =>
      toast.error("Couldn't re-summarize", { description: err.message }),
  });
}

/** Re-fetch an item from YouTube: a fresh transcript, then a fresh summary
 * (Re-summarize reuses the stored transcript). The fix for an item built from
 * the wrong subtitle track. */
export function useRefetch(itemId: string) {
  const qc = useQueryClient();
  const addTask = useActiveTasks((s) => s.add);
  return useMutation({
    mutationFn: (body: components["schemas"]["RefetchRequest"] = {}) =>
      refetchItem(itemId, body),
    onSuccess: ({ task_id }) => {
      addTask(task_id);
      qc.invalidateQueries({ queryKey: keys.tasks() });
      toast.success("Re-fetching transcript…", {
        description: `Tracking task ${task_id.slice(0, 8)}…`,
      });
    },
    onError: (err: Error) =>
      toast.error("Couldn't re-fetch", { description: err.message }),
  });
}

/** Retry a failed item. */
export function useRetry(itemId: string) {
  const qc = useQueryClient();
  const addTask = useActiveTasks((s) => s.add);
  return useMutation({
    mutationFn: (body: components["schemas"]["RetryRequest"] = {}) =>
      retryItem(itemId, body),
    onSuccess: ({ task_id }) => {
      addTask(task_id);
      qc.invalidateQueries({ queryKey: keys.tasks() });
      toast.success("Retrying ingest…");
    },
    onError: (err: Error) => toast.error("Couldn't retry", { description: err.message }),
  });
}
