import { create } from "zustand";

export type ToastType = "success" | "error" | "warning" | "info";

export interface Toast {
  id: string;
  type: ToastType;
  title: string;
  message?: string;
}

interface ToastState {
  toasts: Toast[];
  push: (toast: Omit<Toast, "id">) => string;
  dismiss: (id: string) => void;
  clear: () => void;
  pause: (id: string) => void;
  resume: (id: string) => void;
}

let nextId = 1;
const AUTO_DISMISS_MS = 5000;

const timers = new Map<string, { remaining: number; started: number; handle?: number }>();

export const useToastStore = create<ToastState>((set, get) => ({
  toasts: [],
  push: (toast) => {
    const id = `toast-${nextId++}`;
    set((state) => ({ toasts: [...state.toasts, { ...toast, id }] }));
    timers.set(id, { remaining: AUTO_DISMISS_MS, started: 0 });
    get().resume(id);
    return id;
  },
  pause: (id) => {
    const timer = timers.get(id);
    if (timer?.handle === undefined) return;
    window.clearTimeout(timer.handle);
    timer.handle = undefined;
    timer.remaining = Math.max(0, timer.remaining - (Date.now() - timer.started));
  },
  resume: (id) => {
    const timer = timers.get(id);
    if (!timer || timer.handle !== undefined) return;
    timer.started = Date.now();
    timer.handle = window.setTimeout(() => get().dismiss(id), timer.remaining);
  },
  dismiss: (id) => {
    window.clearTimeout(timers.get(id)?.handle);
    timers.delete(id);
    set((state) => ({ toasts: state.toasts.filter((t) => t.id !== id) }));
  },
  clear: () => {
    for (const timer of timers.values()) window.clearTimeout(timer.handle);
    timers.clear();
    set({ toasts: [] });
  },
}));

export function toast(type: ToastType, title: string, message?: string) {
  useToastStore.getState().push({ type, title, message });
}
