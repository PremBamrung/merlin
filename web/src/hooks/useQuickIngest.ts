import { useCallback } from "react";
import { useIngestYouTube } from "@/hooks/useIngest";
import { youtubeId, youtubeUrl } from "@/lib/format";
import { useUi } from "@/store/ui";

/** Ingest a YouTube link in one step, with the Add source dialog's defaults.
 *
 * `fromText` ingests the first YouTube link in `text` and says whether it found
 * one. `fromClipboard` is the ＋ button: it reads the clipboard and ingests a
 * link straight away. Browsers only allow clipboard reads on localhost or
 * HTTPS; prod is served over plain HTTP on the LAN/Tailscale, so there (or
 * when the clipboard holds no YouTube link) it opens the dialog instead. ⌘V
 * outside a text field (AppShell) works everywhere, since a paste event
 * carries its own data.
 *
 * Feedback comes from `useIngestYouTube`: the "Queued ingest" toast, "Already
 * in the queue", or the already-in-your-library prompt. */
export function useQuickIngest() {
  const { mutate } = useIngestYouTube();
  const openAdd = useUi((s) => s.openAdd);

  const fromText = useCallback(
    (text: string | null | undefined): boolean => {
      const id = youtubeId(text);
      if (!id) return false;
      mutate({ url: youtubeUrl(id), languages: ["en", "fr"] });
      return true;
    },
    [mutate],
  );

  const fromClipboard = useCallback(async () => {
    let text = "";
    try {
      text = (await navigator.clipboard?.readText?.()) ?? "";
    } catch {
      // Not allowed here (plain HTTP, permission denied, or no focus).
    }
    if (fromText(text)) return;
    const t = text.trim();
    openAdd(/^https?:\/\/\S+$/i.test(t) ? t : "");
  }, [fromText, openAdd]);

  return { fromText, fromClipboard };
}
