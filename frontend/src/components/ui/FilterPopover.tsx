import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Icon } from "./Icon";

export function FilterPopover({ count, children }: { count: number; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    function dismiss(event: Event) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [open]);

  return (
    <div ref={root} className="sm:relative" onKeyDown={(event) => {
      if (open && event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        trigger.current?.focus();
      }
    }}>
      <button ref={trigger} type="button" aria-expanded={open} aria-controls={open ? id : undefined}
        aria-label={count > 0 ? `Filters ${count} active` : "Filters"}
        onClick={() => setOpen(!open)}
        className="inline-flex h-9 items-center gap-2 rounded-lg border border-border-default bg-surface-card px-3 text-xs font-medium text-text-primary hover:bg-surface-hover">
        Filters
        {count > 0 && <span className="rounded-full bg-accent-primary/15 px-1.5 text-text-accent">{count}</span>}
        <Icon name="chevron-down" size={13} />
      </button>
      {open && (
        <div id={id} role="group" aria-label="Filters"
          className="absolute inset-x-0 z-30 mt-2 grid gap-3 rounded-xl border border-border-subtle bg-surface-elevated p-4 text-xs text-text-secondary shadow-xl sm:left-auto sm:w-64 [&_label]:grid [&_label]:min-w-0 [&_label]:gap-1 [&_select]:h-9 [&_select]:w-full [&_select]:rounded-lg [&_select]:border [&_select]:border-border-default [&_select]:bg-surface-card [&_select]:px-2 [&_select]:text-text-primary">
          {children}
        </div>
      )}
    </div>
  );
}
