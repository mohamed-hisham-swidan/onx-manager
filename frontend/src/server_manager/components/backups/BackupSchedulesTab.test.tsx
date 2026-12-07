import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { BackupSchedulesTab } from "./BackupSchedulesTab";
import type { ServerResponse } from "@/server_manager/types";
import type { ScheduleResponse } from "@/types";

const mockDeleteMutate = vi.fn();

vi.mock("@/server_manager/hooks/useBackups", () => ({
  useSchedulesList: () => ({
    data: [
      {
        id: "sched-1",
        name: "Nightly Survival",
        cron_expression: "0 4 * * *",
        task_name: "run_backup_task",
        params: { server_id: "srv-1", tier: "tier_1", backup_type: "full" },
        enabled: true,
        last_run_at: null,
        created_at: "2026-12-01T00:00:00Z",
      } as ScheduleResponse,
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateSchedule: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteSchedule: () => ({ mutate: mockDeleteMutate, isPending: false }),
}));

describe("BackupSchedulesTab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("uses inline two-click Sure? confirmation to delete a schedule without opening a modal", () => {
    const servers = [
      { server_id: "srv-1", name: "Survival" } as ServerResponse,
    ];
    const serverMap = new Map([["srv-1", "Survival"]]);

    render(
      <BackupSchedulesTab
        servers={servers}
        serverMap={serverMap}
        canManageSchedules={true}
      />,
    );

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
});
