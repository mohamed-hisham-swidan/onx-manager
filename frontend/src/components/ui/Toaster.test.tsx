import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";
import { Toaster } from "./Toaster";
import { useToastStore } from "@/stores/toastStore";

describe("Toaster", () => {
  beforeEach(() => {
    useToastStore.getState().clear();
  });

  afterEach(() => {
    vi.useRealTimers();
    useToastStore.getState().clear();
  });

  it("renders toasts from the store", () => {
    useToastStore.getState().push({ type: "success", title: "Saved", message: "Done" });
    render(<Toaster />);
    expect(screen.getByText("Saved")).toBeInTheDocument();
    expect(screen.getByText("Done")).toBeInTheDocument();
  });

  it("dismisses a toast when its close button is clicked", () => {
    const id = useToastStore.getState().push({ type: "info", title: "Heads up" });
    render(<Toaster />);
    const dismiss = screen.getByLabelText("Dismiss notification");
    dismiss.click();
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(false);
  });

  it("pauses auto-dismiss on hover and resumes it on mouse leave", () => {
    vi.useFakeTimers();
    const id = useToastStore.getState().push({ type: "success", title: "Hover me" });
    render(<Toaster />);

    const toastEl = screen.getByRole("status");
    fireEvent.mouseEnter(toastEl);

    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(true);
    expect(screen.getByText("Hover me")).toBeInTheDocument();

    fireEvent.mouseLeave(toastEl);
    act(() => {
      vi.advanceTimersByTime(6000);
    });
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(false);
  });

  it("store pause/resume freezes and resumes the remaining dismiss budget", () => {
    vi.useFakeTimers();
    const { push, pause, resume } = useToastStore.getState();
    const id = push({ type: "info", title: "Stored toast" });

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    pause(id);
    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(true);

    resume(id);
    act(() => {
      vi.advanceTimersByTime(2999);
    });
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(true);
    act(() => {
      vi.advanceTimersByTime(2);
    });
    expect(useToastStore.getState().toasts.some((t) => t.id === id)).toBe(false);
  });

  it("renders with role='status' and aria-live='polite' for success, and role='alert' and aria-live='assertive' for error", () => {
    useToastStore.getState().push({ type: "success", title: "Saved successfully" });
    useToastStore.getState().push({ type: "error", title: "Operation failed" });
    render(<Toaster />);

    const statusToast = screen.getByRole("status");
    expect(statusToast).toBeInTheDocument();
    expect(statusToast).toHaveAttribute("aria-live", "polite");

    const alertToast = screen.getByRole("alert");
    expect(alertToast).toBeInTheDocument();
    expect(alertToast).toHaveAttribute("aria-live", "assertive");
  });
});
