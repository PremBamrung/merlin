import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { tasksStream, type TaskFrame } from "@/lib/api/client";
import { getTasks, type Task } from "@/lib/api/endpoints";
import { keys } from "@/lib/queryKeys";
import { useActiveTasks } from "@/store/tasks";
import { toast } from "@/components/ui/toaster";

export type TaskProgress = {
  task: Task | null;
  status: string;
  done: boolean;
  failed: boolean;
  cancelled: boolean;
};

/**
 * Streams progress for every tracked ingest over **one** connection and
 * publishes each frame to the task store. On completion/failure: toasts,
 * invalidates the library, and drops the id from the active-tasks store.
 *
 * Mounted once, by `TaskStreams` (components/layout/TaskStreams.tsx). Readers
 * use `useTaskProgress` below, a pure store selector.
 *
 * The connection is open only while something is tracked, and reopened when
 * the server ends it (its time cap) with work still in flight. It used to be
 * one stream per task — but plain http allows 6 connections per host, so six
 * ingests in flight starved every other request, a new submit included.
 *
 * A running ingest this tab didn't start (another tab, another device) is
 * picked up while the stream is open.
 */
export function useTasksStream(): void {
  const qc = useQueryClient();
  const tracking = useActiveTasks((s) => s.activeIds.length > 0);

  useEffect(() => {
    if (!tracking) return;
    const ctrl = new AbortController();
    const store = useActiveTasks.getState;
    const settled = new Set<string>();

    // outcome: "ok" (complete) | "failed" | "cancelled" — drives the toast.
    const settle = (task: Task, outcome: "ok" | "failed" | "cancelled") => {
      store().setFrame(task.id, { task, status: task.status });
      if (settled.has(task.id)) return;
      settled.add(task.id);
      qc.invalidateQueries({ queryKey: keys.items() });
      qc.invalidateQueries({ queryKey: keys.tasks() });
      if (task.knowledge_item_id) {
        qc.invalidateQueries({ queryKey: keys.item(task.knowledge_item_id) });
      }
      if (outcome === "ok") {
        toast.success(task.message || "Ingest complete");
      } else if (outcome === "cancelled") {
        toast("Ingestion cancelled");
      } else {
        toast.error("Ingest failed", { description: task.error ?? undefined });
        // Feeds Needs attention (Library) and the failed count on home.
        qc.invalidateQueries({ queryKey: keys.inbox() });
      }
      // Give the UI a beat to show the terminal state, then stop tracking.
      // Cancelled rows clear faster — there's nothing to read on them.
      window.setTimeout(
        () => store().remove(task.id),
        outcome === "cancelled" ? 1500 : 4000,
      );
    };

    const onFrame = (f: TaskFrame) => {
      if (f.type === "error") {
        // A tracked id the server doesn't know (deleted) — stop waiting on it,
        // or it would hold the connection open forever.
        const id = f.task_id;
        if (id && store().activeIds.includes(id)) {
          store().setFrame(id, { task: store().frames[id]?.task ?? null, status: "failed" });
          window.setTimeout(() => store().remove(id), 4000);
        }
        return;
      }
      const { task } = f;
      const tracked = store().activeIds.includes(task.id);
      if (f.type === "progress") {
        store().setFrame(task.id, { task, status: task.status });
        if (!tracked) store().add(task.id);
        return;
      }
      // Terminal frames only matter for tasks this tab is showing.
      if (!tracked) return;
      settle(task, f.type === "complete" ? "ok" : f.type);
    };

    (async () => {
      let backoff = 0;
      while (!ctrl.signal.aborted && store().activeIds.length > 0) {
        try {
          for await (const frame of tasksStream(store().activeIds, ctrl.signal)) {
            onFrame(frame);
          }
          backoff = 0; // ended cleanly (server time cap) — reconnect now
        } catch {
          if (ctrl.signal.aborted) return; // unmounted / nothing left to track
          backoff = Math.min(backoff ? backoff * 2 : 1000, 15000);
        }
        if (backoff) await new Promise((r) => window.setTimeout(r, backoff));
      }
    })();

    return () => ctrl.abort();
  }, [tracking, qc]);
}

/** Read one task's latest streamed state. Opens no connection of its own. */
export function useTaskProgress(taskId: string): TaskProgress {
  const frame = useActiveTasks((s) => s.frames[taskId]);
  const status = frame?.status ?? "processing";
  return {
    task: frame?.task ?? null,
    status,
    done: status === "completed",
    failed: status === "failed",
    cancelled: status === "cancelled",
  };
}

const TERMINAL = new Set(["completed", "failed", "cancelled"]);

/**
 * Aggregate ingest activity for the ring around the mark: how many tasks are still
 * running, and their mean progress. Zero running ⇒ nothing to draw.
 */
export function useIngestActivity(): { running: number; percent: number } {
  const frames = useActiveTasks((s) => s.frames);
  const activeIds = useActiveTasks((s) => s.activeIds);

  const ids = activeIds.filter((id) => !TERMINAL.has(frames[id]?.status ?? "queued"));
  if (ids.length === 0) return { running: 0, percent: 0 };

  const total = ids.reduce(
    (sum, id) => sum + Math.max(0, Math.min(100, frames[id]?.task?.progress ?? 0)),
    0,
  );
  return { running: ids.length, percent: total / ids.length };
}

/** Ingest-family tasks (ingest/re-fetch, re-summarize) — topic jobs track themselves. */
function isIngestTask(taskType: string): boolean {
  return taskType.startsWith("ingest_") || taskType.startsWith("resummarize_");
}

/**
 * Re-attach to ingests still in flight on the server, once per app load.
 *
 * The task store is in-memory, so a reload (or a second tab) used to forget
 * every running ingest — no rows, no ring — although the server kept working.
 * Seeding the store from `GET /api/tasks` puts them back; `TaskStreams` then
 * streams them as for any freshly submitted task. Orphans from a server
 * restart never come back here: startup settles them as failed.
 */
export function useRehydrateTasks(): void {
  const add = useActiveTasks((s) => s.add);
  const setFrame = useActiveTasks((s) => s.setFrame);

  useEffect(() => {
    let stale = false;
    getTasks(50)
      .then((tasks) => {
        if (stale) return;
        // Oldest first: `add` prepends, so the store ends up newest-first.
        for (const t of [...tasks].reverse()) {
          if (TERMINAL.has(t.status) || !isIngestTask(t.task_type)) continue;
          setFrame(t.id, { task: t, status: t.status });
          add(t.id);
        }
      })
      .catch(() => {
        /* best effort — a fresh submit still tracks as usual */
      });
    return () => {
      stale = true;
    };
  }, [add, setFrame]);
}
