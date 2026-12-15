import { describe, it, expect, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { OperationStepper } from "./OperationStepper";
import type { OperationStep } from "../types";

describe("OperationStepper — artifacts, 5-check health gate & terminal freeze", () => {
  it("renders per-artifact download progress and 5-check Test Boot checklist", () => {
    const steps: OperationStep[] = [
      {
        id: "s1",
        step_id: "PREPARE_AND_DOWNLOAD",
        sequence: 1,
        status: "IN_PROGRESS",
        progress: 0.65,
        elapsed_ms: 4200,
        message_key: "Preparing backup & downloading target artifacts",
        safe_to_retry: false,
        context: {
          artifacts: [
            { name: "LetMeDespawn.jar", kind: "addon", status: "cached", progress_pct: 100 },
            {
              name: "Purpur 1.21.11",
              kind: "server_core",
              status: "downloading",
              progress_pct: 50,
              bytes_done: 26214400,
              bytes_total: 52428800,
            },
          ],
        },
        started_at: "2026-11-25T10:00:00Z",
        completed_at: null,
      },
      {
        id: "s2",
        step_id: "HEALTH_GATE",
        sequence: 2,
        status: "IN_PROGRESS",
        progress: 0.8,
        elapsed_ms: 22100,
        message_key: "Booting server & running 5-check Test Boot",
        safe_to_retry: false,
        context: {
          checks: [
            { id: "startup_log", label: "Container Boot & Ready Signal", status: "passed", detail: "Done in 22.1s" },
            { id: "local_slp", label: "Local Server Ping (SLP)", status: "passed", detail: "Purpur 1.21.11 · 4ms" },
            { id: "rcon_flush", label: "RCON World Flush", status: "skipped", detail: "RCON disabled in server.properties" },
            { id: "world_nbt", label: "World Save Integrity (NBT)", status: "passed", detail: "DataVersion 4671" },
            { id: "network_reachability", label: "Public Network / Tunnel Probe", status: "warned", detail: "Public address unreachable after 3 attempts" },
          ],
        },
        started_at: "2026-11-25T10:00:10Z",
        completed_at: null,
      },
    ];

    render(
      <OperationStepper
        steps={steps}
        currentStepId="HEALTH_GATE"
        operationStatus="RUNNING"
      />,
    );

    expect(screen.getByTestId("step-artifact-list")).toBeInTheDocument();
    expect(screen.getByTestId("artifact-row-LetMeDespawn.jar")).toHaveTextContent("✓ Cached");
    expect(screen.getByTestId("artifact-row-Purpur 1.21.11")).toHaveTextContent("50%");

    expect(screen.getByTestId("health-gate-checklist")).toBeInTheDocument();
    expect(screen.getByTestId("health-gate-check-startup_log")).toHaveAttribute("data-status", "passed");
    expect(screen.getByTestId("health-gate-check-local_slp")).toHaveTextContent("Purpur 1.21.11 · 4ms");
    expect(screen.getByTestId("health-gate-check-rcon_flush")).toHaveAttribute("data-status", "skipped");
    expect(screen.getByTestId("health-gate-check-world_nbt")).toHaveTextContent("DataVersion 4671");
    expect(screen.getByTestId("health-gate-check-network_reachability")).toHaveAttribute("data-status", "warned");
  });

  it("freezes timers and removes active spinners immediately when parent operation is terminal", () => {
    const staleStart = "2026-11-25T09:00:00Z";
    const steps: OperationStep[] = [
      {
        id: "s-hg",
        step_id: "HEALTH_GATE",
        sequence: 4,
        status: "IN_PROGRESS", // stranded step on a FAILED operation
        progress: 0.4,
        elapsed_ms: 15000,
        message_key: null,
        safe_to_retry: false,
        context: {
          checks: [
            { id: "startup_log", label: "Container Boot & Ready Signal", status: "running", detail: "Waiting..." },
          ],
        },
        started_at: staleStart,
        completed_at: null,
      },
    ];

    render(
      <OperationStepper
        steps={steps}
        currentStepId="HEALTH_GATE"
        nowMs={Date.parse("2026-11-25T10:00:00Z")}
        operationStatus="FAILED"
      />,
    );

    // Must never show an active spinner or live-ticking 3600.0s timer
    expect(screen.queryByTestId("step-icon-in-progress")).not.toBeInTheDocument();
    expect(screen.getByTestId("step-icon-failed")).toBeInTheDocument();
    expect(screen.getByText("15.0s")).toBeInTheDocument();
    expect(screen.queryByText("3600.0s")).not.toBeInTheDocument();
    expect(screen.getByTestId("health-gate-check-startup_log")).toHaveAttribute("data-status", "failed");
  });

  it("renders FAILED (never green completed checkmark) when a step has any failed check", () => {
    const steps: OperationStep[] = [
      {
        id: "s-hg-legacy",
        step_id: "HEALTH_GATE",
        sequence: 4,
        status: "COMPLETED", // historical record persisted before D2 backend fix
        progress: 1,
        elapsed_ms: 12400,
        message_key: null,
        safe_to_retry: false,
        context: {
          checks: [
            { id: "startup_log", label: "Container Boot & Ready Signal", status: "passed", detail: "Done in 10.2s" },
            { id: "local_slp", label: "Local Server Ping (SLP)", status: "failed", detail: "Connection refused" },
          ],
        },
        started_at: "2026-11-25T10:00:00Z",
        completed_at: "2026-11-25T10:00:12Z",
      },
      {
        id: "s-hg-running",
        step_id: "HEALTH_GATE_RUNNING",
        sequence: 5,
        status: "IN_PROGRESS",
        progress: 0.5,
        elapsed_ms: 5000,
        message_key: null,
        safe_to_retry: false,
        context: {
          checks: [
            { id: "startup_log", label: "Container Boot & Ready Signal", status: "failed", detail: "Crash detected" },
          ],
        },
        started_at: "2026-11-25T10:01:00Z",
        completed_at: null,
      },
    ];

    render(
      <OperationStepper
        steps={steps}
        currentStepId="HEALTH_GATE_RUNNING"
        operationStatus="RUNNING"
      />,
    );

    expect(screen.queryByTestId("step-icon-completed")).not.toBeInTheDocument();
    expect(screen.getAllByTestId("step-icon-failed")).toHaveLength(2);
    expect(screen.getByTestId("operation-step-HEALTH_GATE")).toHaveAttribute("data-status", "FAILED");
    expect(screen.getByTestId("operation-step-HEALTH_GATE_RUNNING")).toHaveAttribute("data-status", "FAILED");
  });

  it("clamps download progress, displays transfer stats, and renders skipped steps cleanly", () => {
    const startIso = "2026-11-25T10:00:00.000Z";
    const steps: OperationStep[] = [
      {
        id: "s-dl",
        step_id: "DOWNLOAD_MODS",
        sequence: 1,
        status: "IN_PROGRESS",
        progress: 85, // legacy >1.0 record must clamp to 100%
        elapsed_ms: 1000,
        message_key: null,
        safe_to_retry: false,
        context: {
          completed_files: 12,
          total_files: 40,
          bytes_done: 15 * 1024 * 1024,
          bytes_total: 50 * 1024 * 1024,
          speed_bps: 2.5 * 1024 * 1024,
          current_file: "mods/sodium-fabric.jar",
          slow_warning: true,
        },
        started_at: startIso,
        completed_at: null,
      },
      {
        id: "s-skip",
        step_id: "HEALTH_GATE",
        sequence: 2,
        status: "SKIPPED",
        progress: null,
        elapsed_ms: 0,
        message_key: null,
        safe_to_retry: false,
        context: {},
        started_at: null,
        completed_at: null,
      },
    ];

    const { rerender } = render(
      <OperationStepper
        steps={steps}
        currentStepId="DOWNLOAD_MODS"
        nowMs={Date.parse("2026-11-25T10:00:05.500Z")}
        operationStatus="RUNNING"
      />,
    );

    // Clamped progress bar
    const progressBar = screen.getByRole("progressbar");
    expect(progressBar).toHaveAttribute("aria-valuenow", "100");

    // Transfer strip & slow warning
    const transfer = screen.getByTestId("step-transfer-summary-DOWNLOAD_MODS");
    expect(transfer).toHaveTextContent("12 / 40 files");
    expect(transfer).toHaveTextContent("15.0 MB / 50.0 MB");
    expect(transfer).toHaveTextContent("2.5 MB/s");
    expect(transfer).toHaveTextContent("mods/sodium-fabric.jar");
    expect(screen.getByTestId("step-slow-warning-DOWNLOAD_MODS")).toHaveTextContent(
      /Taking longer than usual/i,
    );

    // SKIPPED renders neutral skipped icon & badge (never green completed checkmark)
    expect(screen.getByTestId("step-icon-skipped")).toBeInTheDocument();
    expect(screen.getByTestId("step-skipped-badge-HEALTH_GATE")).toHaveTextContent("Skipped");
    expect(screen.queryByTestId("step-icon-completed")).not.toBeInTheDocument();

    expect(screen.queryByText("5.5s")).not.toBeInTheDocument();
    rerender(
      <OperationStepper
        steps={steps.map((step) => step.step_id === "DOWNLOAD_MODS" ? { ...step, progress: 0.25 } : step)}
        currentStepId="DOWNLOAD_MODS"
        nowMs={Date.parse("2026-11-25T10:00:12.000Z")}
        operationStatus="RUNNING"
      />,
    );
    expect(progressBar).toHaveAttribute("aria-valuenow", "25");
    expect(transfer).toHaveTextContent("25%");

    rerender(
      <OperationStepper
        steps={steps.map((step) =>
          step.step_id === "DOWNLOAD_MODS"
            ? {
                ...step,
                progress: 63.3 / 151.2,
                context: {
                  completed_files: 50,
                  total_files: 82,
                  bytes_done: 66_374_861,
                  bytes_total: 158_544_691,
                },
              }
            : step,
        )}
        currentStepId="DOWNLOAD_MODS"
        nowMs={Date.parse("2026-11-25T10:00:18.000Z")}
        operationStatus="RUNNING"
      />,
    );
    expect(transfer).toHaveTextContent("42% of download size");
    expect(transfer).toHaveTextContent("50 / 82 files");
  });

  it("ticks during a stalled download without a fresh progress payload", () => {
    vi.useFakeTimers();
    try {
      const started = new Date("2026-11-25T10:00:00Z");
      vi.setSystemTime(started.getTime() + 65_700);
      const steps: OperationStep[] = [{
        id: "s-dl",
        step_id: "DOWNLOAD_MODS",
        sequence: 1,
        status: "IN_PROGRESS",
        progress: 0.19,
        elapsed_ms: 10_914,
        message_key: null,
        safe_to_retry: false,
        context: {
          completed_files: 115,
          total_files: 257,
          current_file: "mods/SnowUnderTrees-2.5.4+1.20.1.jar",
        },
        started_at: started.toISOString(),
        completed_at: null,
      }];
      const { rerender } = render(<OperationStepper steps={steps} operationStatus="RUNNING" />);
      expect(screen.getByRole("progressbar", { name: "Download Mods" })).not.toHaveAttribute("aria-valuenow");
      expect(screen.getByText("65.7s")).toBeInTheDocument();
      act(() => { vi.advanceTimersByTime(250); });
      expect(screen.getByText("66.0s")).toBeInTheDocument();
      expect(screen.getByText("115 / 257 files")).toBeInTheDocument();

      const failed: OperationStep[] = [{ ...steps[0], status: "FAILED", elapsed_ms: 66_000 }];
      rerender(<OperationStepper steps={failed} operationStatus="FAILED" />);
      act(() => { vi.advanceTimersByTime(2000); });
      expect(screen.getByText("66.0s")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  const applyStep = (messageKey: string | null = null): OperationStep[] => [
    {
      id: "s-apply",
      step_id: "APPLY_AND_COMMIT",
      sequence: 5,
      status: "IN_PROGRESS",
      progress: 0.5,
      elapsed_ms: 1000,
      message_key: messageKey,
      safe_to_retry: true,
      context: {},
      started_at: "2026-11-25T10:00:00Z",
      completed_at: null,
    },
  ];

  it("shows Apply Files in Simple Mode and never mentions Commit", () => {
    render(
      <OperationStepper
        steps={applyStep()}
        currentStepId="APPLY_AND_COMMIT"
        operationStatus="RUNNING"
        serverMode="simple"
      />,
    );
    expect(screen.getByText("Apply Files")).toBeInTheDocument();
    expect(screen.queryByText(/Commit/)).not.toBeInTheDocument();
    expect(screen.queryByText("Apply And Commit")).not.toBeInTheDocument();
  });

  it("shows Apply & Commit in Advanced Mode", () => {
    render(
      <OperationStepper
        steps={applyStep()}
        currentStepId="APPLY_AND_COMMIT"
        operationStatus="RUNNING"
        serverMode="advanced"
      />,
    );
    expect(screen.getByText("Apply & Commit")).toBeInTheDocument();
    expect(screen.queryByText("Apply And Commit")).not.toBeInTheDocument();
  });

  it("labels the boot-verification step as Boot Check, never Health Gate", () => {
    const steps: OperationStep[] = [
      {
        id: "s-hg",
        step_id: "HEALTH_GATE",
        sequence: 4,
        status: "IN_PROGRESS",
        progress: 0.5,
        elapsed_ms: 1000,
        message_key: "Health Gate",
        safe_to_retry: false,
        context: {},
        started_at: "2026-11-25T10:00:00Z",
        completed_at: null,
      },
    ];
    render(
      <OperationStepper
        steps={steps}
        currentStepId="HEALTH_GATE"
        operationStatus="RUNNING"
      />,
    );
    expect(screen.getByText("Boot Check")).toBeInTheDocument();
    expect(screen.queryByText("Health Gate")).not.toBeInTheDocument();
  });

  it("labels a skipped boot-verification step as Boot Check with a Skipped badge", () => {
    const steps: OperationStep[] = [
      {
        id: "s-hg-skipped",
        step_id: "HEALTH_GATE",
        sequence: 4,
        status: "SKIPPED",
        progress: null,
        elapsed_ms: 0,
        message_key: "Health Gate",
        safe_to_retry: false,
        context: {},
        started_at: null,
        completed_at: null,
      },
    ];
    render(
      <OperationStepper
        steps={steps}
        currentStepId={null}
        operationStatus="COMPLETED"
      />,
    );
    expect(screen.getByText("Boot Check")).toBeInTheDocument();
    expect(screen.getByTestId("step-skipped-badge-HEALTH_GATE")).toHaveTextContent("Skipped");
    expect(screen.queryByText("Health Gate")).not.toBeInTheDocument();
  });

  it("honors the backend mode-aware label when no mode prop is given", () => {
    const { rerender } = render(
      <OperationStepper
        steps={applyStep("Apply Files")}
        currentStepId="APPLY_AND_COMMIT"
        operationStatus="RUNNING"
      />,
    );
    expect(screen.getByText("Apply Files")).toBeInTheDocument();
    rerender(
      <OperationStepper
        steps={applyStep("Apply & Commit")}
        currentStepId="APPLY_AND_COMMIT"
        operationStatus="RUNNING"
      />,
    );
    expect(screen.getByText("Apply & Commit")).toBeInTheDocument();
  });
});
