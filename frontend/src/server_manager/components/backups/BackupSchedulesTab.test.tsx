import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { BackupSchedulesTab } from "./BackupSchedulesTab";
import type { ScheduleResponse } from "@/types";

const mockDeleteMutate = vi.fn();

vi.mock("@/server_manager/hooks/useBackups", () => ({
  useCreateSchedule: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteSchedule: () => ({ mutate: mockDeleteMutate, isPending: false }),
}));

function makeSchedule(overrides: Partial<ScheduleResponse> = {}): ScheduleResponse {
  return {
    id: "sched-1",
    name: "Nightly Survival",
    cron_expression: "0 4 * * *",
    task_name: "run_backup_task",
    params: { server_id: "srv-1", tier: "tier_1", backup_type: "full" },
    enabled: true,
    last_run_at: null,
    timezone: "America/New_York",
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  } as ScheduleResponse;
}

function renderTab(data: ScheduleResponse[]) {
  const serverMap = new Map([["srv-1", "Survival"]]);
  return render(
    <MemoryRouter>
      <BackupSchedulesTab
        serverMap={serverMap}
        canManageSchedules={true}
        schedulesQuery={{
          data,
          error: null,
          isLoading: false,
          refetch: vi.fn(),
        }}
      />
    </MemoryRouter>,
  );
}

describe("BackupSchedulesTab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("uses inline two-click Sure? confirmation to delete a schedule without opening a modal", () => {
    renderTab([makeSchedule()]);

    const deleteButtons = screen.getAllByRole("button", {
      name: "Delete schedule Nightly Survival",
    });
    const desktopDeleteBtn = deleteButtons[0];

    fireEvent.click(desktopDeleteBtn);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(desktopDeleteBtn).toHaveTextContent("Sure?");
    expect(mockDeleteMutate).not.toHaveBeenCalled();

    fireEvent.click(desktopDeleteBtn);
    expect(mockDeleteMutate).toHaveBeenCalledWith("sched-1", expect.any(Object));
  });

  it("links the schedule server to that server backups page", () => {
    renderTab([makeSchedule()]);

    const serverLinks = screen.getAllByRole("link", { name: "Survival" });
    expect(serverLinks.length).toBeGreaterThan(0);
    for (const link of serverLinks) {
      expect(link).toHaveAttribute("href", "/servers/srv-1/backups");
    }
  });

  it("shows the schedule timezone alongside the cron expression", () => {
    renderTab([makeSchedule({ timezone: "Europe/Berlin" })]);

    expect(screen.getAllByText("Europe/Berlin").length).toBeGreaterThan(0);
    expect(screen.getAllByText("0 4 * * *").length).toBeGreaterThan(0);
  });

  it("shows a future next run as upcoming time with frozen time", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-12T12:00:00Z"));

    renderTab([makeSchedule({ next_run_at: "2026-12-13T12:00:00Z" })]);

    expect(screen.getAllByText("in 1d").length).toBeGreaterThan(0);
    expect(screen.queryByText("just now")).not.toBeInTheDocument();
  });
});
