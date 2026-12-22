import { useEffect, useRef, useState } from "react";
import { reducedMotion } from "@/lib/motion";

/** How fast the reveal catches up: the backlog shrinks by ~63% every this many
 *  ms, so the text on screen trails the model by about this much. */
const CATCH_UP_MS = 160;
/** Slowest reveal (characters per ms), so the last few don't crawl in. */
const MIN_SPEED = 0.06;

/**
 * Reveal streaming text a few characters per frame. Chunks arrive in clumps
 * (the chat re-renders every 80ms, and a fast model writes ~60 characters in
 * that time); this spreads each one over the frames until the next.
 *
 * Text that isn't being `writing` on mount (saved threads) shows whole, as does
 * everything under reduced motion. When writing ends, the rest plays out.
 * `settled` is true once nothing is left to come or to reveal.
 */
export function useSmoothText(
  text: string,
  writing: boolean,
): { shown: string; settled: boolean } {
  const [still] = useState(reducedMotion);
  const [count, setCount] = useState(() => (writing && !still ? 0 : text.length));
  // Fractional position, so slow reveals still advance on 120Hz screens.
  const pos = useRef(count);
  const length = useRef(text.length);
  useEffect(() => {
    length.current = text.length;
  }, [text]);

  const behind = !still && count < text.length;
  const running = !still && (writing || behind);
  useEffect(() => {
    if (!running) return;
    let last = performance.now();
    let id = requestAnimationFrame(function frame(now) {
      const dt = Math.min(100, Math.max(0, now - last));
      last = now;
      const left = length.current - pos.current;
      if (left > 0) {
        const step = Math.max(dt * MIN_SPEED, left * (1 - Math.exp(-dt / CATCH_UP_MS)));
        pos.current = Math.min(length.current, pos.current + step);
        setCount(Math.floor(pos.current));
      }
      id = requestAnimationFrame(frame);
    });
    return () => cancelAnimationFrame(id);
  }, [running]);

  return { shown: behind ? text.slice(0, wholeChar(text, count)) : text, settled: !writing && !behind };
}

/** Step back when `end` would cut an emoji (a surrogate pair) in half. */
function wholeChar(text: string, end: number): number {
  const code = text.charCodeAt(end - 1);
  return code >= 0xd800 && code <= 0xdbff ? end - 1 : end;
}
