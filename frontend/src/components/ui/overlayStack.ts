/**
 * Shared topmost-layer registry for Modal, ConfirmDialog, and OperationDetailsModal.
 *
 * Ensures:
 * - Escape is handled ONLY by the topmost layer (if non-dismissible/pending,
 *   the Escape press is consumed and never delegates to layers underneath).
 * - Tab / Shift+Tab focus trapping runs ONLY on the topmost modal layer.
 */

export interface OverlayLayer {
  id: string;
  getContainer: () => HTMLElement | null;
  isModal: () => boolean;
  canDismissOnEscape: () => boolean;
  onEscapeDismiss: () => void;
}

const FOCUSABLE_SELECTOR = [
  'button:not([disabled]):not([tabindex="-1"])',
  'a[href]:not([tabindex="-1"])',
  'input:not([disabled]):not([type="hidden"]):not([tabindex="-1"])',
  'select:not([disabled]):not([tabindex="-1"])',
  'textarea:not([disabled]):not([tabindex="-1"])',
  '[tabindex]:not([tabindex="-1"])',
].join(", ");

const stack: OverlayLayer[] = [];
let listenerAttached = false;
let nextLayerId = 1;

export function createOverlayId(prefix: string): string {
  nextLayerId += 1;
  return `${prefix}-${nextLayerId}`;
}

export function getFocusableElements(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  const nodes = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
  return nodes.filter((el) => {
    if (el.hasAttribute("disabled")) return false;
    if (el.getAttribute("aria-hidden") === "true") return false;
    if (el.closest("[inert]")) return false;
    return true;
  });
}

function pickTopmost(layers: OverlayLayer[]): OverlayLayer | null {
  if (layers.length === 0) return null;
  let top = layers[0];
  for (let i = 1; i < layers.length; i += 1) {
    const candidate = layers[i];
    const topEl = top.getContainer();
    const candEl = candidate.getContainer();
    // If candidate is an ancestor of current top (child useEffect ran before parent useEffect),
    // keep the inner descendant as topmost.
    if (candEl && topEl && candEl !== topEl && candEl.contains(topEl)) {
      continue;
    }
    top = candidate;
  }
  return top;
}

export function getTopmostOverlay(): OverlayLayer | null {
  return pickTopmost(stack);
}

export function getTopmostModalOverlay(): OverlayLayer | null {
  return pickTopmost(stack.filter((layer) => layer.isModal()));
}

export function isTopmostOverlay(id: string): boolean {
  const top = getTopmostOverlay();
  return top !== null && top.id === id;
}

export function restoreOverlayFocus(previousEl: HTMLElement | null): void {
  if (
    previousEl &&
    document.contains(previousEl) &&
    !(previousEl as HTMLButtonElement).disabled
  ) {
    previousEl.focus();
    return;
  }

  const remainingTop = getTopmostModalOverlay();
  const container = remainingTop?.getContainer() ?? null;
  if (container) {
    const focusable = getFocusableElements(container);
    if (focusable.length > 0) {
      focusable[0].focus();
    } else {
      container.focus();
    }
  }
}

function handleGlobalKeyDown(e: KeyboardEvent): void {
  if (stack.length === 0) return;

  if (e.key === "Escape") {
    const topmost = getTopmostOverlay();
    if (!topmost) return;
    e.stopPropagation();
    if (topmost.canDismissOnEscape()) {
      topmost.onEscapeDismiss();
    }
    return;
  }

  if (e.key === "Tab") {
    const topmostModal = getTopmostModalOverlay();
    if (!topmostModal) return;
    const container = topmostModal.getContainer();
    if (!container) return;

    const focusable = getFocusableElements(container);
    if (focusable.length === 0) {
      e.preventDefault();
      container.focus();
      return;
    }

    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement as HTMLElement | null;

    if (!active || !container.contains(active)) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus();
      return;
    }

    if (e.shiftKey) {
      if (active === first || active === container) {
        e.preventDefault();
        last.focus();
      }
    } else if (active === last) {
      e.preventDefault();
      first.focus();
    }
  }
}

function syncGlobalListener(): void {
  if (typeof window === "undefined") return;
  if (stack.length > 0 && !listenerAttached) {
    window.addEventListener("keydown", handleGlobalKeyDown);
    listenerAttached = true;
  } else if (stack.length === 0 && listenerAttached) {
    window.removeEventListener("keydown", handleGlobalKeyDown);
    listenerAttached = false;
  }
}

export function registerOverlay(layer: OverlayLayer): () => void {
  const existingIdx = stack.findIndex((item) => item.id === layer.id);
  if (existingIdx !== -1) {
    stack.splice(existingIdx, 1);
  }
  stack.push(layer);
  syncGlobalListener();

  return () => {
    const idx = stack.findIndex((item) => item.id === layer.id);
    if (idx !== -1) {
      stack.splice(idx, 1);
    }
    syncGlobalListener();
  };
}
