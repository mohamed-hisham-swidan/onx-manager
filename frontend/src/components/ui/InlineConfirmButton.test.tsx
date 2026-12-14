import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";
import { InlineConfirmButton } from "./InlineConfirmButton";

describe("InlineConfirmButton", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("arms on first click to 'Sure?' without calling onConfirm, then invokes onConfirm and disarms on second click", () => {
    const onConfirm = vi.fn();
    render(<InlineConfirmButton label="Stop" onConfirm={onConfirm} />);

    const btn = screen.getByRole("button", { name: "Stop" });
    expect(btn).toHaveAttribute("data-armed", "false");

    // First click arms
    fireEvent.click(btn);
    expect(onConfirm).not.toHaveBeenCalled();
    expect(btn).toHaveTextContent("Sure?");
    expect(btn).toHaveAttribute("data-armed", "true");

    // Second click confirms and disarms
    fireEvent.click(btn);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(btn).toHaveTextContent("Stop");
    expect(btn).toHaveAttribute("data-armed", "false");
  });

  it("disarms when clicking/tapping outside the button (pointerdown on document.body)", () => {
    const onConfirm = vi.fn();
    render(<InlineConfirmButton label="Stop" onConfirm={onConfirm} />);

    const btn = screen.getByRole("button", { name: "Stop" });
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    fireEvent.pointerDown(document.body);
    expect(btn).toHaveTextContent("Stop");
    expect(btn).toHaveAttribute("data-armed", "false");
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("does not disarm on pointerdown inside the button itself so the second click succeeds", () => {
    const onConfirm = vi.fn();
    render(<InlineConfirmButton label="Stop" onConfirm={onConfirm} />);

    const btn = screen.getByRole("button", { name: "Stop" });
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    // Realistic browser sequence: pointerdown on button -> click on button
    fireEvent.pointerDown(btn);
    expect(btn).toHaveTextContent("Sure?");
    fireEvent.click(btn);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(btn).toHaveTextContent("Stop");
  });

  it("disarms on Escape without calling onConfirm", () => {
    const onConfirm = vi.fn();
    render(<InlineConfirmButton label="Uninstall" onConfirm={onConfirm} />);

    const btn = screen.getByRole("button", { name: "Uninstall" });
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    fireEvent.keyDown(window, { key: "Escape" });
    expect(btn).toHaveTextContent("Uninstall");
    expect(btn).toHaveAttribute("data-armed", "false");
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("disarms automatically after autoResetMs elapses", () => {
    vi.useFakeTimers();
    const onConfirm = vi.fn();
    render(<InlineConfirmButton label="Stop" autoResetMs={3000} onConfirm={onConfirm} />);

    const btn = screen.getByRole("button", { name: "Stop" });
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    act(() => {
      vi.advanceTimersByTime(2999);
    });
    expect(btn).toHaveTextContent("Sure?");

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(btn).toHaveTextContent("Stop");
    expect(btn).toHaveAttribute("data-armed", "false");
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("disarms when focus moves outside the button (onBlur)", () => {
    const onConfirm = vi.fn();
    render(
      <div>
        <InlineConfirmButton label="Delete" onConfirm={onConfirm} />
        <button type="button">Other</button>
      </div>,
    );

    const btn = screen.getByRole("button", { name: "Delete" });
    const other = screen.getByRole("button", { name: "Other" });

    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    fireEvent.blur(btn, { relatedTarget: other });
    expect(btn).toHaveTextContent("Delete");
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("disarms when disabled becomes true and remains disarmed when re-enabled", () => {
    const onConfirm = vi.fn();
    const { rerender } = render(
      <InlineConfirmButton label="Stop" onConfirm={onConfirm} disabled={false} />,
    );

    const btn = screen.getByRole("button", { name: "Stop" });
    fireEvent.click(btn);
    expect(btn).toHaveTextContent("Sure?");

    rerender(<InlineConfirmButton label="Stop" onConfirm={onConfirm} disabled={true} />);
    expect(btn).toHaveTextContent("Stop");
    expect(btn).toBeDisabled();

    rerender(<InlineConfirmButton label="Stop" onConfirm={onConfirm} disabled={false} />);
    expect(btn).toHaveTextContent("Stop");
    expect(btn).toHaveAttribute("data-armed", "false");
    expect(onConfirm).not.toHaveBeenCalled();
  });
});
