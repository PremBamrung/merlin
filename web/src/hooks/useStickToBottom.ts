import { useCallback, useEffect, useRef, useState } from "react";

/** Within this many px of the bottom counts as "pinned to the bottom". */
const THRESHOLD = 80;

/**
 * Auto-scroll a streaming message list to the bottom — but only while the user
 * is already pinned there. The moment they scroll *up* to read, sticking is
 * suspended; it re-engages once they scroll back near the bottom. This stops
 * streaming tokens from yanking the viewport down while the user is reading.
 *
 * Attach `scrollRef` to the scrollable container and `bottomRef` to a sentinel
 * at the end of the list (its parent is the content whose height is followed),
 * and pass the streaming value (`messages`) as `dep` so
 * each new chunk re-triggers the scroll. While `growing`, the scroll also follows
 * the content's height: answer text is revealed between chunks.
 *
 * Stickiness is decided by detecting genuine *upward* movement (user intent:
 * an upward wheel or drag, however small, or a large upward scroll by any other
 * means) rather than by absolute position. Programmatic scrolls and content growth only
 * ever move the viewport down, so they never spuriously un-stick — which a naive
 * "distance from bottom" check would do whenever the smooth-scroll animation
 * lags behind fast tokens.
 */
export function useStickToBottom<T>(dep: T, growing = false) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const prevTop = useRef(0);
  // A render-visible mirror of `stick`, so callers can show a "jump to latest"
  // affordance while the user is reading above the fold (`stick` is a ref and
  // never re-renders on its own).
  const [pinned, setPinned] = useState(true);

  /** Jump to the bottom and re-engage sticking (used on send / the jump button). */
  const scrollToBottom = useCallback(() => {
    stick.current = true;
    setPinned(true);
    const el = scrollRef.current;
    el?.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, []);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const top = el.scrollTop;
    const distance = el.scrollHeight - top - el.clientHeight;
    if (top < prevTop.current - 2 && distance > THRESHOLD) {
      stick.current = false; // user scrolled up to read — let them
    } else if (distance <= 2 || (distance < THRESHOLD && top > prevTop.current)) {
      stick.current = true; // back near the bottom — resume following
    }
    prevTop.current = top;
    setPinned(stick.current);
  }, []);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    // The text grows many times a second, so waiting for a big upward move would
    // pull a slow scroll back down: let go on the first wheel or drag up. (Not
    // on any upward `scroll`: a work trace folding away causes those too.)
    const letGo = () => {
      if (el.scrollTop <= 0) return;
      stick.current = false;
      setPinned(false);
    };
    const onWheel = (e: WheelEvent) => {
      if (e.deltaY < 0) letGo();
    };
    let touchY = 0;
    const onTouchStart = (e: TouchEvent) => {
      touchY = e.touches[0].clientY;
    };
    const onTouchMove = (e: TouchEvent) => {
      const y = e.touches[0].clientY;
      if (y > touchY) letGo(); // finger down = content up
      touchY = y;
    };
    const passive = { passive: true };
    el.addEventListener("scroll", onScroll, passive);
    el.addEventListener("wheel", onWheel, passive);
    el.addEventListener("touchstart", onTouchStart, passive);
    el.addEventListener("touchmove", onTouchMove, passive);
    return () => {
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener("wheel", onWheel);
      el.removeEventListener("touchstart", onTouchStart);
      el.removeEventListener("touchmove", onTouchMove);
    };
  }, [onScroll]);

  useEffect(() => {
    const el = scrollRef.current;
    if (stick.current && el) {
      // Instant (not smooth) — this fires on every streamed token; a smooth
      // animation re-triggered dozens of times a second fights itself and janks.
      // Smooth scrolling is reserved for the explicit `scrollToBottom` jump.
      // Same target as the observer below: scrolling to the sentinel instead
      // stops short of the container's bottom padding, and the two would bounce.
      el.scrollTop = el.scrollHeight;
    }
  }, [dep]);

  useEffect(() => {
    const el = scrollRef.current;
    const content = bottomRef.current?.parentElement;
    if (!growing || !el || !content) return;
    const observer = new ResizeObserver(() => {
      if (stick.current) el.scrollTop = el.scrollHeight;
    });
    observer.observe(content);
    // The last characters land just after the stream ends — follow them too.
    return () => void setTimeout(() => observer.disconnect(), 600);
  }, [growing]);

  return { scrollRef, bottomRef, pinned, scrollToBottom };
}
