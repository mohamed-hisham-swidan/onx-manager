import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RuntimeDrainCard } from "./RuntimeDrainCard";

const mockGetMe = vi.fn();
const mockPreviewRuntimeDrain = vi.fn();
const mockExecuteRuntimeDrain = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    getMe: () => mockGetMe(),
    previewRuntimeDrain: () => mockPreviewRuntimeDrain(),
    executeRuntimeDrain: (confirmation: string) => mockExecuteRuntimeDrain(confirmation),
  }),
}));

function renderCard(runningCount: number) {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={qc}>
      <RuntimeDrainCard runningCount={runningCount} />
    </QueryClientProvider>,
  );
}

describe("RuntimeDrainCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetMe.mockResolvedValue({ roles: ["owner"] });
    mockPreviewRuntimeDrain.mockResolvedValue({
      targets: [
        { server_id: "srv-a", server_name: "Alpha", status: "running" },
        { server_id: "srv-b", server_name: "Beta", status: "running" },
      ],
      confirmation: "preview-token-42",
    });
    mockExecuteRuntimeDrain.mockResolvedValue({
      results: [
        {
          server_id: "srv-a",
          server_name: "Alpha",
          outcome: "saved_and_exited",
          detail: "Saved cleanly",
        },
        {
          server_id: "srv-b",
          server_name: "Beta",
          outcome: "busy",
          detail: "PROVIDER_CODE_X\nstack trace line",
        },
      ],
    });
  });

  it("hides the bulk action for owners when at most one server is running", async () => {
    renderCard(1);
    await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "Stop All Running" })).not.toBeInTheDocument();
  });

  it("hides the bulk action from non-owners even with many servers running", async () => {
    mockGetMe.mockResolvedValue({ roles: ["admin"] });
    renderCard(4);
    await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "Stop All Running" })).not.toBeInTheDocument();
    expect(mockPreviewRuntimeDrain).not.toHaveBeenCalled();
  });

  it("previews targets for the owner and requires typing STOP ALL before executing", async () => {
    renderCard(3);

    const trigger = await screen.findByRole("button", { name: "Stop All Running" });
    expect(trigger.className).toContain("bg-surface-card");
    expect(trigger.className).toContain("text-text-secondary");

    fireEvent.click(trigger);

    expect(await screen.findByText("Stop all running servers?")).toBeInTheDocument();
    expect(mockPreviewRuntimeDrain).toHaveBeenCalledTimes(1);
    expect(
      screen.getByText("Save and stop main servers across all filters. Branch tests and the panel stay online."),
    ).toBeInTheDocument();
    expect(screen.getByText("Only these runtimes are approved by this confirmation:")).toBeInTheDocument();
    expect(screen.getByText("Alpha (running)")).toBeInTheDocument();
    expect(screen.getByText("Beta (running)")).toBeInTheDocument();

    const input = screen.getByLabelText(/Type STOP ALL to confirm/);
    const confirmBtn = screen.getByRole("button", { name: "Stop confirmed targets" });
    expect(confirmBtn).toBeDisabled();
    expect(mockExecuteRuntimeDrain).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "stop all" } });
    expect(confirmBtn).toBeDisabled();

    fireEvent.change(input, { target: { value: "STOP ALL" } });
    expect(confirmBtn).not.toBeDisabled();

    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(mockExecuteRuntimeDrain).toHaveBeenCalledWith("preview-token-42");
    });
    expect(await screen.findByText(/Saved and exited/)).toBeInTheDocument();
    expect(screen.getByText(/Busy; not stopped/)).toBeInTheDocument();
    expect(screen.getByText("Saved cleanly")).toBeInTheDocument();
    expect(screen.getByText("Check the console before retrying.")).toBeInTheDocument();
    expect(screen.queryByText(/PROVIDER_CODE_X/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview remaining targets" })).toBeInTheDocument();
  });
});
