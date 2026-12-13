import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";
import { StartingMonitorBanner } from "./StartingMonitorBanner";
import { formatRelativeTime } from "../utils/format";

describe("StartingMonitorBanner", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders server starting status with elapsed time", () => {
    const baseTime = 1000000000000;
    vi.setSystemTime(baseTime);

    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        startedAt={baseTime}
        timeoutSeconds={120}
      />
    );

    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute(
      "data-status",
      "starting"
    );
    expect(screen.getByText(/Alpha Server: Server Boot in Progress/i)).toBeInTheDocument();
    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:00 / 2:00");

    // Advance 30 seconds
    act(() => {
      vi.advanceTimersByTime(30000);
    });

    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:30 / 2:00");
  });

  it("defaults to a 600s timeout when timeoutSeconds is omitted", () => {
    const baseTime = 1000000000000;
    vi.setSystemTime(baseTime);

    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        startedAt={baseTime}
      />
    );

    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:00 / 10:00");
    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute(
      "data-status",
      "starting"
    );
  });

  it("does not show the 300s advisory before 300s, then shows it before the 600s timeout", () => {
    const baseTime = 1000000000000;
    vi.setSystemTime(baseTime);

    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        startedAt={baseTime}
        timeoutSeconds={600}
      />
    );

    act(() => {
      vi.advanceTimersByTime(299000);
    });
    expect(
      screen.queryByText(/Startup is taking longer than usual/i),
    ).not.toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(
      screen.getByText(/Startup is taking longer than usual — large modpacks can take up to 10 minutes/i),
    ).toBeInTheDocument();
    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute(
      "data-status",
      "starting",
    );
  });

  it("renders inline (no banner card) with timer, check-now, and 300s advisory", async () => {
    const baseTime = 1000000000000;
    vi.setSystemTime(baseTime);
    const onCheckNow = vi.fn().mockResolvedValue(undefined);

    render(
      <StartingMonitorBanner
        inline
        targetName="Alpha Server"
        startedAt={baseTime}
        timeoutSeconds={600}
        onCheckNow={onCheckNow}
      />
    );

    expect(screen.getByTestId("starting-monitor-inline")).toBeInTheDocument();
    expect(screen.queryByTestId("starting-monitor-banner")).not.toBeInTheDocument();
    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:00 / 10:00");

    act(() => {
      vi.advanceTimersByTime(300000);
    });
    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("5:00 / 10:00");
    expect(
      screen.getByText(/Startup is taking longer than usual/i),
    ).toBeInTheDocument();

    const checkBtn = screen.getByRole("button", { name: "Check startup now" });
    await act(async () => {
      fireEvent.click(checkBtn);
    });
    expect(onCheckNow).toHaveBeenCalledTimes(1);
  });

  it("switches to overdue warning when elapsed time passes timeout", () => {
    const baseTime = 1000000000000;
    vi.setSystemTime(baseTime);

    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        startedAt={baseTime}
        timeoutSeconds={60}
      />
    );

    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute(
      "data-status",
      "starting"
    );

    // Advance past timeout (65 seconds)
    act(() => {
      vi.advanceTimersByTime(65000);
    });

    const banner = screen.getByTestId("starting-monitor-banner");
    expect(banner).toHaveAttribute("data-status", "warning");
    expect(screen.getByText(/Startup is taking longer than configured timeout/i)).toBeInTheDocument();
  });

  it("handles manual check now button", async () => {
    const onCheckNow = vi.fn().mockResolvedValue(undefined);
    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        timeoutSeconds={120}
        onCheckNow={onCheckNow}
      />
    );

    const checkBtn = screen.getByTestId("starting-monitor-check-now");
    expect(checkBtn).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(checkBtn);
    });

    expect(onCheckNow).toHaveBeenCalledTimes(1);
  });

  it("handles manual dismiss button idempotently", () => {
    const onDismiss = vi.fn();
    render(
      <StartingMonitorBanner
        targetName="Alpha Server"
        timeoutSeconds={120}
        onDismiss={onDismiss}
      />
    );

    const dismissBtn = screen.getByTestId("starting-monitor-dismiss");
    fireEvent.click(dismissBtn);

    expect(onDismiss).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("starting-monitor-banner")).not.toBeInTheDocument();
  });

  it("renders test run mode when isTestRun is true", () => {
    render(
      <StartingMonitorBanner
        targetName="Test Run abcd1234"
        timeoutSeconds={120}
        isTestRun={true}
      />
    );

    expect(screen.getByText(/Boot Check/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Waiting for isolated container log-marker confirmation/i)
    ).toBeInTheDocument();
  });

  it("treats naive backend ISO timestamps as UTC without local timezone skew", () => {
    vi.setSystemTime(new Date("2026-10-03T11:00:05Z"));
    const naiveUtcTimestamp = "2026-10-03T11:00:00";

    render(
      <StartingMonitorBanner
        targetName="mc-purpur"
        startedAt={naiveUtcTimestamp}
        timeoutSeconds={120}
      />
    );

    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:05 / 2:00");
    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute("data-status", "starting");
    expect(formatRelativeTime(naiveUtcTimestamp)).toBe("just now");
  });

  it("calculates elapsed time accurately for explicit Z-suffixed UTC timestamps", () => {
    vi.setSystemTime(new Date("2026-10-03T11:00:05Z"));

    render(
      <StartingMonitorBanner
        targetName="mc-purpur"
        startedAt="2026-10-03T11:00:00Z"
        timeoutSeconds={120}
      />
    );

    expect(screen.getByTestId("starting-monitor-timer")).toHaveTextContent("0:05 / 2:00");
    expect(screen.getByTestId("starting-monitor-banner")).toHaveAttribute("data-status", "starting");
  });
});
