import { useEffect, useState, type RefObject } from "react";
import { flushSync } from "react-dom";

/**
 * False for a second after the element changes size. An answer that arrives moves the buttons of a list, and a click meant for one
 * must not land on another that took its place. The size changes before the new content is painted, so no active button is shown.
 */
export function useStill(element: RefObject<HTMLElement | null>, wait = 1000): boolean {
  const [still, setStill] = useState(false);
  useEffect(() => {
    if (!element.current) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const observer = new ResizeObserver(() => {
      clearTimeout(timer);
      flushSync(() => setStill(false));
      timer = setTimeout(() => setStill(true), wait);
    });
    observer.observe(element.current);
    return () => { observer.disconnect(); clearTimeout(timer); };
  }, [element, wait]);
  return still;
}
