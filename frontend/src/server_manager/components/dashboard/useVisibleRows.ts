import { useLayoutEffect, useRef, useState } from "react";

/** Measure the slot, not its children: adding a row must not change the budget. */
export function useVisibleRows(rowHeight: number) {
  const ref = useRef<HTMLDivElement>(null);
  const [limit, setLimit] = useState(6);
  useLayoutEffect(() => {
    const slot = ref.current;
    if (!slot || typeof ResizeObserver === "undefined") return;
    const desktop = window.matchMedia("(min-width: 64rem) and (min-height: 40rem)");
    const update = () => setLimit(desktop.matches ? Math.floor(slot.clientHeight / rowHeight) : 6);
    const observer = new ResizeObserver(update);
    observer.observe(slot);
    desktop.addEventListener("change", update);
    update();
    return () => {
      desktop.removeEventListener("change", update);
      observer.disconnect();
    };
  }, [rowHeight]);
  return { ref, limit };
}
