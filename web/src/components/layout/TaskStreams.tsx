import { useRehydrateTasks, useTasksStream } from "@/hooks/useTaskProgress";

/**
 * Headless: streams every ingest in flight — submitted this session, or left
 * running by a previous page load — over a single connection. Mounted once in
 * the app shell so progress keeps flowing — and the ring around the mark keeps
 * turning — on every route, wherever you navigate mid-ingest.
 */
export function TaskStreams() {
  useRehydrateTasks();
  useTasksStream();
  return null;
}
